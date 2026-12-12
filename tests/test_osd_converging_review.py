"""Regression tests for converging multi-round tool-enabled review, skill sandbox, L0 logs, and HPC polling."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from openai4s.agent.progress_circuit import (
    COMPUTE_POLL_SAME_ACTION_THRESHOLD,
    PROGRESS_REASON_SAME_ACTION,
    SAME_ACTION_THRESHOLD,
    ProgressCircuit,
)
from openai4s.config import Config, LLMConfig
from openai4s.egress import check_url
from openai4s.host_dispatch import build_dispatcher
from openai4s.server import gateway as gateway_mod
from openai4s.server.skill_network_admission import (
    bindings_for,
    constrain_check_url,
    frame_scope,
    reset_bindings,
)
from openscidesk.dual_slot.profiles import ModelProfile, ModelSlotConfig
from openscidesk.review.convergence import ConvergenceTracker
from openscidesk.review.deterministic_gates import run_deterministic_gates
from openscidesk.review.fast_auditor import run_fast_audit


def _finding(cat: str, ref: str, *, severity: str = "high", needs_user: bool = False) -> dict:
    item = {
        "severity": severity,
        "category": cat,
        "claim_ref": ref,
        "evidence": f"Issue in {ref}",
        "suggested_fix": f"Fix {ref}",
        "anchor": {"kind": "markdown_line", "target": "candidate", "index": 1},
    }
    if needs_user:
        item["needs_user_input"] = True
    return item


def test_convergence_tracker_allows_up_to_5_shrinking_rounds_and_stops_on_verify():
    tracker = ConvergenceTracker(max_rounds=5)
    # Round 0: 3 issues
    d0 = tracker.evaluate(
        round_index=0,
        verdict="fail",
        actionable=[_finding("c", "a"), _finding("c", "b"), _finding("c", "d")],
        answer_sha256="sha0",
        activity_cursor=(1, 0),
    )
    assert d0.should_continue is True and d0.stop_reason == "continue"

    # Round 1: fixed a, 2 left
    d1 = tracker.evaluate(
        round_index=1,
        verdict="fail",
        actionable=[_finding("c", "b"), _finding("c", "d")],
        answer_sha256="sha1",
        activity_cursor=(2, 0),
    )
    assert d1.should_continue is True and d1.resolved_count == 1

    # Round 2: fixed b, 1 left
    d2 = tracker.evaluate(
        round_index=2,
        verdict="fail",
        actionable=[_finding("c", "d")],
        answer_sha256="sha2",
        activity_cursor=(3, 0),
    )
    assert d2.should_continue is True and d2.resolved_count == 1

    # Round 3: all fixed -> verified
    d3 = tracker.evaluate(
        round_index=3,
        verdict="pass",
        actionable=[],
        answer_sha256="sha3",
        activity_cursor=(4, 0),
    )
    assert d3.should_continue is False and d3.stop_reason == "verified"


def test_convergence_tracker_halts_immediately_when_findings_not_fixed():
    tracker = ConvergenceTracker(max_rounds=5)
    assert tracker.evaluate(
        round_index=0,
        verdict="fail",
        actionable=[_finding("unsupported", "claim_a")],
        answer_sha256="sha0",
        activity_cursor=(1, 0),
    ).should_continue is True

    # Round 1 changed wording but failed to resolve claim_a -> MUST stop immediately
    d1 = tracker.evaluate(
        round_index=1,
        verdict="fail",
        actionable=[_finding("unsupported", "claim_a")],
        answer_sha256="sha1",
        activity_cursor=(2, 0),
    )
    assert d1.should_continue is False
    assert d1.stop_reason == "no_convergence"


def test_convergence_tracker_halts_on_oscillation_divergence_no_change_and_cap():
    # Oscillation: {a} -> {b} -> {a}
    t_osc = ConvergenceTracker(max_rounds=5)
    assert t_osc.evaluate(
        round_index=0, verdict="fail", actionable=[_finding("c", "a")], answer_sha256="s0", activity_cursor=(1, 0)
    ).should_continue is True
    assert t_osc.evaluate(
        round_index=1, verdict="fail", actionable=[_finding("c", "b")], answer_sha256="s1", activity_cursor=(2, 0)
    ).should_continue is True
    d_osc = t_osc.evaluate(
        round_index=2, verdict="fail", actionable=[_finding("c", "a")], answer_sha256="s2", activity_cursor=(3, 0)
    )
    assert d_osc.should_continue is False and d_osc.stop_reason == "loop_detected"

    # Divergence: 1 issue -> 2 issues
    t_div = ConvergenceTracker(max_rounds=5)
    assert t_div.evaluate(
        round_index=0, verdict="fail", actionable=[_finding("c", "a")], answer_sha256="s0", activity_cursor=(1, 0)
    ).should_continue is True
    d_div = t_div.evaluate(
        round_index=1,
        verdict="fail",
        actionable=[_finding("c", "b"), _finding("c", "d")],
        answer_sha256="s1",
        activity_cursor=(2, 0),
    )
    assert d_div.should_continue is False and d_div.stop_reason == "diverging_findings"

    # No material change
    t_noop = ConvergenceTracker(max_rounds=5)
    assert t_noop.evaluate(
        round_index=0, verdict="fail", actionable=[_finding("c", "a")], answer_sha256="same", activity_cursor=(1, 0)
    ).should_continue is True
    d_noop = t_noop.evaluate(
        round_index=1, verdict="fail", actionable=[_finding("c", "b")], answer_sha256="same", activity_cursor=(1, 0)
    )
    assert d_noop.should_continue is False and d_noop.stop_reason == "no_material_change"

    # Hard cap at 5 shrinking rounds (6 -> 5 -> 4 -> 3 -> 2 -> 1)
    t_cap = ConvergenceTracker(max_rounds=5)
    items = [_finding("c", f"f{i}") for i in range(6)]
    for r in range(6):
        dec = t_cap.evaluate(
            round_index=r,
            verdict="fail",
            actionable=items[r:],
            answer_sha256=f"s{r}",
            activity_cursor=(r + 1, 0),
        )
        if r < 5:
            assert dec.should_continue is True
        else:
            assert dec.should_continue is False
            assert dec.stop_reason == "max_repair_rounds_reached"


def test_model_slot_config_allows_0_to_5_rounds_default_5():
    assert ModelSlotConfig().max_repair_rounds == 5
    for rounds in range(6):
        assert ModelSlotConfig(max_repair_rounds=rounds).max_repair_rounds == rounds
    with pytest.raises(ValueError, match="0 to 5"):
        ModelSlotConfig(max_repair_rounds=6)
    with pytest.raises(ValueError, match="0 to 5"):
        ModelSlotConfig(max_repair_rounds=-1)


def test_deterministic_gates_ignores_zero_byte_hpc_job_logs_but_flags_empty_deliverable(tmp_path):
    (tmp_path / "hpc" / "job-abc").mkdir(parents=True)
    (tmp_path / "hpc" / "job-abc" / "stderr.log").write_bytes(b"")
    (tmp_path / "hpc" / "job-abc" / "stdout.log").write_bytes(b"")
    (tmp_path / "empty_table.csv").write_bytes(b"")

    clean_receipt = run_deterministic_gates(
        "Remote SSH job succeeded.",
        tmp_path,
        ["hpc/job-abc/stderr.log", "hpc/job-abc/stdout.log"],
    )
    assert clean_receipt["passed"] is True
    assert clean_receipt["findings"] == []

    bad_receipt = run_deterministic_gates(
        "Generated empty_table.csv.",
        tmp_path,
        ["hpc/job-abc/stderr.log", "empty_table.csv"],
    )
    assert bad_receipt["passed"] is False
    assert [f["claim_ref"] for f in bad_receipt["findings"]] == ["empty_table.csv"]


def test_native_load_skill_uses_sandbox_provider_and_empty_host_only_domains_do_not_block_pubmed(
    tmp_path, monkeypatch
):
    reset_bindings()
    skills = tmp_path / "skills"
    (skills / "remote-compute-ssh").mkdir(parents=True)
    (skills / "remote-compute-ssh" / "SKILL.md").write_text(
        "---\nname: remote-compute-ssh\ndescription: ssh\norigin: openai4s\n"
        "capabilities:\n  network:\n    mode: host_only\n    domains: []\n---\n# ssh\n",
        encoding="utf-8",
    )
    (skills / "single-cell-rna-analysis").mkdir(parents=True)
    (skills / "single-cell-rna-analysis" / "SKILL.md").write_text(
        "---\nname: single-cell-rna-analysis\ndescription: sc\norigin: openai4s\n"
        "capabilities:\n  network:\n    mode: none\n    domains: []\n---\n# sc\n",
        encoding="utf-8",
    )
    cfg = Config(data_dir=tmp_path / "data", skills_dir=skills)
    disp = build_dispatcher(cfg, frame_id="frame-ssh-ok", workspace=tmp_path)
    try:
        # Case 1: Degraded sandbox refuses host_only WITHOUT poisoning frame bindings.
        disp.sandbox_status_provider = lambda: {
            "enforced": False,
            "self_test_passed": False,
            "network_policy": "not_enforced",
            "backend": None,
        }
        refused = disp._m_load_skill("remote-compute-ssh")
        assert "error" in refused
        assert bindings_for("frame-ssh-ok") == ()
        # Subsequent none-mode skill still loads cleanly!
        sc_ok = disp._m_load_skill("single-cell-rna-analysis")
        assert sc_ok.get("name") == "single-cell-rna-analysis"

        # Case 2: Enforced sandbox admits native load_skill for remote-compute-ssh,
        # and empty domains: [] does NOT block PubMed or docs URLs.
        disp.frame_id = "frame-ssh-enforced"
        disp.sandbox_status_provider = lambda: {
            "enforced": True,
            "self_test_passed": True,
            "network_policy": "blocked",
            "backend": "bwrap",
        }
        loaded = disp._m_load_skill("remote-compute-ssh")
        assert loaded.get("name") == "remote-compute-ssh"
        with frame_scope("frame-ssh-enforced"):
            assert constrain_check_url("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi") is None
            assert constrain_check_url("https://scanpy.readthedocs.io/en/stable/") is None
            check_url("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi")
    finally:
        disp.store.close()
        reset_bindings()


def test_progress_circuit_tolerates_active_compute_result_polling_up_to_ceiling():
    circuit = ProgressCircuit()
    call = SimpleNamespace(
        name="compute_result",
        arguments={"provider": "ssh:hospital", "job_id": "job-123"},
        parse_error=None,
    )
    running_msg = [
        {
            "role": "tool",
            "name": "compute_result",
            "is_error": False,
            "content": '[Tool: compute_result]\n{"status": "running", "job_id": "job-123"}',
        }
    ]
    for _ in range(SAME_ACTION_THRESHOLD + 5):
        circuit.observe_native_batch((call,), running_msg)
        assert circuit.tripped is False

    # Still bounded at COMPUTE_POLL_SAME_ACTION_THRESHOLD so hung jobs cannot spin forever.
    while circuit.same_action_streak < COMPUTE_POLL_SAME_ACTION_THRESHOLD:
        circuit.observe_native_batch((call,), running_msg)
    assert circuit.tripped is True
    assert circuit.trip_reason == PROGRESS_REASON_SAME_ACTION


def test_fast_auditor_retries_once_on_empty_reasoning_model_content():
    author = ModelProfile(
        id="a", provider="openai", base_url="http://127.0.0.1:0", model="author", api_key="k"
    )
    reviewer = ModelProfile(
        id="r", provider="openai", base_url="http://127.0.0.1:0", model="z-ai/glm-5.3-flash", api_key="k"
    )
    limits_seen: list[int] = []

    def fake_send(_profile, _messages, *, max_tokens):
        limits_seen.append(max_tokens)
        if len(limits_seen) == 1:
            return {"content": "", "usage": {"input_tokens": 500, "output_tokens": 300}}
        return {
            "content": '{"verdict":"pass","findings":[]}',
            "usage": {"input_tokens": 500, "output_tokens": 30},
        }

    gate = run_deterministic_gates("Observed fold change 2.0 (n=10).", None, [])
    result = run_fast_audit(
        "Summarize fold change.",
        "Observed fold change 2.0 (n=10).",
        author_profile=author,
        reviewer_profile=reviewer,
        author_tokens=2048,
        gate_receipt=gate,
        reviewer_fn=fake_send,
        review_mode="review_only",
    )
    assert result["verdict"] == "pass"
    assert len(limits_seen) == 2
    assert limits_seen[1] > limits_seen[0]


def test_gateway_converging_review_runs_tool_repair_until_verified_and_suppresses_duplicates(
    tmp_path, monkeypatch
):
    events: list[dict] = []
    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="k", model="deepseek-chat"),
        max_turns=6,
    )
    runner = gateway_mod.SessionRunner(
        cfg, SimpleNamespace(emitter=lambda _fid: events.append), start_idle_sweeper=False
    )
    try:
        pid = runner.store.create_project(name="Converging Review")["project_id"]
        sid = runner.store.new_frame(kind="turn", name="Converge Sess", project_id=pid)
        ModelSlotConfig(
            author_profile_id="author",
            reviewer_profile_id="reviewer",
            review_mode="auto_fix",
            max_repair_rounds=5,
        ).save(runner.store)
        runner.store.set_setting("auto_review_enabled", "1")
        monkeypatch.setattr(runner, "_spawn_title_summary", lambda *a, **k: None)

        legacy_calls: list[int] = []
        async_calls: list[int] = []
        monkeypatch.setattr(runner, "_run_reviewer", lambda *a, **k: legacy_calls.append(1))
        monkeypatch.setattr(runner.async_review, "schedule", lambda **k: async_calls.append(1))

        # Round 0: submit draft; Round 1: list_dir tool + updated draft; Round 2: final fixed draft
        chat_stage = {"n": 0}

        def fake_chat(messages, llm_cfg, on_delta=None, **_kw):
            chat_stage["n"] += 1
            n = chat_stage["n"]
            if n == 1:
                summary = (
                    "Draft 0 claims 9 subchondral bone BML single-cell samples were found "
                    "on the hospital server without citing directory listings, file paths, "
                    "or checksum verification outputs."
                )
                call = {
                    "id": "fin-0",
                    "wire_id": "fin-0",
                    "name": "finalize_response",
                    "ordinal": 0,
                    "raw_arguments": json.dumps({"summary": summary, "completion_bullets": ["Drafted initial summary"]}),
                    "arguments": {"summary": summary, "completion_bullets": ["Drafted initial summary"]},
                    "parse_error": None,
                    "provider_meta": {"provider": "test"},
                }
                return {
                    "content": "",
                    "usage": {"input_tokens": 100, "output_tokens": 30},
                    "tool_calls": [call],
                    "assistant_message": {"role": "assistant", "content": "", "tool_calls": [call]},
                }
            if n == 2:
                # Repair round 1 uses a real workspace tool before finalizing!
                call = {
                    "id": "ls-1",
                    "wire_id": "ls-1",
                    "name": "list_dir",
                    "ordinal": 0,
                    "raw_arguments": '{"path":"."}',
                    "arguments": {"path": "."},
                    "parse_error": None,
                    "provider_meta": {"provider": "test"},
                }
                return {
                    "content": "",
                    "usage": {"input_tokens": 120, "output_tokens": 20},
                    "tool_calls": [call],
                    "assistant_message": {"role": "assistant", "content": "", "tool_calls": [call]},
                }
            if n == 3:
                summary = (
                    "Round 1 verified the workspace directory listing cleanly across the "
                    "9 subchondral bone single-cell sample folders; still pending checksum "
                    "confirmation for duplicate copies."
                )
                call = {
                    "id": "fin-1",
                    "wire_id": "fin-1",
                    "name": "finalize_response",
                    "ordinal": 0,
                    "raw_arguments": json.dumps({"summary": summary, "completion_bullets": ["Verified dir"]}),
                    "arguments": {"summary": summary, "completion_bullets": ["Verified dir"]},
                    "parse_error": None,
                    "provider_meta": {"provider": "test"},
                }
                return {
                    "content": "",
                    "usage": {"input_tokens": 130, "output_tokens": 30},
                    "tool_calls": [call],
                    "assistant_message": {"role": "assistant", "content": "", "tool_calls": [call]},
                }
            summary = (
                "Round 2 verified all 9 samples and checksums cleanly on the hospital "
                "server with explicit manifest paths and zero duplicate files included."
            )
            call = {
                "id": "fin-2",
                "wire_id": "fin-2",
                "name": "finalize_response",
                "ordinal": 0,
                "raw_arguments": json.dumps({"summary": summary, "completion_bullets": ["Verified all 9 samples"]}),
                "arguments": {"summary": summary, "completion_bullets": ["Verified all 9 samples"]},
                "parse_error": None,
                "provider_meta": {"provider": "test"},
            }
            return {
                "content": "",
                "usage": {"input_tokens": 140, "output_tokens": 30},
                "tool_calls": [call],
                "assistant_message": {"role": "assistant", "content": "", "tool_calls": [call]},
            }

        review_calls: list[dict] = []

        def fake_reviewer(_profile, messages, **_kw):
            review_calls.append(json.loads(messages[-1]["content"]))
            idx = len(review_calls)
            if idx == 1:
                return {
                    "content": json.dumps(
                        {
                            "verdict": "fail",
                            "findings": [
                                _finding("missing_dir_check", "dir_listing"),
                                _finding("missing_checksum", "checksum_check"),
                            ],
                        }
                    ),
                    "usage": {"input_tokens": 200, "output_tokens": 60},
                }
            if idx == 2:
                return {
                    "content": json.dumps(
                        {
                            "verdict": "fail",
                            "findings": [_finding("missing_checksum", "checksum_check")],
                        }
                    ),
                    "usage": {"input_tokens": 200, "output_tokens": 40},
                }
            return {
                "content": json.dumps({"verdict": "pass", "findings": []}),
                "usage": {"input_tokens": 200, "output_tokens": 20},
            }

        runner.converging_reviewer_fn = fake_reviewer
        monkeypatch.setattr(gateway_mod, "chat", fake_chat)

        res = runner.run_message(sid, pid, "请核对南方医科大 BML 单细胞数据样本数与校验和。")
        assert res["status"] == "completed"
        assert len(review_calls) == 3
        # Tool step from repair round 1 was visible in round 2 reviewer's delta evidence!
        assert review_calls[1].get("delta_evidence", {}).get("new_tools")
        assert review_calls[1].get("prior_open_findings")
        assert review_calls[1].get("review_round") == 2
        # Duplicate legacy passive reviewer & background async_review did NOT run!
        assert legacy_calls == []
        assert async_calls == []

        receipt = json.loads(runner.store.get_setting(f"osd.review.latest:{sid}"))
        assert receipt["status"] == "verified"
        assert receipt["revision_round"] == 2
        assert receipt["stop_reason"] == "verified"
        # Final assistant message reflects Round 2 converged output and verified metadata.
        msgs = runner.store.list_messages(sid)
        assistant_msgs = [m for m in msgs if m["role"] == "assistant"]
        assert any("Round 2 verified all 9 samples" in m["content"] for m in assistant_msgs)
        raw_meta = assistant_msgs[-1]["metadata"]
        meta = json.loads(raw_meta) if isinstance(raw_meta, str) else raw_meta
        assert meta["review_status"] == "verified"
        assert meta["revision_round"] == 2
    finally:
        runner.close()


def test_gateway_converging_review_stops_immediately_on_no_convergence_instead_of_5_rounds(
    tmp_path, monkeypatch
):
    events: list[dict] = []
    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="k", model="deepseek-chat"),
        max_turns=4,
    )
    runner = gateway_mod.SessionRunner(
        cfg, SimpleNamespace(emitter=lambda _fid: events.append), start_idle_sweeper=False
    )
    try:
        pid = runner.store.create_project(name="No Spin")["project_id"]
        sid = runner.store.new_frame(kind="turn", name="No Spin Sess", project_id=pid)
        ModelSlotConfig(
            author_profile_id="author",
            reviewer_profile_id="reviewer",
            review_mode="auto_fix",
            max_repair_rounds=5,
        ).save(runner.store)
        monkeypatch.setattr(runner, "_spawn_title_summary", lambda *a, **k: None)

        call_num = {"n": 0}

        def fake_chat(_messages, _llm_cfg, on_delta=None, **_kw):
            call_num["n"] += 1
            summary = (
                f"Attempt {call_num['n']} provides a long scientific narrative claiming "
                "the subchondral bone BML cohort contains 9 verified samples with complete "
                "deduplication and quality metrics, yet still ignores the reviewer's request."
            )
            call = {
                "id": f"fin-{call_num['n']}",
                "wire_id": f"fin-{call_num['n']}",
                "name": "finalize_response",
                "ordinal": 0,
                "raw_arguments": json.dumps(
                    {"summary": summary, "completion_bullets": [f"Checked attempt {call_num['n']}"]}
                ),
                "arguments": {"summary": summary, "completion_bullets": [f"Checked attempt {call_num['n']}"]},
                "parse_error": None,
                "provider_meta": {"provider": "test"},
            }
            return {
                "content": "",
                "usage": {"input_tokens": 100, "output_tokens": 30},
                "tool_calls": [call],
                "assistant_message": {"role": "assistant", "content": "", "tool_calls": [call]},
            }

        review_count = {"n": 0}

        def stuck_reviewer(_profile, _messages, **_kw):
            review_count["n"] += 1
            return {
                "content": json.dumps(
                    {
                        "verdict": "fail",
                        "findings": [_finding("unsupported_claim", "same_stuck_claim")],
                    }
                ),
                "usage": {"input_tokens": 150, "output_tokens": 40},
            }

        runner.converging_reviewer_fn = stuck_reviewer
        monkeypatch.setattr(gateway_mod, "chat", fake_chat)

        res = runner.run_message(sid, pid, "请核对数据并给出详细分析结论与依据。")
        assert res["status"] == "completed"
        # Initial audit (1) + 1 repair round audit (2) -> detects same finding unresolved -> STOPS!
        assert review_count["n"] == 2
        assert call_num["n"] == 2
        receipt = json.loads(runner.store.get_setting(f"osd.review.latest:{sid}"))
        assert receipt["status"] == "completed_with_issues"
        assert receipt["stop_reason"] == "no_convergence"
        assert receipt["revision_round"] == 1
    finally:
        runner.close()


def test_evidence_bundle_includes_code_tool_inputs_secret_redaction_and_conversation(tmp_path):
    from openscidesk.review.turn_loop import build_turn_evidence_bundle

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "metrics.csv").write_text("group,n,mean\nOA,12,2.15\nCTRL,10,1.02\n", encoding="utf-8")

    fake_cells = [
        {
            "cell_index": 0,
            "language": "python",
            "status": "ok",
            "code": "import pandas as pd\ndf = pd.read_csv('metrics.csv')\nprint(df.groupby('group')['mean'].mean())",
            "stdout": "OA 2.15\nCTRL 1.02",
            "stderr": "",
            "error": None,
            "files_written": ["metrics.csv"],
        }
    ]
    fake_steps = [
        {
            "kind": "tool",
            "title": "ssh_run",
            "status": "done",
            "summary": "Listed samples",
            "input": {
                "command": "ls /data/bml | wc -l",
                "alias": "hospital",
                "api_key": "sk-should-never-leak",
            },
            "output": {"exit_code": 0, "content": "9"},
        }
    ]
    fake_messages = [
        {"role": "user", "content": "只用 Ward_label 分组，不要复用旧 NMF 标签。"},
        {"role": "assistant", "content": "好的，后续分析严格按 Ward_label 口径执行。"},
        {
            "role": "user",
            "content": "【内部独立审阅】不应暴露给历史上下文",
            "metadata": json.dumps({"_osd_internal_review": True}),
        },
        {"role": "user", "content": "请总结本次结果"},
    ]

    class _FakeStore:
        def list_cells(self, _fid):
            return list(fake_cells)

        def step_count(self, _fid):
            return len(fake_steps)

        def list_steps(self, _fid, start=0, limit=60):
            return list(fake_steps[start : start + limit])

        def list_messages(self, _fid, branch_id=None, limit=30):
            return list(fake_messages)

        def list_artifacts(self, _query):
            return [{"filename": "metrics.csv"}]

    bundle = build_turn_evidence_bundle(
        store=_FakeStore(),
        root_frame_id="f-1",
        workspace=ws,
        cell_count_before=0,
        step_count_before=0,
        produced_artifacts=[{"filename": "metrics.csv"}],
        delta_only=False,
        user_request="请总结本次结果",
    )

    # Executed code + language are preserved.
    cells = bundle["current_turn_cells"]
    assert len(cells) == 1
    assert cells[0]["language"] == "python"
    assert "pd.read_csv('metrics.csv')" in cells[0]["code"]

    # Tool input is preserved and sensitive keys are redacted.
    tools = bundle["current_turn_tools"]
    assert tools[0]["input"]["command"] == "ls /data/bml | wc -l"
    assert tools[0]["input"]["api_key"] == "[redacted]"

    # Prior conversation context keeps agreed premise, drops internal review & duplicate current prompt.
    conv = bundle["conversation_context"]
    assert len(conv) == 2
    assert "Ward_label" in conv[0]["content"]
    assert all("内部独立审阅" not in m["content"] for m in conv)
    assert all(m["content"] != "请总结本次结果" for m in conv)


def test_followup_diff_review_sends_unified_diff_delta_evidence_and_saves_tokens(tmp_path):
    from openscidesk.review.turn_loop import run_converging_turn_review

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "summary.csv").write_text("cohort,n\nOA,12\n", encoding="utf-8")

    # Build a realistic long (>1800 chars) multi-section draft so Round 2 uses unified_diff mode.
    untouched_sections = "\n".join(
        f"## Section {i}\n"
        f"This verified section {i} summarizes cohort QC metrics, batch alignment, donor-level "
        f"aggregation, and file checksums for sample group {i} without any errors or omissions."
        for i in range(1, 14)
    )
    draft_v1 = (
        untouched_sections
        + "\n\n## Final Table Summary\n"
        + "The reported cohort size is n=99 (needs correction against summary.csv).\n"
    )
    draft_v2 = (
        untouched_sections
        + "\n\n## Final Table Summary\n"
        + "The verified cohort size is n=12 matching summary.csv.\n"
    )

    cells = [
        {
            "cell_index": 0,
            "language": "python",
            "status": "ok",
            "code": "df = pd.read_csv('summary.csv'); print('round1')",
            "stdout": "round1",
            "stderr": "",
            "error": None,
            "files_written": ["summary.csv"],
        }
    ]
    steps = [
        {
            "kind": "tool",
            "title": "round1_check",
            "status": "done",
            "summary": "Round 1 check",
            "input": {"path": "summary.csv"},
            "output": {"content": "cohort,n\nOA,12"},
        }
    ]
    state = {"text": draft_v1, "artifacts": [{"filename": "summary.csv", "version_id": "v1"}]}

    class _FakeStore:
        def __init__(self):
            self._settings: dict[str, str] = {}

        def get_setting(self, k):
            return self._settings.get(k)

        def set_setting(self, k, v):
            self._settings[k] = v

        def list_cells(self, _fid):
            return list(cells)

        def cell_count(self, _fid):
            return len(cells)

        def step_count(self, _fid):
            return len(steps)

        def list_steps(self, _fid, start=0, limit=60):
            return list(steps[start : start + limit])

        def list_messages(self, _fid, branch_id=None, limit=30):
            return [
                {"role": "user", "content": "以 summary.csv 为唯一统计口径。"},
                {"role": "assistant", "content": "确认以 summary.csv 为准。"},
            ]

        def list_artifacts(self, _query):
            return list(state["artifacts"])

        def add_step(self, **kwargs):
            steps.append(dict(kwargs))

        def update_step(self, step_id, **kwargs):
            for s in steps:
                if s.get("step_id") == step_id:
                    s.update(kwargs)

    store = _FakeStore()
    ModelSlotConfig(
        author_profile_id="author",
        reviewer_profile_id="reviewer",
        review_mode="auto_fix",
        max_repair_rounds=5,
    ).save(store)

    seen_calls: list[tuple[str, dict]] = []

    def reviewer_fn(_profile, messages, **_kw):
        sys_prompt = messages[0]["content"]
        payload = json.loads(messages[1]["content"])
        seen_calls.append((sys_prompt, payload))
        if len(seen_calls) == 1:
            return {
                "content": json.dumps(
                    {
                        "verdict": "fail",
                        "findings": [
                            {
                                "severity": "high",
                                "category": "artifact_number_mismatch",
                                "claim_ref": "cohort_n_mismatch",
                                "evidence": "Draft says n=99 while summary.csv says n=12.",
                                "suggested_fix": "Update cohort size to n=12.",
                                "anchor": {"kind": "markdown_line", "target": "candidate", "index": 30},
                            }
                        ],
                    }
                ),
                "usage": {"input_tokens": 500, "output_tokens": 80},
            }
        return {
            "content": json.dumps({"verdict": "pass", "findings": []}),
            "usage": {"input_tokens": 180, "output_tokens": 12},
        }

    def run_repair_round(_round_idx, _max_rounds, repair_prompt, _actionable):
        assert "精准局部修改" in repair_prompt
        assert "有据反驳" in repair_prompt
        # Repair round runs 1 new verification cell and updates only the flagged sentence.
        cells.append(
            {
                "cell_index": 1,
                "language": "python",
                "status": "ok",
                "code": "assert int(open('summary.csv').read().splitlines()[1].split(',')[1]) == 12",
                "stdout": "verified_n_12",
                "stderr": "",
                "error": None,
                "files_written": [],
            }
        )
        state["text"] = draft_v2
        return {"ok": True, "stop_reason": "submitted"}

    emitted: list[dict] = []
    result = run_converging_turn_review(
        cfg=SimpleNamespace(data_dir=None),
        store=store,
        root_frame_id="f-diff",
        turn_id="t-1",
        user_request="请核对 cohort 人数并汇总。",
        language="zh",
        workspace=ws,
        get_candidate=lambda: (state["text"], list(state["artifacts"]), len(cells)),
        run_repair_round=run_repair_round,
        emit=emitted.append,
        cancel_check=lambda: False,
        author_tokens_fn=lambda: 3000,
        cell_count_before=0,
        step_count_before=0,
        reviewer_fn=reviewer_fn,
    )

    assert result["status"] == "verified"
    assert result["revision_round"] == 1
    assert len(seen_calls) == 2

    # Round 1: full baseline with code + conversation_context + calibration rules.
    sys1, p1 = seen_calls[0]
    assert "Pass-when-sound" in sys1
    assert "Incremental Diff Re-Review Mode" not in sys1
    assert "candidate_text" in p1
    assert p1["evidence_bundle"]["current_turn_cells"][0]["code"].startswith("df = pd.read_csv")
    assert p1["evidence_bundle"]["conversation_context"][0]["content"] == "以 summary.csv 为唯一统计口径。"

    # Round 2: diff-scoped follow-up — NO full candidate text, only unified diff + delta cell!
    sys2, p2 = seen_calls[1]
    assert "Incremental Diff Re-Review Mode" in sys2
    assert "candidate_text" not in p2
    assert "revised_candidate_text" not in p2
    assert "-The reported cohort size is n=99" in p2["candidate_diff"]
    assert "+The verified cohort size is n=12" in p2["candidate_diff"]
    assert p2["prior_open_findings"][0]["claim_ref"] == "cohort_n_mismatch"
    assert p2["session_user_constraints"] == ["以 summary.csv 为唯一统计口径。"]
    new_cells = p2["delta_evidence"]["new_cells"]
    assert len(new_cells) == 1 and new_cells[0]["cell_index"] == 1
    assert "verified_n_12" in new_cells[0]["stdout"]

    # Round 2 payload is substantially smaller than Round 1 payload.
    assert len(json.dumps(p2, ensure_ascii=False)) < len(json.dumps(p1, ensure_ascii=False)) * 0.65


def test_calibrated_audit_instructions_and_pushback_repair_prompt():
    from openscidesk.review.fast_auditor import build_audit_instructions
    from openscidesk.review.turn_loop import build_tool_repair_prompt

    baseline = build_audit_instructions(rigor_profile="brutal_peer_review")
    assert "Pass-when-sound" in baseline
    assert "Task-proportional scope" in baseline
    assert "Severity boundary" in baseline
    assert "Causal overclaiming" in baseline
    assert "Statistical & cohort rigor" in baseline
    assert "Example A" in baseline and "Example B" in baseline
    assert "Incremental Diff Re-Review Mode" not in baseline

    followup = build_audit_instructions(
        rigor_profile="brutal_peer_review", is_followup_diff=True
    )
    assert "Incremental Diff Re-Review Mode" in followup

    en_prompt = build_tool_repair_prompt(
        round_index=1,
        max_rounds=5,
        actionable=[_finding("code_bug", "filter_key")],
        language="en",
        enable_pushback_protocol=True,
    )
    assert "targeted, minimal fixes" in en_prompt.lower()
    assert "evidence-backed pushback" in en_prompt.lower()


def test_engine_token_budget_excludes_cached_reads_and_uses_4m_default(monkeypatch):
    from openai4s.agent.engine import AgentEngine, _reply_token_budget
    from openai4s.agent.models import ExecutionOutcome, ModelReply
    from openai4s.llm.usage import RawUsage

    # Cached prompt reads must not prematurely burn the per-turn token ceiling.
    cached_reply_usage = RawUsage(
        {
            "input_tokens": 160_000,
            "output_tokens": 1_500,
            "cache_read": 152_000,
        },
        final=True,
    )
    assert _reply_token_budget(cached_reply_usage) == 9_500

    nested_cached = {
        "input_tokens": 160_000,
        "output_tokens": 1_000,
        "input_tokens_details": {"cached_tokens": 155_000},
    }
    assert _reply_token_budget(nested_cached) == 6_000

    # A 10-step session with 160k cached context survives comfortably under 512k
    # (without discounting cached reads, 4 steps would exceed 512k and stop with token_limit).
    step = {"n": 0}

    def next_reply(_m, _d):
        step["n"] += 1
        return ModelReply(content=f"step {step['n']}", usage=cached_reply_usage)

    model = SimpleNamespace(complete=next_reply)
    executor = SimpleNamespace(execute=lambda *_a: ExecutionOutcome())
    engine = AgentEngine(model, executor, max_turns=10, max_total_tokens=512_000)
    res = engine.run([])
    assert res.stop_reason != "token_limit"
    assert res.turns >= 5

    monkeypatch.delenv("OPENAI4S_MAX_TURN_TOKENS", raising=False)
    assert gateway_mod._default_turn_token_budget() == 4_000_000
    monkeypatch.setenv("OPENAI4S_MAX_TURN_TOKENS", "0")
    assert gateway_mod._default_turn_token_budget() is None
    monkeypatch.setenv("OPENAI4S_MAX_TURN_TOKENS", "2500000")
    assert gateway_mod._default_turn_token_budget() == 2_500_000


def test_gateway_ask_user_never_triggers_legacy_async_review(monkeypatch, tmp_path):
    """A turn paused on ask_user (awaiting_user_choice) must never schedule legacy async_review."""
    events: list[dict] = []
    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="k", model="deepseek-chat"),
        max_turns=3,
    )
    runner = gateway_mod.SessionRunner(
        cfg, SimpleNamespace(emitter=lambda _fid: events.append), start_idle_sweeper=False
    )
    try:
        pid = runner.store.create_project(name="Ask User Guard")["project_id"]
        sid = runner.store.new_frame(kind="turn", name="Ask User Sess", project_id=pid)
        scheduled: list[dict] = []
        monkeypatch.setattr(runner.async_review, "schedule", lambda **kw: scheduled.append(kw))
        monkeypatch.setattr(runner, "_spawn_title_summary", lambda *a, **k: None)

        def fake_chat(messages, llm_cfg, on_delta=None, **_kw):
            call = {
                "id": "ask-1",
                "wire_id": "ask-1",
                "name": "ask_user",
                "ordinal": 0,
                "raw_arguments": '{"question":"Proceed with QC?","options":["Yes","No"]}',
                "arguments": {"question": "Proceed with QC?", "options": ["Yes", "No"]},
                "parse_error": None,
                "provider_meta": {"provider": "test"},
            }
            return {
                "content": "",
                "usage": {"input_tokens": 10, "output_tokens": 5},
                "tool_calls": [call],
                "assistant_message": {"role": "assistant", "content": "", "tool_calls": [call]},
            }

        monkeypatch.setattr(gateway_mod, "chat", fake_chat)
        res = runner.run_message(sid, pid, "Analyze without templates")
        assert res["status"] == "completed"
        assert scheduled == []
    finally:
        runner.close()


def test_stage10_pubmed_paces_and_retries_429_before_succeeding(monkeypatch):
    from openai4s.host import stage10_science as s10
    from openai4s.host.science import ScienceConnectorService

    sleeps: list[float] = []
    calls = {"esummary": 0}
    monkeypatch.setattr(s10, "_NCBI_SLEEP", lambda sec: sleeps.append(float(sec)))
    monkeypatch.setattr(s10, "_NCBI_RETRY_DELAYS", (0.5, 1.0))
    monkeypatch.setattr(s10, "_NCBI_LAST_REQUEST_AT", 0.0)
    with s10._CACHE_LOCK:
        s10._CACHE.clear()

    def fake_live_fetch(url, fmt, timeout, max_chars):
        if "esearch.fcgi" in url:
            return {"content": '{"esearchresult":{"count":"1","idlist":["41684294"]}}'}
        calls["esummary"] += 1
        if calls["esummary"] == 1:
            raise RuntimeError("HTTPError: 429 Client Error: Too Many Requests")
        return {
            "content": (
                '{"result":{"uids":["41684294"],"41684294":{"title":"BML Atlas",'
                '"fulljournalname":"Nat Commun","pubdate":"2026","authors":[],"articleids":[]}}}'
            )
        }

    monkeypatch.setattr(ScienceConnectorService, "_default_fetch", staticmethod(fake_live_fetch))
    svc = ScienceConnectorService(stage10=True)
    out = svc.search("pubmed", "subchondral bone BML retry test", limit=1)
    assert out["count"] == 1
    assert out["results"][0]["id"] == "41684294"
    assert calls["esummary"] == 2
    assert any(s >= 0.5 for s in sleeps)


def test_web_fetch_flags_pmc_bot_interstitial_and_adds_connector_hint():
    from openai4s.tools.web_fetch import WebFetchTool

    tool = WebFetchTool()
    rendered = tool.render_observation(
        {
            "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC13159136/",
            "content_type": "text/html",
            "content": "Checking your browser before accessing pmc.ncbi.nlm.nih.gov ...",
            "truncated": False,
        }
    )
    assert rendered is not None
    assert "Bot-protection interstitial" in rendered
    assert 'science_search(database="pmc"' in rendered

    class _FailRuntime:
        def fetch_web(self, *_a, **_kw):
            raise RuntimeError("403 Client Error: Forbidden for url: https://europepmc.org/articles/PMC13159136")

    err = tool.execute(_FailRuntime(), {"url": "https://europepmc.org/articles/PMC13159136"})
    assert "error" in err
    assert 'science_search(database="pmc"' in err["error"]


def test_skill_retrieval_prompt_honors_user_opt_out():
    from openai4s.prompts import SKILL_RETRIEVAL

    assert "explicitly instructs you not to use skills" in SKILL_RETRIEVAL
    assert "skip `search_skills` and `load_skill`" in SKILL_RETRIEVAL


@pytest.mark.parametrize(
    "name",
    [
        "nested/SCIENCE-europe_pmc-0123ABCD.json",
        "science-pubmed-0123456789abcdef.json",
        "nested/Context-output-0123456789ABCDEF.json",
        "hpc/job-abc/stdout.log",
        r"hpc\job-abc\stderr.log",
        "stderr.log",
    ],
)
def test_internal_artifacts_are_ignored_by_gates_and_completion_footer(tmp_path, name):
    from openai4s.server.completions import _artifact_lines
    from openscidesk.review.deterministic_gates import is_internal_plumbing_artifact

    assert is_internal_plumbing_artifact(name)
    receipt = run_deterministic_gates("Done.", tmp_path, [name])
    assert receipt["passed"]
    assert receipt["artifacts"] == []
    assert receipt["coverage"]["files_checked"] == 0

    normal = ["plot.png", "table.csv", "report.md", "report.docx", "science-summary.json"]
    assert all(not is_internal_plumbing_artifact(path) for path in normal)
    paths = [name, *normal, "private.csv"]
    lines = _artifact_lines(
        [
            {"artifact_id": f"a-{i}", "filename": path, "priority": -1 if path == "private.csv" else 0}
            for i, path in enumerate(paths)
        ]
    )
    assert len(lines) == len(normal)
    assert all(f"[{path}]" in line for path, line in zip(normal, lines))


def test_native_capture_hides_internal_files_and_keeps_version_provenance(tmp_path):
    import hashlib

    from openai4s.config import RoadmapFeatureFlags
    from openai4s.host.stage10_science import write_search_artifact

    cfg = Config(
        data_dir=tmp_path,
        roadmap_features=RoadmapFeatureFlags(
            stage1_trusted_delivery=True, stage10_scientific_connectors=True
        ),
    )
    runner = gateway_mod.SessionRunner(
        cfg, SimpleNamespace(emitter=lambda _fid: lambda _event: None),
        start_idle_sweeper=False,
    )
    try:
        root = runner.store.new_frame(kind="turn", project_id="default")
        state = runner._state(root, "default")
        runner._ensure_runtime(state)
        events = []
        result = {
            "database": "pubmed",
            "query": "review fixture",
            "request_url": "https://eutils.ncbi.nlm.nih.gov/example",
            "provenance": {"retrieved_at": 1, "response_sha256": "ab" * 32},
            "results": [{"id": "123456"}],
        }

        def write_files():
            write_search_artifact(state.workspace, result)
            (state.workspace / "plot.png").write_bytes(b"plot")
            return "done", True

        runner._invoke_control_with_artifacts(
            state, {"id": "search", "name": "science_search", "arguments": {}},
            events.append, write_files,
        )
        files = runner.store.list_artifacts({"root_frame_id": root})
        search = next(row for row in files if row["filename"].startswith("science-"))
        plot = next(row for row in files if row["filename"] == "plot.png")
        assert search["priority"] == -1
        assert plot["priority"] == 0
        assert {e["artifact"]["filename"]: e["artifact"]["priority"]
                for e in events if e["type"] == "artifact_created"} == {
            search["filename"]: -1, "plot.png": 0,
        }
        assert [e["title"] for e in events if e["type"] == "step"] == ["Saving plot.png"]

        path = state.workspace / search["filename"]
        version = runner.store.version_meta(search["latest_version_id"])
        assert version["checksum"] == hashlib.sha256(path.read_bytes()).hexdigest()
        assert json.loads(path.read_text())["result"] == result
        runner.store.set_priority(search["artifact_id"], 0)
        again = runner.artifacts.register_file(state, path, "cell-test", events.append)
        assert again["priority"] == -1
        assert again["version_id"] == search["latest_version_id"]
        assert runner.store.get_artifact(search["artifact_id"])["priority"] == -1
        runner.store.set_priority(plot["artifact_id"], 5)
        assert runner.artifacts.register_file(
            state, state.workspace / "plot.png", None, events.append
        )["priority"] == 5

        events.clear()
        def write_log():
            log = state.workspace / "hpc" / "job-test" / "stdout.log"
            log.parent.mkdir(parents=True)
            log.write_text("scheduler output")
            return "done", True

        runner._invoke_control_with_artifacts(
            state, {"id": "job", "name": "science_search", "arguments": {}},
            events.append, write_log,
        )
        assert any(e["type"] == "artifact_created" for e in events)
        assert not any(e["type"] == "step" for e in events)
    finally:
        runner.close()


def test_text_excerpt_probe_is_bounded_and_confined(tmp_path):
    from openscidesk.review.fast_auditor import _run_probe, build_audit_instructions
    from openscidesk.review.readonly_probes import read_text_excerpt

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "private.txt").write_text("private")
    (workspace / "link.txt").symlink_to(tmp_path / "private.txt")
    (workspace / "notes.md").write_bytes(b"one\nmalformed \xff\n" + b"line\n" * 207)
    args = {"rel_path": "notes.md", "start_line": 2, "end_line": 400}
    excerpt = _run_probe(workspace, {"notes.md"}, {"name": "read_text_excerpt", "arguments": args})
    assert excerpt == {
        "path": "notes.md",
        "total_lines": 209,
        "start_line": 2,
        "end_line": 201,
        "truncated": True,
        "text": "malformed \ufffd\n" + "line\n" * 199,
    }
    (workspace / "long.md").write_text("a" * 10_000)
    long_excerpt = read_text_excerpt(workspace, "long.md")
    assert len(long_excerpt["text"]) == 8000
    assert long_excerpt["truncated"]
    (workspace / "exact.md").write_text("文" * 8000)
    exact = _run_probe(
        workspace, {"exact.md"},
        {"name": "read_text_excerpt", "arguments": {"rel_path": "exact.md"}},
    )
    assert exact["text"] == "文" * 8000
    assert not exact["truncated"]
    for path in ("../private.txt", "link.txt", "missing.md"):
        with pytest.raises(ValueError):
            read_text_excerpt(workspace, path)
    assert "read_text_excerpt" in build_audit_instructions(allow_probes=True)


def _long_review_document():
    body = "# Analysis plan\n\n" + "".join(
        f"Section {i:03d} describes a prespecified donor-level analysis and its quality checks.\n"
        for i in range(102)
    )
    assert 8000 < len(body) < 9000
    return body


def test_document_audit_reads_full_plan_and_reviews_file_only_edits(tmp_path):
    from openai4s.store import Store
    from openscidesk.review.turn_loop import build_turn_evidence_bundle, run_converging_turn_review

    store = Store(tmp_path / "test.db")
    try:
        root = store.new_frame(kind="turn", project_id="default")
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        body = _long_review_document()
        path = workspace / "plan.md"
        path.write_text(body)
        artifacts = [{"filename": f"science-pubmed-{i:08x}.json"} for i in range(10)]
        artifacts.extend([{"filename": "plan.md", "version_id": "same"}, {"filename": "cohorts.csv"}])
        (workspace / "cohorts.csv").write_text("cohort,count\nOA,12\n")
        bundle = build_turn_evidence_bundle(
            store=store, root_frame_id=root, workspace=workspace,
            cell_count_before=0, step_count_before=0, produced_artifacts=artifacts,
        )
        assert bundle["delivered_documents"] == [
            {"path": "plan.md", "total_chars": len(body), "truncated": False, "content": body}
        ]
        assert [row["path"] for row in bundle["workspace_artifact_excerpts"]] == ["cohorts.csv"]
        ModelSlotConfig(review_mode="auto_fix", max_repair_rounds=1).save(store)
        calls = []
        finding = _finding("methodology", "cohort")
        finding["anchor"] = {"kind": "markdown_line", "target": "plan.md", "index": 53}

        def reviewer(_profile, messages, **_kwargs):
            calls.append((messages[0]["content"], json.loads(messages[1]["content"])))
            return {"content": json.dumps(
                {"verdict": "fail", "findings": [finding]} if len(calls) == 1
                else {"verdict": "pass", "findings": []}
            )}

        def repair(*_args):
            path.write_text(body.replace("Section 050 describes", "Section 050 defines"))
            return {"ok": True}

        events = []
        result = run_converging_turn_review(
            cfg=SimpleNamespace(data_dir=None), store=store, root_frame_id=root,
            turn_id="turn", user_request="Review the experimental analysis plan.",
            language="zh", workspace=workspace,
            get_candidate=lambda: ("Analysis plan attached.", artifacts, 0),
            run_repair_round=repair, emit=events.append, cancel_check=lambda: False,
            author_tokens_fn=lambda: 3000, reviewer_fn=reviewer,
        )
        assert result["status"] == "verified"
        assert result["reviewed_artifacts"] == ["plan.md", "cohorts.csv"]
        assert len(calls) == 2
        system_prompt, baseline = calls[0]
        assert "primary deliverables" in system_prompt
        assert baseline["evidence_bundle"]["delivered_documents"][0]["content"] == body
        diff = calls[1][1]["document_diffs"][0]
        assert diff["path"] == "plan.md"
        assert "-Section 050 describes" in diff["diff"]
        assert "+Section 050 defines" in diff["diff"]
        assert diff["stats"]["added_lines"] == diff["stats"]["removed_lines"] == 1
        final_step = [e["output"] for e in events if e["type"] == "step_update"][-1]
        assert final_step["reviewed_artifacts"] == result["reviewed_artifacts"]
        assert "已核查 plan.md 等 2 份成果" in final_step["summary"]
    finally:
        store.close()


@pytest.mark.stubbed_backend
@pytest.mark.parametrize("filename", ["plan.md", "plan.tex"])
def test_manual_review_route_delivers_document_findings_and_receipt(tmp_path, monkeypatch, filename):
    from openscidesk import router
    from openscidesk.review.routes import _resolve_latest_turn_target

    events = []
    cfg = Config(data_dir=tmp_path, llm=LLMConfig(provider="deepseek", api_key="test-key"))
    runner = gateway_mod.SessionRunner(
        cfg, SimpleNamespace(emitter=lambda _fid: events.append), start_idle_sweeper=False
    )
    try:
        store = runner.store
        root = store.new_frame(kind="turn", project_id="default")
        state = runner._state(root, "default")
        store.add_message(
            root_frame_id=root, branch_id=state.branch_id, role="user",
            content="Audit the attached cohort plan", frame_id=root,
        )
        body = _long_review_document()
        for name, content in (
            (filename, body),
            ("context-output-abcdef1234567890.json", "{}"),
            ("science-pubmed-abcdef123456.json", "{}"),
            ("private.csv", "x\n1\n"),
        ):
            file = state.workspace / name
            file.write_text(content)
            store.save_artifact(
                path=str(file), filename=name, content_type="text/plain",
                size_bytes=len(content), checksum=None, frame_id=root, root_frame_id=root,
                priority=-1 if name == "private.csv" else 0,
            )
        store.add_message(
            root_frame_id=root, branch_id=state.branch_id, role="assistant",
            content="Plan attached.", frame_id=root,
        )
        target = _resolve_latest_turn_target(store, root, branch_id=state.branch_id)
        assert [item["filename"] for item in target["artifacts"]] == [filename]

        finding = _finding("methodology", "cohort")
        finding["anchor"] = {"kind": "markdown_line", "target": filename, "index": 60}
        calls = []

        def reviewer(_profile, messages, **_kwargs):
            calls.append(json.loads(messages[1]["content"]))
            return {"content": json.dumps({"verdict": "fail", "findings": [finding]})}

        runner.async_review.reviewer_fn = reviewer
        monkeypatch.setattr(runner, "_run_async_artifact_revision", lambda _ctx: {})

        class Handler:
            def _body(self):
                return {"session_id": root, "force_tier": "T2"}

            def _json(self, payload, status):
                self.payload, self.status = payload, status

        request = Handler()
        assert router.handle(request, "POST", "/osd/review/run", {}, cfg, store, runner)
        assert request.status == 200
        payload = request.payload
        assert payload["status"] == "completed_with_issues"
        assert payload["stop_reason"] == "revision_failed"
        assert payload["audit_verdict"] == "fail"
        assert payload["findings"][0]["anchor"] == finding["anchor"]
        assert payload["reviewed_artifacts"] == [filename]
        assert [a["path"] for a in payload["gate_receipt"]["artifacts"]] == [filename]
        assert calls[0]["evidence_bundle"]["delivered_documents"][0]["content"] == body
        stored = json.loads(store.get_setting(f"osd.review.latest:{root}"))
        event = [e for e in events if e["type"] == "review_status"][-1]
        for key in ("findings", "gate_receipt", "reviewed_artifacts", "audit_verdict"):
            assert payload[key] == stored[key] == event[key]
    finally:
        runner.close()


def test_web_event_sink_persists_cell_narration_and_omits_native_placeholder():
    from openai4s.agent.actions import CodeCell, NativeToolBatch, NativeToolCall
    from openai4s.agent.events import ActionRouted
    from openai4s.server.agent_run import WebEventSink

    visible = []
    events = []
    sink = WebEventSink(events.append, "root", visible, lambda _usage: None, language="zh")
    call = NativeToolCall("call", None, "science_search", 0, "{}")
    sink.emit(ActionRouted(NativeToolBatch((call,)), 1))
    assert visible == events == []
    sink.emit(ActionRouted(CodeCell("python", "print(1)"), 2))
    assert len(visible) == len(events) == 1
    assert "正在执行" in visible[0]["text"]


def test_literature_skill_admits_pubmed_and_europe_pmc_egress(tmp_path):
    from pathlib import Path

    reset_bindings()
    skills_dir = Path(__file__).resolve().parents[1] / "skills"
    cfg = Config(data_dir=tmp_path / "data", skills_dir=skills_dir)
    disp = build_dispatcher(cfg, frame_id="literature-egress", workspace=tmp_path)
    try:
        disp.sandbox_status_provider = lambda: {
            "enforced": True, "self_test_passed": True,
            "network_policy": "blocked", "backend": "bwrap",
        }
        assert disp._m_load_skill("literature-review")["name"] == "literature-review"
        with frame_scope("literature-egress"):
            for domain in ("eutils.ncbi.nlm.nih.gov", "www.ebi.ac.uk", "www.ncbi.nlm.nih.gov"):
                assert constrain_check_url(f"https://{domain}/test") is None
    finally:
        disp.store.close()
        reset_bindings()


def test_document_evidence_budget_and_latest_authored_fallback(tmp_path):
    from openscidesk.review.turn_loop import build_turn_evidence_bundle

    first = "OPEN\n" + "method\n" * 3000 + "END\n"
    second = "Analysis notes.\n" * 500
    (tmp_path / "large.md").write_text(first)
    (tmp_path / "notes.rst").write_text(second)
    (tmp_path / "prior.md").write_text("Older document")
    (tmp_path / "upload.md").write_text("User-supplied source")
    (tmp_path / "analysis.py").write_text("print('analysis')")
    store = SimpleNamespace(
        list_artifacts=lambda _query: [
            {"filename": "upload.md", "created_at": 40, "is_user_upload": 1},
            {"filename": "prior.md", "created_at": 30},
            {"filename": "large.md", "created_at": 20, "version_created_at": 35},
        ]
    )
    evidence_args = dict(
        store=store, root_frame_id="frame", workspace=tmp_path,
        cell_count_before=0, step_count_before=0,
    )
    bundle = build_turn_evidence_bundle(
        **evidence_args, produced_artifacts=["large.md", "notes.rst", "analysis.py"],
    )
    large, notes = bundle["delivered_documents"]
    assert large["path"] == "large.md"
    assert large["total_chars"] == len(first)
    assert large["truncated"]
    assert large["content"].startswith("OPEN\n") and large["content"].endswith("END")
    assert len(large["content"]) <= 16000
    assert notes["content"] == second and not notes["truncated"]
    assert len(large["content"]) + len(notes["content"]) <= 24000
    assert bundle["workspace_artifact_excerpts"] == [
        {"path": "analysis.py", "excerpt": "print('analysis')"}
    ]
    fallback = build_turn_evidence_bundle(**evidence_args)
    assert fallback["delivered_documents"] == [large]


def test_manual_review_prefers_artifacts_from_target_turn_and_honors_explicit_id():
    from openscidesk.review.routes import _resolve_latest_turn_target

    messages = [
        {"role": "user", "content": "Previous task", "created_at": 10},
        {"role": "assistant", "content": "Previous answer", "created_at": 20},
        {"role": "user", "content": "Update the plan", "created_at": 30},
        {"role": "assistant", "content": "Updated it", "created_at": 50},
    ]
    artifacts = [
        {"artifact_id": "context", "filename": "context-output-0123abcd.json", "created_at": 45},
        {"artifact_id": "old", "filename": "prior.md", "created_at": 18},
        {
            "artifact_id": "plan", "filename": "plan.md",
            "created_at": 16, "version_created_at": 43,
        },
    ]
    store = SimpleNamespace(
        list_branch_message_boundaries=lambda *_args, **_kwargs: messages,
        list_artifacts=lambda _query: artifacts,
    )
    latest = _resolve_latest_turn_target(store, "frame")
    assert [item["artifact_id"] for item in latest["artifacts"]] == ["plan"]

    explicit = _resolve_latest_turn_target(store, "frame", artifact_id="old", version_id="v-old")
    assert explicit["artifacts"] == [{**artifacts[1], "version_id": "v-old"}]


def test_native_tool_steps_do_not_add_placeholder_messages_to_session(tmp_path, monkeypatch):
    events = []
    cfg = Config(data_dir=tmp_path, llm=LLMConfig(provider="deepseek", api_key="test-key"))
    runner = gateway_mod.SessionRunner(
        cfg, SimpleNamespace(emitter=lambda _fid: events.append), start_idle_sweeper=False,
    )

    def tool_reply(call_id, name, arguments):
        call = {
            "id": call_id, "wire_id": call_id, "name": name, "ordinal": 0,
            "raw_arguments": json.dumps(arguments), "arguments": arguments,
            "parse_error": None, "provider_meta": {"provider": "test"},
        }
        assistant = {"role": "assistant", "content": "", "tool_calls": [call]}
        return {"content": "", "usage": {}, "tool_calls": [call], "assistant_message": assistant}

    replies = iter((
        tool_reply("list", "list_dir", {"path": "."}),
        tool_reply(
            "finish", "finalize_response",
            {"summary": "检查完成。", "completion_bullets": ["已列出目录内容"]},
        ),
    ))
    monkeypatch.setattr(gateway_mod, "chat", lambda *_args, **_kwargs: next(replies))
    monkeypatch.setattr(runner, "_spawn_title_summary", lambda *_args, **_kwargs: None)
    try:
        root = runner.store.new_frame(kind="turn", project_id="default")
        result = runner.run_message(root, "default", "请检查目录。")
        assert result["status"] == "completed"
        assert any(step["kind"] == "files" for step in runner.store.list_steps(root))
        assistant_rows = [
            row["content"] for row in runner.store.list_messages(root)
            if row["role"] == "assistant"
        ]
        assert len(assistant_rows) == 1
        assert assistant_rows[0].startswith("检查完成。")
        assert "我先检查相关文件" not in assistant_rows[0]
        assert all(
            "我先检查相关文件" not in event.get("chunk", "")
            for event in events if event["type"] == "text_chunk"
        )
    finally:
        runner.close()


def test_message_review_gate_projects_sanitized_findings_and_clears_stale_on_re_review(tmp_path):
    from openai4s.store import Store
    from openscidesk.review.async_review import AsyncReviewCoordinator
    from openscidesk.review.tier_policy import ReviewTierDecision

    raw_msg = {
        "metadata": json.dumps(
            {
                "review_status": "completed_with_issues",
                "review_tier": "T2",
                "reviewed_artifacts": ["  plan.md  ", "", "report.docx"],
                "review_findings": [
                    {
                        "severity": "high",
                        "category": "missing_control",
                        "title": "No vehicle control",
                        "evidence": "Only agonist group listed.",
                        "suggested_fix": "Add DMSO vehicle arm.",
                        "needs_user_input": False,
                        "anchor": {"kind": "markdown_line", "target": "plan.md", "index": 18, "secret": "drop"},
                        "internal_debug": "must_be_stripped",
                    }
                ],
            }
        )
    }
    projected = gateway_mod._message_review_gate(raw_msg)
    assert projected is not None
    assert projected["status"] == "completed_with_issues"
    assert projected["reviewed_artifacts"] == ["plan.md", "report.docx"]
    assert len(projected["findings"]) == 1
    finding = projected["findings"][0]
    assert finding["category"] == "missing_control"
    assert finding["anchor"] == {"kind": "markdown_line", "target": "plan.md", "index": 18}
    assert "internal_debug" not in finding

    store = Store(tmp_path / "review.db")
    try:
        frame_id = store.new_frame(kind="turn", project_id="default")
        msg = store.add_message(
            root_frame_id=frame_id,
            branch_id="b-main",
            role="assistant",
            content="Candidate plan",
            frame_id=frame_id,
        )
        coord = AsyncReviewCoordinator(
            cfg=Config(data_dir=tmp_path),
            store=store,
            emit_for=lambda _fid: (lambda _evt: None),
            workspace_for=lambda _fid: None,
        )
        tier = ReviewTierDecision(tier="T2", reason="test", check_scope=("deliverable",), should_run_l2=True)
        coord._emit_and_record(
            root_frame_id=frame_id,
            turn_id="t-1",
            message_id=msg["message_id"],
            version="v1",
            tier=tier,
            status="completed_with_issues",
            findings=[{"severity": "high", "category": "gap", "evidence": "bad", "suggested_fix": "fix"}],
            actionable=[{"severity": "high", "category": "gap"}],
            needs_user_input=[],
            reviewed_artifacts=["plan.md"],
            audit_verdict="fail",
        )
        reloaded = gateway_mod._message_review_gate(store.list_messages(frame_id)[-1])
        assert reloaded is not None and len(reloaded["findings"]) == 1
        assert reloaded["reviewed_artifacts"] == ["plan.md"]

        coord._emit_and_record(
            root_frame_id=frame_id,
            turn_id="t-1",
            message_id=msg["message_id"],
            version="v1",
            tier=tier,
            status="verified",
            findings=[],
            actionable=[],
            needs_user_input=[],
            reviewed_artifacts=["plan.md"],
            audit_verdict="pass",
            reviewed_text="Candidate plan",
        )
        cleared = gateway_mod._message_review_gate(store.list_messages(frame_id)[-1])
        assert cleared is not None
        assert cleared["status"] == "verified"
        assert "findings" not in cleared
        assert cleared["reviewed_artifacts"] == ["plan.md"]
        coord.close(wait=False)
    finally:
        store.close()


def test_fast_audit_allows_final_verdict_within_total_budget_even_with_probe_reserve(tmp_path):
    from openscidesk.dual_slot.profiles import ModelProfile
    from openscidesk.review.deterministic_gates import run_deterministic_gates
    from openscidesk.review.fast_auditor import run_fast_audit

    doc = tmp_path / "plan.md"
    doc.write_text("# Plan\nVehicle control and randomization are specified.\n", encoding="utf-8")
    gate = run_deterministic_gates("See plan.md", tmp_path, ["plan.md"], domain_pack="general_science")
    author = ModelProfile(id="a", provider="openai", base_url="http://127.0.0.1:0", model="author", api_key="k")
    reviewer = ModelProfile(id="r", provider="openai", base_url="http://127.0.0.1:0", model="reviewer", is_fast_tier=True, api_key="k")

    seen_limits = []

    def verdict_within_budget(_profile, _messages, *, max_tokens):
        seen_limits.append(max_tokens)
        return {
            "content": json.dumps({"verdict": "pass", "findings": []}),
            "usage": {"output_tokens": 231},
        }

    # author_tokens=2048 * 0.15 => budget=307; with probe_limit=3, request_limit=163.
    # Final verdict using 231 <= 307 must pass instead of failing reviewer_budget_overrun.
    ok_audit = run_fast_audit(
        "Audit plan.md",
        "See plan.md",
        author_profile=author,
        reviewer_profile=reviewer,
        author_tokens=2048,
        gate_receipt=gate,
        reviewer_fn=verdict_within_budget,
        workspace_dir=tmp_path,
        artifacts=["plan.md"],
        evidence_bundle={"delivered_documents": [{"path": "plan.md", "content": doc.read_text(), "total_chars": 60}]},
    )
    assert seen_limits == [163]
    assert ok_audit["verdict"] == "pass"
    assert ok_audit["reviewer_tokens_reserved"] == 231

    def overrun_probe(_profile, _messages, *, max_tokens):
        return {
            "content": json.dumps({"probe": {"name": "read_text_excerpt", "arguments": {"rel_path": "plan.md", "start_line": 1, "end_line": 5}}}),
            "usage": {"output_tokens": 231},
        }

    # Asking for another probe when spend exceeded per-call request_limit still stops cleanly.
    probe_overrun = run_fast_audit(
        "Audit plan.md",
        "See plan.md",
        author_profile=author,
        reviewer_profile=reviewer,
        author_tokens=2048,
        gate_receipt=gate,
        reviewer_fn=overrun_probe,
        workspace_dir=tmp_path,
        artifacts=["plan.md"],
    )
    assert probe_overrun["verdict"] == "unavailable"
    assert probe_overrun["stop_reason"] == "reviewer_budget_overrun"


def test_run_on_demand_measures_action_groups_and_passes_short_turn_min_tokens(tmp_path):
    from openai4s.store import Store
    from openscidesk.dual_slot.profiles import ModelSlotConfig
    from openscidesk.review.async_review import AsyncReviewCoordinator

    (tmp_path / "plan.md").write_text("# Detailed Protocol\n" + ("x" * 8000), encoding="utf-8")
    store = Store(tmp_path / "db.sqlite")
    try:
        frame_id = store.new_frame(kind="turn", project_id="default")
        store.add_message(root_frame_id=frame_id, branch_id="b-main", role="user", content="Write a detailed plan", frame_id=frame_id)
        store.add_message(root_frame_id=frame_id, branch_id="b-main", role="assistant", content="Done, see plan.md.", frame_id=frame_id)
        store.set_setting(
            "osd.model_slots",
            json.dumps({
                "author_profile_id": "",
                "reviewer_profile_id": "",
                "review_mode": "auto_fix",
                "reviewer_token_ratio_cap": 0.15,
                "max_repair_rounds": 5,
                "short_turn_min_tokens": 512,
            }),
        )
        store.append_action_group(
            root_frame_id=frame_id,
            branch_id="b-main",
            turn_id="turn-real-1",
            ordinal=0,
            kind="native_tools",
            provider="openai",
            model="author",
            usage={"output_tokens": 14000},
        )
        seen_limits = []

        def fake_reviewer(_profile, _messages, *, max_tokens):
            seen_limits.append(max_tokens)
            return {"content": json.dumps({"verdict": "pass", "findings": []}), "usage": {"output_tokens": 220}}

        coord = AsyncReviewCoordinator(
            cfg=Config(data_dir=tmp_path),
            store=store,
            emit_for=lambda _fid: (lambda _evt: None),
            workspace_for=lambda _fid: tmp_path,
        )
        res = coord.run_on_demand(
            root_frame_id=frame_id,
            project_id="default",
            branch_id="b-main",
            turn_id="",
            message_id=None,
            user_request="Write a detailed plan",
            candidate_answer="Done, see plan.md.",
            artifacts=[{"filename": "plan.md"}],
            reviewer_fn=fake_reviewer,
        )
        assert res["status"] == "verified"
        assert res["audit_verdict"] == "pass"
        # Measured 14000 * 0.15 = 2048 cap -> first call request_limit = 2048 - 48*3 = 1904.
        assert seen_limits and seen_limits[0] >= 1904
        coord.close(wait=False)
    finally:
        store.close()
