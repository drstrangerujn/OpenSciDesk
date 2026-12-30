"""Phase 0 hardening tests for sandbox, proxy gating, auto-budget, and review sync."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from openai4s.config import AutoModeBudgets, Config, RoadmapFeatureFlags
from openai4s.host_dispatch import HostDispatcher
from openai4s.security import sandbox
from openai4s.server.auto_budget import AutoBudgetDenied
from openai4s.server.completion_gate import CompletionGateService
from openai4s.server.completions import cancellation_marker
from openai4s.server.gateway import SessionRunner, SessionState
from openai4s.server.scientific_review import ScientificReviewService
from openai4s.storage.auto_mode import AutoModeRepository
from openai4s.store import Store
from openscidesk import router as osd_router


class _DummyHandler:
    def __init__(self) -> None:
        self.status = 0
        self.body: dict | None = None

    def _json(self, body: dict, status: int = 200) -> None:
        self.body = body
        self.status = status


def test_bwrap_masks_knowledge_and_aside_dbs_and_skips_volatile_suffixes(
    monkeypatch, tmp_path
):
    data_dir = tmp_path / "data"
    ws = data_dir / "agent-workspaces" / "sess-1"
    ws.mkdir(parents=True)
    for name in (
        "openai4s.db",
        "openai4s.db-wal",
        "openai4s.db-shm",
        "openai4s.db-journal",
        "osd_knowledge.db",
        "osd_aside.db",
    ):
        (data_dir / name).write_text("secret-db-bytes", encoding="utf-8")

    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(data_dir))
    entries = sandbox._default_secret_read_denials(ws)
    targets = [path for _kind, path in entries]
    assert any(p.endswith("osd_knowledge.db") for p in targets)
    assert any(p.endswith("osd_aside.db") for p in targets)

    masks = sandbox._bwrap_read_masks(entries)
    assert not any(
        str(x).endswith(("-wal", "-shm", "-journal")) for x in masks
    )

    if sys.platform == "linux" and sandbox.shutil.which("bwrap"):
        sb = sandbox.create_kernel_sandbox(ws, mode="auto")
        try:
            if sb.status.enforced:
                cmd = sb.wrap_command(
                    [
                        sys.executable,
                        "-c",
                        (
                            "import json, pathlib, sys; "
                            "p = pathlib.Path(sys.argv[1]); "
                            "print(json.dumps({"
                            "'main': (p / 'openai4s.db').exists(), "
                            "'kb': (p / 'osd_knowledge.db').exists(), "
                            "'aside': (p / 'osd_aside.db').exists(), "
                            "'ws': pathlib.Path(sys.argv[2]).is_dir()"
                            "}))"
                        ),
                        str(data_dir),
                        str(ws),
                    ]
                )
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10, pass_fds=sb.popen_pass_fds())
                if proc.returncode == 0 and proc.stdout.strip():
                    res = json.loads(proc.stdout.strip().splitlines()[-1])
                    assert res == {
                        "main": False,
                        "kb": False,
                        "aside": False,
                        "ws": True,
                    }
        finally:
            sb.close()


def test_proxy_and_non_loopback_force_sandbox_and_refuse_off(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()

    monkeypatch.setenv("OPENAI4S_TRUSTED_PROXY_ORIGINS", "https://science.example")
    monkeypatch.delenv("OPENAI4S_HOST", raising=False)
    with pytest.raises(sandbox.SandboxUnavailableError, match="off"):
        sandbox.create_kernel_sandbox(ws, mode="off")
    with pytest.raises(sandbox.SandboxUnavailableError):
        sandbox.create_kernel_sandbox(ws, mode="auto", which=lambda _: None)

    monkeypatch.delenv("OPENAI4S_TRUSTED_PROXY_ORIGINS", raising=False)
    monkeypatch.setenv("OPENAI4S_HOST", "0.0.0.0")
    with pytest.raises(sandbox.SandboxUnavailableError, match="off"):
        sandbox.create_kernel_sandbox(ws, mode="off")
    with pytest.raises(sandbox.SandboxUnavailableError):
        sandbox.create_kernel_sandbox(ws, mode="auto", which=lambda _: None)


def test_proxy_hides_project_folder_tools_and_exposes_capabilities(tmp_path):
    store = Store(tmp_path / "openai4s.db")
    try:
        sid = store.new_frame(kind="session", name="cap-test")
        proxy_cfg = Config(
            data_dir=tmp_path,
            host="127.0.0.1",
            trusted_proxy_origins=("https://science.example",),
        )
        local_cfg = Config(data_dir=tmp_path, host="127.0.0.1")

        proxy_names = {
            t.name
            for t in HostDispatcher(proxy_cfg, frame_id=sid).tool_catalog().tools()
        }
        local_names = {
            t.name
            for t in HostDispatcher(local_cfg, frame_id=sid).tool_catalog().tools()
        }
        for name in (
            "project_list_dir",
            "project_read_file",
            "project_glob",
            "project_grep",
            "project_import_file",
        ):
            assert name not in proxy_names
            assert name in local_names

        h_proxy = _DummyHandler()
        assert osd_router.handle(
            h_proxy, "GET", "/osd/capabilities", {}, proxy_cfg, store, None
        )
        assert h_proxy.status == 200
        assert h_proxy.body is not None
        assert h_proxy.body["local_project_folders_enabled"] is False
        assert h_proxy.body["async_review_enabled"] is True

        h_local = _DummyHandler()
        assert osd_router.handle(
            h_local, "GET", "/osd/capabilities", {}, local_cfg, store, None
        )
        assert h_local.status == 200
        assert h_local.body is not None
        assert h_local.body["local_project_folders_enabled"] is True
    finally:
        store.close()


def test_distinct_native_tools_advance_evidence_while_duplicates_still_trip(tmp_path):
    store = Store(tmp_path / "openai4s.db")
    try:
        pid = store.create_project(name="Budget Delta")["project_id"]
        sid = store.new_frame(kind="session", name="Budget Delta", project_id=pid)
        store.ensure_session_branch(root_frame_id=sid, branch_id=sid)
        run_id = "auto-run-delta"
        store.start_auto_mode_run(
            run_id=run_id,
            idempotency_key="turn-delta:auto-run",
            root_frame_id=sid,
            branch_id=sid,
            turn_id="turn-delta",
            execution_id="exec-delta",
            mode="auto_fix",
            selection={"preset": "autonomous", "result_review_mode": "auto_fix"},
            budgets=asdict(
                AutoModeBudgets(
                    same_action_no_delta_limit=3, no_progress_turn_limit=5
                )
            ),
            owner_instance_id="daemon-1",
        )
        runner = SessionRunner.__new__(SessionRunner)
        runner.store = store
        runner.cfg = Config(data_dir=tmp_path)
        runner.recovery = SimpleNamespace(touch=lambda _st: None)
        ws = tmp_path / "ws"
        ws.mkdir()
        st = SimpleNamespace(
            root_frame_id=sid,
            branch_id=sid,
            workspace=str(ws),
            active_auto_mode_run_id=run_id,
            active_action_group_id=None,
            cell_index=1,
            auto_budget_terminal_reason=None,
            cancel=threading.Event(),
            dispatcher=SimpleNamespace(control_tool_execution_metadata=lambda _n: {}),
        )
        st.active_action_ledger = SimpleNamespace(current_group_id="grp-1")

        # 6 distinct tool calls must not trip no_progress_turn_limit=5
        for i in range(6):
            call = {"id": f"c-{i}", "name": "read_file", "arguments": {"path": f"f{i}.txt"}}
            res = runner._invoke_control_with_auto_budget(
                st, call, lambda _e: None, lambda idx=i: (f"content-{idx}", True)
            )
            assert res == (f"content-{i}", True)
            model_adm = runner._admit_auto_budget(
                st,
                consumer="model",
                action_group_id=f"model-{i}",
            )
            runner._settle_auto_budget(model_adm, started=True)

        # Identical repeated calls + identical output do NOT reset same-action streak
        dup_call = {"id": "dup", "name": "read_file", "arguments": {"path": "same.txt"}}
        # Initial distinct call advances delta once; next 3 identical calls trip at limit=3
        with pytest.raises(AutoBudgetDenied, match="same Auto Mode action"):
            for i in range(5):
                call = {**dup_call, "id": f"dup-{i}"}
                runner._invoke_control_with_auto_budget(
                    st, call, lambda _e: None, lambda: ("identical-output", True)
                )
    finally:
        store.close()


def test_decode_run_and_localized_cancellation_markers():
    paused_budget = AutoModeRepository._decode_run(
        {
            "run_id": "r1",
            "status": "paused",
            "terminal_reason": "loop_detected",
            "selection_json": "{}",
            "budgets_json": "{}",
            "candidate_artifact_ids_json": "[]",
            "candidate_version_ids_json": "[]",
        }
    )
    assert paused_budget["terminal_state"] == "budget_stopped"
    assert paused_budget["resumable"] is False

    paused_user = AutoModeRepository._decode_run(
        {
            "run_id": "r2",
            "status": "paused",
            "terminal_reason": None,
            "selection_json": "{}",
            "budgets_json": "{}",
            "candidate_artifact_ids_json": "[]",
            "candidate_version_ids_json": "[]",
        }
    )
    assert paused_user["terminal_state"] == "paused"
    assert paused_user["resumable"] is True

    assert (
        cancellation_marker("auto_budget", "zh", terminal_reason="loop_detected")
        == "_已停止：检测到重复无进展循环。_"
    )
    assert (
        cancellation_marker("auto_budget", "en", terminal_reason="wall_time_s")
        == "_Stopped: the Auto Mode time limit was reached._"
    )
    assert (
        cancellation_marker("auto_budget", "en", terminal_reason="max_tool_calls")
        == "_Stopped: the Auto Mode budget was reached._"
    )


def test_review_enablement_step_double_write_latest_sync_and_goal_context(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("OPENSCIDESK_REVIEW_SLOTS", raising=False)
    store = Store(tmp_path / "openai4s.db")
    try:
        (tmp_path / "osd_knowledge.db").write_bytes(b"")
        cfg = Config(
            data_dir=tmp_path,
            roadmap_features=RoadmapFeatureFlags(
                stage2_auto_run_storage=True,
                stage4_review_completion_gate=True,
            ),
        )
        svc = ScientificReviewService(store=store, config=cfg)
        sid = store.new_frame(kind="session", name="Rev test")
        assert svc._osd_review_enabled(sid) is False

        emitted: list[dict] = []
        findings = [{"severity": "medium", "evidence": "check denominator"}]
        svc._persist_review_step(
            sid,
            {
                "verdict": "fail",
                "summary": "Issues found",
                "findings": findings,
                "coverage": {"checked_artifacts": 1},
                "snapshot": {"snapshot_sha256": "abc"},
            },
            emit=emitted.append,
            gates_completion=True,
            step_id="rev-step-1",
        )
        assert emitted[-1]["output"]["findings"] == findings
        assert emitted[-1]["output"]["issues"] == findings
        assert emitted[-1]["output"]["coverage"] == {"checked_artifacts": 1}

        store.set_setting(
            f"osd.review.latest:{sid}",
            json.dumps(
                {
                    "session_id": sid,
                    "review_run_id": "rev-run-1",
                    "status": "candidate",
                }
            ),
        )
        gate_svc = CompletionGateService(
            store=store, config=cfg, scientific_review=svc
        )
        cfg.roadmap_features = RoadmapFeatureFlags(stage2_auto_run_storage=False)
        store.ensure_session_branch(root_frame_id=sid, branch_id=sid)
        msg = store.add_message(
            root_frame_id=sid,
            branch_id=sid,
            role="assistant",
            content="Draft answer",
            frame_id=sid,
            metadata={
                "review_status": "candidate",
                "gates_completion": True,
                "turn_id": "t1",
                "execution_id": "e1",
            },
        )
        import hashlib

        digest = hashlib.sha256(b"Draft answer").hexdigest()
        gate_result = {
            "terminal": "completed_with_issues",
            "status": "completed_with_issues",
            "reason": "issues",
            "user_truth": "Completed · unverified · 1 unresolved issues",
            "root_frame_id": sid,
            "branch_id": sid,
            "turn_id": "t1",
            "execution_id": "e1",
            "run_id": "run-x",
            "durable_review": {"review_run_id": "rev-run-1"},
            "final_answer": "Draft answer",
        }
        finalized = gate_svc.finalize_after_delivery(
            root_frame_id=sid,
            branch_id=sid,
            result=gate_result,
            delivered=True,
            emit=None,
            message_id=msg["message_id"],
            expected_message_content="Draft answer",
            promoted_message_content="Draft answer",
            message_metadata={
                "review_status": "completed_with_issues",
                "user_truth": "Completed · unverified · 1 unresolved issues",
                "gates_completion": True,
                "unverified": True,
                "review_run_id": "rev-run-1",
                "turn_id": "t1",
                "execution_id": "e1",
                "candidate_content_sha256": digest,
                "reviewed_content_sha256": digest,
            },
        )
        assert finalized["finalized"] is True, finalized
        latest = json.loads(store.get_setting(f"osd.review.latest:{sid}"))
        assert latest["status"] == "completed_with_issues"
        assert latest["unverified"] is True

        st = SimpleNamespace(
            messages=[
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "Initial goal: build summary table & slides"},
                {"role": "assistant", "content": "working"},
            ]
        )
        combined = SessionRunner._review_user_request(st, "How much budget left?")
        assert "[Initial session goal]" in combined
        assert "build summary table & slides" in combined
        assert "[Current turn request]" in combined
        assert "How much budget left?" in combined
    finally:
        store.close()
