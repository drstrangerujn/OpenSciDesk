"""Regression tests for OpenSciDesk v0.6.3 Branch 5B (Gateway, CLI, Auto-Mode & Wave A follow-ups)."""

from __future__ import annotations

import importlib
import json
import os
import signal
import threading
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

cli_main = importlib.import_module("openai4s.cli.main")
from openai4s.config import Config
from openai4s.kernel.env_generations import EnvironmentStore, READY, STAGING
from openai4s.server import gateway
from openai4s.server.agent_run import CodeDraftStreamer
from openai4s.server.cell_run import CellExecutionService, CellRequest
from openai4s.server.errors import GatewayError
from openai4s.server.execution_coordinator import WebExecutionCoordinator
from openai4s.server.session_deletion import SessionDeletionService
from openai4s.storage.auto_mode import AutoBudgetConflictError, AutoBudgetDenied
from openai4s.storage.snapshots import WorkspaceCAS
from openai4s.store import Store


# --------------------------------------------------------------------------- #
#  O1: _PROXY_FORWARDING_HEADERS includes Via (case-insensitive)
# --------------------------------------------------------------------------- #


def test_o1_auto_signin_rejects_via_header(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("OPENSCIDESK_LOCAL_NO_AUTH", "1")
    cfg = SimpleNamespace(
        team_mode=False,
        host="127.0.0.1",
        trusted_proxy_origins=(),
        data_dir=tmp_path,
    )
    base_headers = {"Host": "127.0.0.1:8765", "Accept": "text/html"}
    assert gateway._allow_direct_local_auto_signin(
        cfg, base_headers, "127.0.0.1", "GET", "/"
    )
    assert not gateway._allow_direct_local_auto_signin(
        cfg, {**base_headers, "Via": "1.1 nginx"}, "127.0.0.1", "GET", "/"
    )
    assert not gateway._allow_direct_local_auto_signin(
        cfg, {**base_headers, "via": "1.1 proxy"}, "127.0.0.1", "GET", "/"
    )


# --------------------------------------------------------------------------- #
#  O1 P2-3: strict _share_expires_at validation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "bad",
    ["1h", "3600.5", "3600", [1], {"s": 10}, True, False, -1, -60, 1.5, float("inf"), 10**30],
)
def test_o1_share_expires_at_rejects_invalid_values(bad) -> None:
    with pytest.raises(GatewayError) as exc_info:
        gateway._share_expires_at({"expires_in": bad})
    assert exc_info.value.code == 400


def test_o1_share_expires_at_accepts_none_zero_and_positive_int() -> None:
    assert gateway._share_expires_at({}) == (False, None)
    assert gateway._share_expires_at({"expires_in": None}) == (True, None)
    assert gateway._share_expires_at({"expires_in": 0}) == (True, None)
    present, ts = gateway._share_expires_at({"expires_in": 120})
    assert present is True
    assert isinstance(ts, int) and ts > int(time.time() * 1000)


# --------------------------------------------------------------------------- #
#  O1 P2-1: drop_session calls cleanup_session + delete_project pre-probes
# --------------------------------------------------------------------------- #


def test_o1_drop_session_cleans_up_coordinator_queue(tmp_path: Path) -> None:
    coord = WebExecutionCoordinator(lambda _rid, _event: None)
    ticket = coord.submit("sess-1", owner="agent", owner_id="job-1")
    st = SimpleNamespace(
        stop_lock=threading.Lock(),
        stop_finished=threading.Event(),
        stop_requested=threading.Event(),
        turn_lock=threading.Lock(),
        cancel=threading.Event(),
        delegation_runner=None,
        kernels=SimpleNamespace(stop=lambda *a, **kw: None, interrupt_preparing=lambda: None),
    )
    # Finish the first ticket so the session is idle when drop_session runs.
    with coord.admitted(ticket, cancel_event=st.cancel):
        pass
    runner = SimpleNamespace(
        _lock=threading.Lock(),
        _sessions={"sess-1": st},
        executions=coord,
        _cancel_current_for_lifecycle=lambda rid, reason: coord.cancel_current(rid, reason=reason),
        cancel_review=lambda _rid: None,
        _interrupt_background=lambda _st: None,
        _release_bound_compute_in_execution=lambda _st, reason: None,
        _existing_state=lambda rid: st if rid == "sess-1" else None,
    )
    runner._active_execution_ticket = lambda rid: gateway.SessionRunner._active_execution_ticket(runner, rid)
    assert gateway.SessionRunner.drop_session(runner, "sess-1", reason="delete_failed") is True
    # The session must remain usable after a failed delete_frame instead of raising CoordinatorClosed.
    next_ticket = coord.submit("sess-1", owner="agent", owner_id="job-2")
    assert next_ticket.execution_id != ticket.execution_id


def test_o1_delete_project_preprobes_all_sessions_before_dropping() -> None:
    dropped: list[str] = []

    def flush_session(rid: str, **_kw):
        if rid == "s2":
            return {"state": "error", "code": "history_unwritable", "error": "disk full"}
        return {"state": "ok"}

    store = SimpleNamespace(
        project_session_ids=lambda _pid: ["s1", "s2"],
        get_project=lambda _pid: {"folder_path": "/tmp/proj"},
    )
    shared_lock = threading.Lock()
    runner = SimpleNamespace(
        _lock=shared_lock,
        _deleting_projects=set(),
        _deleting_sessions=set(),
        _frameless_deletion_active=False,
        _project_mutation_condition=threading.Condition(shared_lock),
        _frameless_artifact_mutations=0,
        store=store,
        project_history_autosave=SimpleNamespace(
            project_changed=lambda *a, **kw: None,
            flush_project_settings=lambda _pid: {"state": "ok"},
            flush_session=flush_session,
            forget_project=lambda *a, **kw: None,
        ),
        _project_history_placement=lambda rid: (Path("/tmp"), rid),
        deletions=SimpleNamespace(
            delete_project=lambda _pid: dropped.append("called")
        ),
    )
    with pytest.raises(GatewayError) as exc_info:
        gateway.SessionRunner.delete_project(runner, "proj-1")
    assert exc_info.value.code >= 400
    assert dropped == []


# --------------------------------------------------------------------------- #
#  O1 P2-2: drop_session signals swapped candidate and waits for active ticket
# --------------------------------------------------------------------------- #


def test_o1_drop_session_signals_candidate_and_waits_for_active_ticket() -> None:
    coord = WebExecutionCoordinator(lambda _rid, _event: None)
    ticket = coord.submit("sess-b", owner="lifecycle", owner_id="act-1")
    old_st = SimpleNamespace(
        stop_lock=threading.Lock(),
        stop_finished=threading.Event(),
        stop_requested=threading.Event(),
        turn_lock=threading.Lock(),
        cancel=threading.Event(),
        delegation_runner=None,
        kernels=SimpleNamespace(stop=lambda *a, **kw: None, interrupt_preparing=lambda: None),
    )
    stopped_candidate: list[str] = []
    candidate_st = SimpleNamespace(
        cancel=threading.Event(),
        kernels=SimpleNamespace(
            stop=lambda lang, **_kw: stopped_candidate.append(lang),
            interrupt_preparing=lambda: None,
        ),
    )
    entered = threading.Event()
    recovery_saw_cancel = threading.Event()
    recovery_done = threading.Event()

    def run_activation() -> None:
        with coord.admitted(ticket, cancel_event=old_st.cancel):
            entered.set()
            recovery_saw_cancel.wait(timeout=3.0)
            time.sleep(0.05)
            recovery_done.set()

    def swap_on_old_stop(*_a, **_kw) -> None:
        with runner._lock:
            runner._sessions["sess-b"] = candidate_st

    old_st.kernels = SimpleNamespace(
        stop=swap_on_old_stop, interrupt_preparing=lambda: None
    )
    runner = SimpleNamespace(
        _lock=threading.Lock(),
        _sessions={"sess-b": old_st},
        executions=coord,
        _cancel_current_for_lifecycle=lambda rid, reason: coord.cancel_current(rid, reason=reason),
        cancel_review=lambda _rid: None,
        _interrupt_background=lambda _st: None,
        _release_bound_compute_in_execution=lambda _st, reason: None,
    )
    runner._active_execution_ticket = lambda rid: gateway.SessionRunner._active_execution_ticket(runner, rid)
    worker = threading.Thread(target=run_activation, daemon=True)
    worker.start()
    assert entered.wait(timeout=2.0)

    def watch_cancel() -> None:
        while not candidate_st.cancel.is_set():
            time.sleep(0.005)
        recovery_saw_cancel.set()

    threading.Thread(target=watch_cancel, daemon=True).start()
    assert gateway.SessionRunner.drop_session(runner, "sess-b", reason="deleted") is True
    assert candidate_st.cancel.is_set()
    assert recovery_done.is_set()
    assert "python" in stopped_candidate and "r" in stopped_candidate
    worker.join(timeout=2.0)


# --------------------------------------------------------------------------- #
#  O2 P2-1 & P2-2: explicit binding validation and preserved None effort/speed
# --------------------------------------------------------------------------- #


def test_o2_approved_effort_uses_explicit_binding() -> None:
    calls: list[tuple] = []

    def fake_llm_cfg(_st, *, apply_user_key=True, binding=gateway._BINDING_UNSET):
        calls.append(binding)
        if binding == ("prof-q", 2):
            return SimpleNamespace(provider="openai", model="o3-mini", base_url="")
        return SimpleNamespace(provider="ollama", model="llama3", base_url="")

    runner = SimpleNamespace(
        _llm_cfg=fake_llm_cfg,
        _effort_and_speed_capabilities=lambda prov, model, _url: (
            {"supported": prov == "openai", "levels": ["low", "medium", "high"] if prov == "openai" else []},
            {"supported": prov == "openai"},
        ),
        store=SimpleNamespace(get_frame=lambda _rid: {}, update_frame=lambda *a, **kw: None),
    )
    st = SimpleNamespace(root_frame_id="s1", frozen_model_binding=("prof-p", 1))
    assert (
        gateway.SessionRunner._approved_effort(
            runner, st, "high", persist=False, binding=("prof-q", 2)
        )
        == "high"
    )
    assert calls[-1] == ("prof-q", 2)
    with pytest.raises(GatewayError) as exc_info:
        gateway.SessionRunner._approved_effort(
            runner, st, "high", persist=False, binding=("prof-p", 1)
        )
    assert exc_info.value.code == 409


# --------------------------------------------------------------------------- #
#  O2 P2-3: blocked_by_guardian settles plan to paused
# --------------------------------------------------------------------------- #


def test_o2_settle_plan_result_maps_blocked_by_guardian_to_paused() -> None:
    settled: list[tuple[str, str, str]] = []
    runner = SimpleNamespace(
        _settle_claimed_plan=lambda rid, pid, status: settled.append((rid, pid, status))
    )
    out = gateway.SessionRunner._settle_plan_result(
        runner, "r1", {"status": "blocked_by_guardian", "plan_id": "p1"}, "p1"
    )
    assert out["plan_status"] == "paused"
    assert settled == [("r1", "p1", "paused")]


# --------------------------------------------------------------------------- #
#  O2 P2-4: rejected repair round re-emits text_reset + restored blocks
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("outcome", [RuntimeError("boom"), "max_turns"])
def test_o2_rejected_repair_round_reemits_restored_blocks(
    monkeypatch, tmp_path: Path, outcome
) -> None:
    from openscidesk.review import turn_loop

    emitted: list[dict] = []
    state = SimpleNamespace(
        messages=[
            {"role": "user", "content": "Run analysis"},
            {"role": "assistant", "content": "FIRST ANSWER"},
        ],
        dispatcher=SimpleNamespace(last_output="saved"),
        last_engine_completion=None,
        last_model_prose="FIRST ANSWER",
        resolved_completion=None,
        active_action_ledger=None,
        guardian_blocked_reason="",
        branch_id="b",
        cancel=threading.Event(),
    )

    def loop(_st, emit, _visible):
        emit({"type": "text_chunk", "frame_id": "r", "block_type": "text", "chunk": "partial repair"})
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    runner = SimpleNamespace(
        _loop=loop,
        active_workspace_for=lambda _root: tmp_path,
        cfg=None,
        store=None,
        converging_reviewer_fn=None,
    )
    monkeypatch.setattr(
        turn_loop,
        "run_converging_turn_review",
        lambda **ports: ports["run_repair_round"](1, 3, "Repair now.", []),
    )
    result = gateway.SessionRunner._run_converging_turn_review(
        runner,
        st=state,
        emit=emitted.append,
        turn_emit=emitted.append,
        root_frame_id="r",
        project_id="p",
        turn_id="t",
        action_ledger=None,
        user_text="Run analysis",
        review_user_request="",
        assistant_visible=[{"at": 1, "text": "FIRST ANSWER"}],
        artifact_versions_before={},
        capture_observation_cursor=0,
        cell_count_before=0,
        step_count_before=0,
    )
    assert not result["ok"]
    resets = [i for i, e in enumerate(emitted) if e.get("type") == "text_reset"]
    assert len(resets) == 2
    after_last_reset = [
        e.get("chunk") for e in emitted[resets[-1] + 1 :] if e.get("type") == "text_chunk"
    ]
    assert after_last_reset == ["FIRST ANSWER"]


# --------------------------------------------------------------------------- #
#  O2 P2-5: build_app_server guards non-dict steps & sweep failures
# --------------------------------------------------------------------------- #


def test_o2_build_app_server_closes_runner_on_startup_failure(
    monkeypatch, tmp_path: Path
) -> None:
    cfg = Config(data_dir=tmp_path)
    cfg.ensure_dirs()
    closed = []

    class FakeRunner:
        def __init__(self, _cfg, _hub):
            self.store = SimpleNamespace(
                list_artifacts=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("locked"))
            )

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(gateway, "SessionRunner", FakeRunner)
    monkeypatch.setattr(
        gateway, "_startup_migrations_state", lambda _store: {"version": 1, "steps": ["bad"]}
    )
    monkeypatch.setattr(
        gateway, "make_handler", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    with pytest.raises(RuntimeError, match="boom"):
        gateway.build_app_server(cfg)
    assert closed == [True]


# --------------------------------------------------------------------------- #
#  O2 P2-6: isolated R package install refused cleanly
# --------------------------------------------------------------------------- #


def test_o2_install_packages_refuses_isolated_r() -> None:
    runner = SimpleNamespace(store=SimpleNamespace(leases=SimpleNamespace(workload_for_session=lambda _id: None)))
    res = gateway.SessionRunner.install_packages(
        runner, ["ggplot2"], mode="isolated", language="r", _coordinated=True
    )
    assert res["ok"] is False
    assert res["language"] == "r"
    assert res["mode"] == "isolated"


# --------------------------------------------------------------------------- #
#  O4a P1-1, P2-1, P2-2, P2-4
# --------------------------------------------------------------------------- #


def _start_auto_run(store: Store, root: str, *, run_id: str, turn_id: str) -> dict:
    branch_id = store.ensure_active_session_branch(root)
    return store._auto_mode.start_run(
        run_id=run_id,
        idempotency_key=f"idem-start-{run_id}",
        root_frame_id=root,
        branch_id=branch_id,
        turn_id=turn_id,
        execution_id=f"exec-{run_id}",
        mode="auto_fix",
        selection={"preset": "standard"},
        budgets={
            "max_review_rounds": 2,
            "max_repair_rounds": 2,
            "max_same_finding_repeats": 2,
            "extra_token_multiplier": 1.0,
            "max_wall_time_s": 60,
        },
        owner_instance_id="inst-test",
    )


def test_o4a_p1_research_trace_does_not_invalidate_verified_receipt(tmp_path: Path) -> None:
    store = Store(tmp_path / "openai4s.db")
    repo = store._auto_mode
    project = store.create_project(name="O4a")
    root = store.new_frame(project_id=project["project_id"], kind="turn", status="processing")
    _start_auto_run(store, root, run_id="run-o4a-1", turn_id="turn-1")
    text = "Verified scientific answer."
    cand_sha = gateway.hashlib.sha256(text.encode("utf-8")).hexdigest()
    msg = store.add_message(
        root_frame_id=root,
        branch_id=root,
        frame_id=root,
        role="assistant",
        content=text,
        metadata={
            "review_status": "candidate",
            "gates_completion": True,
            "unverified": True,
            "turn_id": "turn-1",
            "execution_id": "exec-run-o4a-1",
            "candidate_content_sha256": cand_sha,
        },
    )
    msg_id = msg["message_id"]
    run = repo._run_locked("run-o4a-1")
    promotion = {
        "message_id": msg_id,
        "root_frame_id": root,
        "branch_id": root,
        "frame_id": root,
        "expected_content": text,
        "content": text,
        "metadata": {
            "review_status": "verified",
            "gates_completion": True,
            "unverified": False,
            "turn_id": "turn-1",
            "execution_id": "exec-run-o4a-1",
            "candidate_content_sha256": cand_sha,
            "reviewed_content_sha256": cand_sha,
        },
    }
    now = int(time.time() * 1000)
    with repo._lock:
        repo._connection.execute("BEGIN IMMEDIATE")
        receipt = repo._promote_terminal_message_locked(
            run, promotion, expected_status="verified", published_at=now, replay=False
        )
        repo._connection.execute(
            "UPDATE auto_mode_runs SET status='verified', finished_at=? WHERE run_id=?",
            (now, "run-o4a-1"),
        )
        repo._connection.commit()
    # Post-promotion routine metadata write performed by gateway.py.
    store.update_message_metadata(
        msg_id,
        {"research_trace": {"steps": [{"kind": "tool", "name": "read_file"}]}},
    )
    run_after = repo._run_locked("run-o4a-1")
    repo._assert_terminal_message_receipt_locked(run_after, receipt)


def test_o4a_p2_unknown_token_settlement_persists_circuit_trip(tmp_path: Path) -> None:
    store = Store(tmp_path / "openai4s.db")
    repo = store._auto_mode
    project = store.create_project(name="Budget")
    root = store.new_frame(project_id=project["project_id"], kind="turn", status="processing")
    _start_auto_run(store, root, run_id="run-o4a-2", turn_id="turn-b")
    repo.freeze_budget_initial_tokens("run-o4a-2", 10, extra_token_multiplier=1.0)
    res = repo.reserve_budget(
        run_id="run-o4a-2",
        admission_id="tok-unk-1",
        consumer="token",
        action_group_id="grp-b",
        amount=5,
        token_upper_bound=5,
    )
    admission_id = res["reservation"]["admission_id"]
    # Simulate overspend by bumping used tokens above the frozen limit.
    repo._connection.execute(
        "UPDATE auto_mode_budget_state SET computed_extra_token_limit=1 WHERE run_id=?",
        ("run-o4a-2",),
    )
    repo._connection.commit()
    with pytest.raises(AutoBudgetDenied):
        repo.mark_budget_unknown(admission_id)
    row = repo._connection.execute(
        "SELECT state FROM auto_mode_budget_reservations WHERE admission_id=?",
        (admission_id,),
    ).fetchone()
    assert row["state"] == "unknown"
    proj = repo.project_budget("run-o4a-2")
    assert proj is not None and proj.get("circuit_reason") == "budget_exhausted"


def test_o4a_p2_second_plain_commit_cannot_rewrite_amount(tmp_path: Path) -> None:
    store = Store(tmp_path / "openai4s.db")
    repo = store._auto_mode
    project = store.create_project(name="Budget2")
    root = store.new_frame(project_id=project["project_id"], kind="turn", status="processing")
    _start_auto_run(store, root, run_id="run-o4a-3", turn_id="turn-c")
    res = repo.reserve_budget(
        run_id="run-o4a-3",
        admission_id="tok-commit-1",
        consumer="token",
        action_group_id="grp-c",
        amount=1000,
        token_upper_bound=1000,
    )
    admission_id = res["reservation"]["admission_id"]
    repo.commit_budget(admission_id, committed_amount=1000)
    with pytest.raises(AutoBudgetConflictError):
        repo.commit_budget(admission_id, committed_amount=1)
    # Explicit reconcile is still allowed.
    rec = repo.reconcile_budget(admission_id, committed_amount=500)
    assert rec["reservation"]["committed_amount"] == 500


def test_o4a_p2_abandoned_started_attempt_counts_as_uncertain(tmp_path: Path) -> None:
    store = Store(tmp_path / "openai4s.db")
    repo = store._auto_mode
    repo._connection.execute(
        "INSERT INTO execution_attempts("
        "attempt_id,group_id,producing_cell_id,attempt_ordinal,state_revision,"
        "generation_id,owner_instance_id,allocated_at,started_at,terminal_state,finished_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("att-1", "grp-1", "cell-1", 1, 1, 1, "inst-test", 1, 2, "abandoned", 3),
    )
    repo._connection.execute(
        "INSERT INTO execution_attempts("
        "attempt_id,group_id,producing_cell_id,attempt_ordinal,state_revision,"
        "generation_id,owner_instance_id,allocated_at,started_at,terminal_state,finished_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("att-2", "grp-2", "cell-2", 1, 1, 1, "inst-test", 1, None, "abandoned", 3),
    )
    repo._connection.commit()
    assert repo._repair_ledger_is_uncertain_locked("grp-1") is True
    assert repo._repair_ledger_is_uncertain_locked("grp-2") is False


# --------------------------------------------------------------------------- #
#  O9b P1-1: setup --update refuses immutable managed generation
# --------------------------------------------------------------------------- #


def test_o9b_setup_update_refuses_immutable_generation(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    envs_root = tmp_path / "environments"
    store = EnvironmentStore(envs_root)
    gen_dir = envs_root / "python" / "generations" / "env-testgen"
    prefix = gen_dir / "prefix"
    prefix.mkdir(parents=True)
    spec_file = tmp_path / "python.yml"
    spec_file.write_text("name: python\n", encoding="utf-8")
    manifest = {
        "generation_id": "env-testgen",
        "name": "python",
        "state": READY,
        "spec_sha256": "deadbeef",
        "tool": "micromamba",
        "created_at": 1.0,
        "packages": [],
        "prefix": str(prefix),
        "spec_path": str(spec_file),
        "verify": {"ok": True},
        "error": None,
    }
    (gen_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(cli_main, "_find_conda_tool", lambda: "micromamba")
    monkeypatch.setattr(cli_main, "_envs_dir", lambda: tmp_path)
    monkeypatch.setattr(cli_main, "_existing_envs", lambda: {"python": prefix})
    monkeypatch.setattr(
        cli_main.subprocess,
        "run",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not mutate")),
    )
    args = SimpleNamespace(
        only="python", profile=None, update=True, dry_run=False
    )
    assert cli_main.cmd_setup(args) == 1
    assert "env apply python" in capsys.readouterr().err
    # Also refuses in dry-run mode.
    args.dry_run = True
    assert cli_main.cmd_setup(args) == 1
    assert store.get("python", "env-testgen").state != STAGING


# --------------------------------------------------------------------------- #
#  O11 P1-1 & P2-3: stdin lifeline & cmd_status exit 2 on TimeoutError/OSError
# --------------------------------------------------------------------------- #


def test_o11_stdin_lifeline_signals_sigterm_on_eof(monkeypatch) -> None:
    signals: list[tuple[int, int]] = []
    r_fd, w_fd = os.pipe()
    try:
        monkeypatch.setattr(cli_main.os, "kill", lambda pid, sig: signals.append((pid, sig)))
        stop = threading.Event()
        thread = cli_main._start_stdin_lifeline(stop, fd=r_fd)
        os.close(w_fd)
        w_fd = -1
        thread.join(timeout=2.0)
        assert not thread.is_alive()
        assert signals == [(os.getpid(), signal.SIGTERM)]
    finally:
        if w_fd >= 0:
            os.close(w_fd)
        os.close(r_fd)


@pytest.mark.parametrize("err", [TimeoutError("timed out"), OSError("reset")])
def test_o11_cmd_status_returns_2_on_os_or_timeout_error(
    monkeypatch, tmp_path: Path, capsys, err
) -> None:
    cfg = Config(data_dir=tmp_path)
    monkeypatch.setattr(cli_main, "get_config", lambda: cfg)
    monkeypatch.setattr(cli_main, "_read_pid", lambda _cfg: 12345)
    monkeypatch.setattr(cli_main, "_daemon_alive", lambda _cfg, _pid: True)
    monkeypatch.setattr(cli_main, "_recorded_endpoint", lambda _cfg, _pid: None)
    monkeypatch.setattr(
        cli_main,
        "_open_daemon",
        lambda *_a, **_kw: (_ for _ in ()).throw(err),
    )
    assert cli_main.cmd_status(SimpleNamespace(json=False)) == 2
    assert "unreachable" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
#  O9a P1-2: cell_run leases Python kernels and closes lease on failure
# --------------------------------------------------------------------------- #


def test_o9a_cell_run_leases_python_kernel_and_closes_on_failure(tmp_path: Path) -> None:
    from openai4s.server.cell_run import CaptureResult, CellExecutionPorts

    py_lease = SimpleNamespace(kernel=object(), generation_id=1)
    shutdowns: list[object] = []
    seen_leases: list[object] = []
    session = SimpleNamespace(
        root_frame_id="s-py",
        project_id="p",
        workspace=tmp_path,
        cell_index=0,
        kernels=SimpleNamespace(
            lease=lambda lang: py_lease if lang == "python" else None,
            shutdown_if_current=lambda lease: shutdowns.append(lease),
            status=lambda _lang: {},
        ),
    )

    def run_cell(_s, _req, _cid, _cb, lease):
        seen_leases.append(lease)
        raise RuntimeError("mid-cell callback crash")

    ports = CellExecutionPorts(
        prepare_language=lambda _s, _lang: None,
        kernel_id=lambda _s, _lang: "k-py-1",
        snapshot=lambda _ws: {},
        protect_versions=lambda _s: None,
        safety_refusal=lambda _s, _code, _lang: None,
        run=run_cell,
        capture=lambda _s, _idx, _cid, _before, _emit, _title, _events: CaptureResult(
            artifacts=(), events=(), env_name="base", provenance_error=None
        ),
        emit_artifact_step=lambda *a, **kw: None,
        record_cell=lambda *a, **kw: None,
    )
    runner = CellExecutionService(ports, id_factory=lambda: "cell-py-1")
    with pytest.raises(RuntimeError, match="mid-cell callback crash"):
        runner.execute(
            session,
            CellRequest(code="1 + 1", language="python", origin="user"),
            lambda _e: None,
        )
    assert seen_leases == [py_lease]
    assert shutdowns == [py_lease]


# --------------------------------------------------------------------------- #
#  O5 C3: CodeDraftStreamer skips scanning when no triple backtick is present
# --------------------------------------------------------------------------- #


def test_o5_code_draft_streamer_skips_scan_without_triple_backticks(monkeypatch) -> None:
    from openai4s.server import agent_run

    real_scan = agent_run._first_code_draft
    calls = 0

    def spy_scan(text: str):
        nonlocal calls
        calls += 1
        return real_scan(text)

    monkeypatch.setattr("openai4s.server.agent_run._first_code_draft", spy_scan)
    sent: list[dict] = []
    streamer = CodeDraftStreamer(sent.append, "f1", 1)
    for _ in range(10):
        streamer.feed("plain scientific prose line\n")
    streamer.finalize("final prose without fences")
    assert calls == 0
    assert sent == []
    streamer.feed("```python\nx = 1\n```")
    streamer.finalize(streamer.acc)
    assert calls >= 1
    assert any(e.get("language") == "python" for e in sent)


# --------------------------------------------------------------------------- #
#  O6 P2-2: session deletion removes pii-mappings/<root_frame_id>
# --------------------------------------------------------------------------- #


def test_o6_session_deletion_removes_pii_mappings(tmp_path: Path) -> None:
    store = Store(tmp_path / "openai4s.db")
    project = store.create_project(name="PII")
    root = store.new_frame(project_id=project["project_id"], kind="turn", status="done")
    mapping_dir = tmp_path / "pii-mappings" / root
    mapping_dir.mkdir(parents=True)
    (mapping_dir / "data.mapping.json").write_text("{}", encoding="utf-8")
    svc = SessionDeletionService(
        store,
        data_dir=tmp_path,
        cas=WorkspaceCAS(tmp_path / "cas"),
        drop_runtime=lambda *_a: None,
        drop_resume_window=lambda *_a: None,
    )
    svc.delete_session(root)
    assert not mapping_dir.exists()
    assert not (tmp_path / "pii-mappings").exists()


# --------------------------------------------------------------------------- #
#  O1 P2-4: _replay_review_publish_journal replays committed v2 files cleanly
# --------------------------------------------------------------------------- #


def test_o1_p2_4_replay_review_publish_journal_restores_file_and_clears_key(
    tmp_path: Path,
) -> None:
    from openai4s.server.artifacts import ArtifactManager

    store = Store(tmp_path / "openai4s.db")
    project = store.create_project(name="Replay")
    root = store.new_frame(project_id=project["project_id"], kind="turn", status="done")
    ws = tmp_path / "ws"
    ws.mkdir()
    snap = tmp_path / "snap.txt"
    data = b"revised artifact body"
    snap.write_bytes(data)
    checksum = gateway.hashlib.sha256(data).hexdigest()
    target = ws / "report.txt"
    key = "osd.review.publish_journal:test123"
    payload = {
        "workspace": str(ws),
        "root_frame_id": root,
        "entries": [
            {
                "artifact_id": None,
                "version_id": None,
                "target": str(target),
                "snapshot_path": str(snap),
                "checksum": checksum,
                "size_bytes": len(data),
            }
        ],
    }
    raw = json.dumps(payload)
    store.set_setting(key, raw)
    runner = SimpleNamespace(
        store=store,
        artifacts=ArtifactManager(
            data_dir=tmp_path,
            store=store,
            workspace_for=lambda _rid: ws,
            broadcast=lambda *_a: None,
            guess_content_type=lambda _name: "text/plain",
            checksum=lambda p: gateway.hashlib.sha256(p.read_bytes()).hexdigest(),
            recover_uploads=False,
        ),
    )
    assert gateway.SessionRunner._replay_review_publish_journal(runner, key, raw) is True
    assert target.read_bytes() == data
    assert store.get_setting(key) is None


# --------------------------------------------------------------------------- #
#  O2 P2-2: run_message with frozen_binding preserves accepted None effort/tier
# --------------------------------------------------------------------------- #


def test_o2_p2_2_queued_message_preserves_none_effort_and_tier() -> None:
    src = Path(gateway.__file__).read_text(encoding="utf-8")
    assert "if frozen_binding is not None:" in src
    assert "use_stored_fallback=False" in src
    runner = SimpleNamespace(
        _llm_cfg=lambda _st, *, apply_user_key=True, binding=gateway._BINDING_UNSET: SimpleNamespace(
            provider="openai", model="o3-mini", base_url=""
        ),
        _effort_and_speed_capabilities=lambda *_a: (
            {"supported": True, "levels": ["low", "medium", "high"]},
            {"supported": True},
        ),
        store=SimpleNamespace(
            get_frame=lambda _rid: {"effort": "high", "service_tier": "fast"},
            update_frame=lambda *a, **kw: None,
        ),
    )
    st = SimpleNamespace(root_frame_id="s1", frozen_model_binding=("p1", 1))
    assert (
        gateway.SessionRunner._approved_effort(
            runner, st, None, persist=False, binding=("p1", 1), use_stored_fallback=False
        )
        is None
    )
    assert (
        gateway.SessionRunner._approved_service_tier(
            runner, st, None, persist=False, binding=("p1", 1), use_stored_fallback=False
        )
        is None
    )


# --------------------------------------------------------------------------- #
#  O2 P2-6: R restart bootstraps .osd_rlibs into .libPaths()
# --------------------------------------------------------------------------- #


def test_o2_p2_6_r_restart_bootstraps_osd_rlibs(monkeypatch, tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / ".osd_rlibs").mkdir(parents=True)
    executed: list[str] = []
    kernel = SimpleNamespace(
        execute=lambda code, origin="system": executed.append(code) or {"stdout": "", "stderr": ""}
    )
    lease = SimpleNamespace(kernel=kernel, key="r")
    st = SimpleNamespace(
        root_frame_id="s-r",
        workspace=ws,
        r_env_name=None,
        kernels=SimpleNamespace(
            lease=lambda _lang: None,
            ensure=lambda _lang, _want, _factory: lease,
        ),
    )
    runner = SimpleNamespace(
        _ensure_runtime=lambda _st: SimpleNamespace(active_r_env="r"),
        _placement_workspace=lambda _st: None,
        _kernel_read_isolation=lambda _st: None,
    )
    monkeypatch.setattr(gateway, "bootstrap_r_generation", lambda *_a, **_kw: {})
    assert gateway.SessionRunner._ensure_r_kernel(runner, st) is None
    assert any(".osd_rlibs" in code and ".libPaths" in code for code in executed)
