"""Cross-component regressions for interactive turn streaming, limits and completion."""

from types import SimpleNamespace

import pytest

from openai4s.agent.engine import AgentEngine
from openai4s.agent.events import ReplyReceived, TextDelta, TurnStarted
from openai4s.agent.models import ExecutionOutcome, ModelReply
from openai4s.config import Config
from openai4s.host_dispatch import _step_begin, _step_end
from openai4s.llm.usage import RawUsage
from openai4s.server.agent_run import WebEventSink
from openai4s.server.gateway import SessionRunner
from openai4s.server.scientific_review import ScientificReviewService


@pytest.mark.parametrize("interrupted", [False, True])
def test_split_fence_and_incremental_tail_match_reopened_prose(interrupted):
    events, visible = [], []
    sink = WebEventSink(events.append, "session", visible, lambda _: None)
    sink.emit(TurnStarted(0))
    parts = ["Before\n``", "`python\nprint(1)\n``", "`\nAf", "ter"]
    for part in parts:
        sink.emit(TextDelta(part, 0))
    chunks = [e["chunk"] for e in events if e["type"] == "text_chunk"]
    assert chunks[-2:] == ["Af", "ter"]
    assert "".join(chunks) == "Before\nAfter"
    if interrupted:
        sink.finish_interrupted()
        sink.finish_interrupted()
    else:
        sink.emit(ReplyReceived(ModelReply(content="".join(parts)), 0))
    assert [block["text"] for block in visible] == ["Before\nAfter"]


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("osd_archive_search", "search"),
        ("osd_archive_read", "tool"),
        ("osd_memory_search", "search"),
        ("osd_memory_write", "tool"),
        ("osd_memory_supersede", "tool"),
    ],
)
def test_osd_step_previews_bound_private_input_and_output(name, kind):
    private = "private body" * 100
    begin = _step_begin(name, [{"body": private, "query": private, "ref_id": private}])
    assert begin[0] == kind and begin[1]
    assert private not in str(begin)
    assert private not in str(_step_end(name, kind, {"error": private}, False))


@pytest.mark.parametrize(
    "usage",
    [
        RawUsage({"input_tokens": 10, "output_tokens": 5}, final=True),
        {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    ],
)
def test_engine_accumulates_provider_usage_and_resets_between_runs(usage):
    model = SimpleNamespace(complete=lambda messages, on_delta: ModelReply(usage=usage))
    executor = SimpleNamespace(execute=lambda *args: ExecutionOutcome())
    engine = AgentEngine(model, executor, max_turns=5, max_total_tokens=30)
    for _ in range(2):
        result = engine.run([])
        assert (result.stop_reason, result.turns) == ("token_limit", 2)


def test_wall_time_limit_ends_turn_before_another_call(monkeypatch):
    import openai4s.agent.engine as engine_module

    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(
        engine_module, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )

    def complete(messages, on_delta):
        clock.now += 3
        return ModelReply()

    engine = AgentEngine(
        SimpleNamespace(complete=complete),
        SimpleNamespace(
            execute=lambda *args: pytest.fail("deadline expired before dispatch")
        ),
        max_wall_time_s=2,
    )
    assert engine.run([]).stop_reason == "wall_time_limit"


@pytest.mark.parametrize(
    ("stage4", "selection", "override", "started"),
    [
        (False, {"preset": None}, None, False),
        (False, {"preset": "off", "result_review_mode": "review_only"}, None, True),
        (False, {"preset": "off", "result_review_mode": "auto_fix"}, None, True),
        (False, {"preset": "off", "result_review_mode": "off"}, None, False),
        (True, {"preset": "off", "result_review_mode": "off", "approvals_reviewer": "user"}, None, False),
        (False, {"approvals_reviewer": "auto_review"}, None, True),
        (False, {"preset": "autonomous"}, None, True),
        (True, {}, "review_only", True),
    ],
)
def test_auto_run_admission(stage4, selection, override, started):
    service = ScientificReviewService(
        store=SimpleNamespace(start_auto_mode_run=lambda **kw: kw),
        config=SimpleNamespace(
            roadmap_features=SimpleNamespace(
                stage2_auto_run_storage=True, stage4_review_completion_gate=stage4
            )
        ),
        auto_mode=SimpleNamespace(get=lambda _: {"selection": selection}),
    )
    run = service.begin_turn_run(
        root_frame_id="r",
        branch_id="b",
        turn_id="t",
        execution_id="e",
        mode_override=override,
    )
    assert (run is not None) == started


@pytest.mark.parametrize("reason", ["token_limit", "wall_time_limit", "cancelled"])
def test_empty_turn_stop_persists_and_streams_one_localized_marker(
    tmp_path, monkeypatch, reason
):
    events = []
    runner = SessionRunner(
        Config(data_dir=tmp_path), SimpleNamespace(emitter=lambda _: events.append)
    )
    try:
        pid = runner.store.create_project(name="Stop")["project_id"]
        sid = runner.store.new_frame(kind="turn", name="Stop", project_id=pid)

        def stopped(st, emit, visible):
            if reason == "cancelled":
                st.cancel.set()
            return reason

        monkeypatch.setattr(runner, "_loop", stopped)
        monkeypatch.setattr(runner, "_spawn_title_summary", lambda *a, **kw: None)
        assert runner.run_message(sid, pid, "请分析结果")["status"] == "cancelled"
        rows = [
            row for row in runner.store.list_messages(sid) if row["role"] == "assistant"
        ]
        chunks = [e for e in events if e.get("cancelled") and e["type"] == "text_chunk"]
        assert len(rows) == len(chunks) == 1
        assert rows[0]["content"] == chunks[0]["chunk"].strip()
        assert "停止" in rows[0]["content"]
        assert chunks[0]["cancelled"].get("terminal_reason", "cancelled") == reason
    finally:
        runner.close()


def test_submit_and_finalize_share_one_closing_message(tmp_path, monkeypatch):
    events = []
    runner = SessionRunner(
        Config(data_dir=tmp_path), SimpleNamespace(emitter=lambda _: events.append)
    )
    try:
        pid = runner.store.create_project(name="Completion")["project_id"]
        sid = runner.store.new_frame(kind="turn", name="Completion", project_id=pid)
        prose = "Measurement completed."

        def completed(st, emit, visible):
            st.last_model_prose = prose
            visible.append({"text": prose})
            emit({"type": "text_chunk", "block_type": "text", "chunk": prose})
            st.dispatcher.last_output = {
                "output": prose,
                "completion_bullets": ["Checked inputs"],
            }
            st.last_engine_completion = dict(st.dispatcher.last_output)
            return "submitted"

        monkeypatch.setattr(runner, "_loop", completed)
        monkeypatch.setattr(runner, "_spawn_title_summary", lambda *a, **kw: None)
        monkeypatch.setattr(runner.async_review, "schedule", lambda **kw: None)
        assert runner.run_message(sid, pid, "Measure")["status"] == "completed"
        rows = [
            row for row in runner.store.list_messages(sid) if row["role"] == "assistant"
        ]
        assert len(rows) == 1
        streamed = "".join(
            e["chunk"] for e in events if e["type"] == "text_chunk"
        ).strip()
        assert rows[0]["content"] == streamed
        assert streamed.count(prose) == streamed.count("Checked inputs") == 1
    finally:
        runner.close()


def test_completion_replays_the_frozen_record_only_for_its_turn():
    submitted = {"output": {"metrics": {"n": 2}}, "completion_bullets": ["Checked"]}
    st = SimpleNamespace(
        dispatcher=SimpleNamespace(last_output=submitted),
        last_engine_completion={
            "output": {"summary": "Done"},
            "completion_bullets": ["Checked"],
        },
        resolved_completion=None,
    )
    resolve = SessionRunner._resolve_turn_completion
    first = resolve(st, "t1")
    assert first == {
        "output": {"metrics": {"n": 2}, "summary": "Done"},
        "completion_bullets": ["Checked"],
    }
    st.last_engine_completion = None
    st.dispatcher.last_output = None
    assert resolve(st, "t1") == first
    assert resolve(st, "t2") is None


def test_turn_cache_settings_preserve_keyless_resolution(monkeypatch):
    from openai4s.config import LLMConfig
    from openai4s.server.gateway import _replace_turn_llm

    cfg = LLMConfig(
        provider="openai", base_url="http://localhost:8000/v1", model="local"
    )
    cfg.api_key = ""
    monkeypatch.setenv("OPENAI4S_LLM_API_KEY", "test-value-for-other-endpoint")
    scoped = _replace_turn_llm(cfg, prompt_cache_key="osd-test")
    assert scoped.api_key == "" and scoped.prompt_cache_key == "osd-test"
    assert cfg.prompt_cache_key is None


def test_final_reply_flushes_unstreamed_tail_once():
    events, visible = [], []
    sink = WebEventSink(events.append, "s", visible, lambda _: None)
    sink.emit(TextDelta("Before\n", 0))
    sink.emit(
        ReplyReceived(ModelReply(content="Before\n```python\npass\n```\nAfter"), 0)
    )
    assert [e["chunk"] for e in events if e["type"] == "text_chunk"] == [
        "Before\n",
        "After",
    ]
    assert [row["text"] for row in visible] == ["Before\nAfter"]


@pytest.mark.parametrize(
    "parts",
    [
        ["Before\r\n``", "`python\r", "\nx = 1\r", "\n```\r\nAfter"],
        ["Before\r``", "`python\rx = 1\r``", "`\rAfter"],
        ["Before\u2028``", "`python\u2028x = 1\u2028``", "`\u2029After"],
    ],
)
def test_split_crlf_and_bare_cr_fences_match_strip_fenced_blocks(parts):
    from openai4s.tools import strip_fenced_blocks

    full = "".join(parts)
    expected = strip_fenced_blocks(full)
    events, visible = [], []
    sink = WebEventSink(events.append, "session", visible, lambda _: None)
    sink.emit(TurnStarted(0))
    for part in parts:
        sink.emit(TextDelta(part, 0))
    sink.emit(ReplyReceived(ModelReply(content=full), 0))
    streamed = "".join(e["chunk"] for e in events if e["type"] == "text_chunk")
    assert streamed == expected
    assert [row["text"] for row in visible] == [expected.strip()]


def test_engine_prep_wall_time_cutoff_ledger_and_cancelled_turn_reasons(
    monkeypatch, tmp_path
):
    import json
    import openai4s.agent.engine as engine_module
    from openai4s.agent.ledger import RuntimeActionLedger
    from openai4s.store import Store

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(
        engine_module, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )

    class _PrepBudgetSink:
        def emit(self, _event):
            pass

        def propose(self, _turn, _prepared):
            clock.now += 3.0

    engine = AgentEngine(
        SimpleNamespace(
            complete=lambda *a, **kw: pytest.fail("model called after prep deadline")
        ),
        SimpleNamespace(execute=lambda *a: ExecutionOutcome()),
        event_sink=_PrepBudgetSink(),
        max_wall_time_s=2,
    )
    assert engine.run([]).stop_reason == "wall_time_limit"

    store = Store(tmp_path / "ledger.db")
    try:
        pid = store.create_project(name="LedgerLimits")["project_id"]
        sid = store.new_frame(kind="turn", name="LedgerSess", project_id=pid)
        for reason in ("wall_time_limit", "token_limit"):
            ledger = RuntimeActionLedger(
                store=store, root_frame_id=sid, branch_id=sid, turn_id=f"turn-{reason}"
            )
            group = ledger.append_terminal(reason)
            assert group is not None
            ev = store._conn.execute(
                "SELECT type, result FROM action_events WHERE group_id=?",
                (group["group_id"],),
            ).fetchone()
            assert ev["type"] == "cancelled"
            assert json.loads(ev["result"])["reason"] == reason
    finally:
        store.close()

    events = []
    runner = SessionRunner(
        Config(data_dir=tmp_path),
        SimpleNamespace(emitter=lambda _: events.append),
        start_idle_sweeper=False,
    )
    try:
        pid = runner.store.create_project(name="CancelClose")["project_id"]
        sid = runner.store.new_frame(kind="turn", name="CancelClose", project_id=pid)
        st = runner._state(sid, pid)
        events.clear()
        wall_id = runner._close_cancelled_turn(
            st, events.append, {"request_id": "req-w"}, "请分析", {}, engine_limit="wall_time_limit"
        )
        tok_id = runner._close_cancelled_turn(
            st, events.append, {"request_id": "req-t"}, "Analyze", {}, engine_limit="token_limit"
        )
        assert wall_id["reason"] == "wall_time_s"
        assert wall_id["terminal_reason"] == "wall_time_limit"
        assert tok_id["reason"] == "token_limit"
        assert tok_id["terminal_reason"] == "token_limit"
        rows = runner.store.list_messages(sid)
        reasons = [
            (json.loads(r["metadata"]) if isinstance(r["metadata"], str) else r["metadata"])[
                "cancelled"
            ]["reason"]
            for r in rows
        ]
        assert reasons == ["wall_time_s", "token_limit"]
        assert "时间上限" in rows[0]["content"]
        assert "token limit" in rows[1]["content"]
    finally:
        runner.close()


def test_summary_refused_reasoning_and_strict_official_openai_host():
    import json
    from openai4s.llm.models import TransportError
    from openai4s.llm.providers.openai import _official_openai_host
    from openai4s.llm.providers.responses import _summary_refused

    assert _summary_refused(
        TransportError(
            "bad request",
            status=400,
            body=json.dumps(
                {
                    "error": {
                        "param": "reasoning",
                        "message": "Unsupported parameter: 'reasoning.summary' is not supported for this model.",
                    }
                }
            ),
        )
    )
    assert not _summary_refused(
        TransportError(
            "bad request",
            status=400,
            body=json.dumps(
                {
                    "error": {
                        "param": "reasoning",
                        "message": "Unsupported parameter: 'reasoning.effort'.",
                    }
                }
            ),
        )
    )
    assert not _summary_refused(
        TransportError(
            "bad request",
            status=400,
            output_committed=True,
            body=json.dumps({"error": {"param": "reasoning.summary", "message": "unsupported"}}),
        )
    )

    assert _official_openai_host("https://api.openai.com/v1")
    assert _official_openai_host("https://api.openai.com:443/v1")
    assert _official_openai_host("https://chatgpt.com/v1", allow_chatgpt=True)
    assert not _official_openai_host("https://chatgpt.com/v1")
    assert not _official_openai_host("https://openai.com/v1")
    assert not _official_openai_host("https://sub.openai.com/v1")
    assert not _official_openai_host("https://sub.chatgpt.com/v1", allow_chatgpt=True)
    assert not _official_openai_host("https://api.chatgpt.com/v1", allow_chatgpt=True)
    assert not _official_openai_host("http://api.openai.com/v1")
    assert not _official_openai_host("https://api.openai.com:8443/v1")
    assert not _official_openai_host("https://evil-openai.com/v1")


def test_migration_memories_profile_authorization_and_scope_isolation(tmp_path):
    from contextlib import closing
    from openai4s import execution_principal
    from openai4s.store import Store
    from openai4s.tools.osd_memory import MemorySearchTool, execute_memory_host
    from openscidesk import router as osd_router
    from openscidesk.migration.evidence_memory import (
        EvidenceMemory,
        connect_knowledge_db,
    )

    class _Handler:
        def __init__(self, body=None, *, is_admin=True):
            self._raw = body or {}
            self.status = None
            self.payload = None
            if not is_admin:
                self._team_identity = SimpleNamespace(
                    user_id="member-1", is_admin=False, role="member"
                )

        def _body(self):
            return dict(self._raw)

        def _json(self, payload, status=200):
            self.status = status
            self.payload = payload

    cfg = Config(data_dir=tmp_path)
    store = Store(tmp_path / "openai4s.db")
    try:
        p1 = store.create_project(name="Proj1")["project_id"]
        store.governance.set_member(p1, "member-1", "member")
        mem = EvidenceMemory(tmp_path, store=store)
        mem.add_memory("Profile pref", "stated", scope="profile")
        mem.add_memory("Project protocol", "observed", scope="project", project_id=p1)

        # Simulate a legacy/poisoned profile row carrying project_id=p1.
        with closing(connect_knowledge_db(tmp_path)) as conn, conn:
            conn.execute(
                "INSERT INTO osd_memories(source_origin, source_id, project_id, scope, evidence_tier, body, created_at, updated_at)"
                " VALUES ('legacy', 'bad-profile', ?, 'profile', 'stated', 'SECRET_PROFILE', 1, 1)",
                (p1,),
            )

        h_denied = _Handler(is_admin=False)
        assert osd_router.handle(
            h_denied, "GET", "/osd/migration/memories", {"scope": [" Profile "]}, cfg, store, None
        )
        assert h_denied.status == 403

        h_proj = _Handler(is_admin=False)
        assert osd_router.handle(
            h_proj, "GET", "/osd/migration/memories", {"project_id": [p1]}, cfg, store, None
        )
        assert h_proj.status == 200
        assert [m["body"] for m in h_proj.payload["memories"]] == ["Project protocol"]

        h_unscoped = _Handler(is_admin=False)
        assert osd_router.handle(
            h_unscoped, "GET", "/osd/migration/memories", {}, cfg, store, None
        )
        assert h_unscoped.status == 200
        assert all(m["scope"] != "profile" for m in h_unscoped.payload["memories"])

        h_recall_member = _Handler(
            body={"project_id": p1, "query": "Profile SECRET_PROFILE Project"},
            is_admin=False,
        )
        assert osd_router.handle(
            h_recall_member, "POST", "/osd/migration/memories/recall", {}, cfg, store, None
        )
        assert h_recall_member.status == 200
        assert "Profile pref" not in h_recall_member.payload["recall"]
        assert "SECRET_PROFILE" not in h_recall_member.payload["recall"]
        assert "Project protocol" in h_recall_member.payload["recall"]

        member_principal = execution_principal.Principal(
            user_id="member-1", username="member1", role="member", kind="user"
        )
        with execution_principal.scope(member_principal):
            tool_res = execute_memory_host(
                MemorySearchTool.host_method,
                {"query": "Profile SECRET_PROFILE Project"},
                data_dir=tmp_path,
                project_id=p1,
                store=store,
            )
        bodies = [m["body"] for m in tool_res["memories"]]
        assert "Profile pref" not in bodies
        assert "SECRET_PROFILE" not in bodies
        assert "Project protocol" in bodies

        # Verify archive search & archive reader (both LIKE and FTS) also block normal and poisoned profile rows.
        from openai4s.tools.osd_archive import execute_archive_host
        from openscidesk.migration import archive_search

        with closing(connect_knowledge_db(tmp_path)) as conn:
            pref_id = conn.execute(
                "SELECT id FROM osd_memories WHERE body='Profile pref' LIMIT 1"
            ).fetchone()[0]
            poison_id = conn.execute(
                "SELECT id FROM osd_memories WHERE body='SECRET_PROFILE' LIMIT 1"
            ).fetchone()[0]

        for synced in (False, True):
            if synced:
                assert archive_search.sync_archive_index(tmp_path)
            h_s_proj = _Handler(is_admin=False)
            assert osd_router.handle(
                h_s_proj,
                "GET",
                "/osd/migration/search",
                {"q": ["SECRET_PROFILE"], "project_id": [p1]},
                cfg,
                store,
                None,
            )
            assert h_s_proj.status == 200 and h_s_proj.payload["results"] == []

            h_s_all = _Handler(is_admin=False)
            assert osd_router.handle(
                h_s_all,
                "GET",
                "/osd/migration/search",
                {"q": ["Profile"]},
                cfg,
                store,
                None,
            )
            assert h_s_all.status == 200
            snippets = [r["snippet"] for r in h_s_all.payload["results"]]
            assert all("Profile pref" not in s and "SECRET_PROFILE" not in s for s in snippets)

            with execution_principal.scope(member_principal):
                arch_hits = execute_archive_host(
                    "osd_archive_search",
                    {"query": "Profile SECRET_PROFILE"},
                    data_dir=tmp_path,
                    project_id=p1,
                )["results"]
                assert all(
                    "Profile pref" not in r["snippet"] and "SECRET_PROFILE" not in r["snippet"]
                    for r in arch_hits
                )
                assert execute_archive_host(
                    "osd_archive_read",
                    {"ref_id": f"osd:memory:{poison_id}", "kind": "memory"},
                    data_dir=tmp_path,
                    project_id=p1,
                ) == {"error": "archive entry not found"}
                assert execute_archive_host(
                    "osd_archive_read",
                    {"ref_id": f"osd:memory:{pref_id}", "kind": "memory"},
                    data_dir=tmp_path,
                    project_id=p1,
                ) == {"error": "archive entry not found"}

        h_post_bad = _Handler(
            body={"body": "Mixed scope", "scope": "profile", "project_id": p1, "evidence_tier": "stated"},
            is_admin=True,
        )
        assert osd_router.handle(
            h_post_bad, "POST", "/osd/migration/memories", {}, cfg, store, None
        )
        assert h_post_bad.status == 400
    finally:
        store.close()


def test_subsecond_deadline_token_clamp_and_watchdog_budget(monkeypatch, tmp_path):
    import threading
    import time
    import openai4s.server.gateway as gateway_mod
    from openai4s.agent.compaction import estimate_tokens
    from openai4s.config import LLMConfig
    from openai4s.execution.watchdog import WatchdogPolicy, execute_with_watchdog
    from openai4s.llm.models import LLMDeadlineExceeded

    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="k", model="deepseek-chat"),
    )
    runner = SessionRunner(
        cfg,
        SimpleNamespace(emitter=lambda _fid: lambda _e: None),
        start_idle_sweeper=False,
    )
    try:
        pid = runner.store.create_project(name="BudgetClamp")["project_id"]
        sid = runner.store.new_frame(kind="turn", name="ClampSess", project_id=pid)
        monkeypatch.setattr(runner, "_spawn_title_summary", lambda *a, **kw: None)

        seen_calls: list[dict] = []
        mode = {"kind": "cap_default"}
        real_engine_cls = gateway_mod.AgentEngine
        orig_call_context = runner._auto_budget_call_context

        def patched_engine(*args, **kwargs):
            st = runner._existing_state(sid)
            kwargs["max_turns"] = 1
            kwargs["max_wall_time_s"] = 0.05 if mode["kind"] == "raise_deadline" else 0.25
            if mode["kind"] == "tight_prompt":
                kwargs["max_total_tokens"] = estimate_tokens(st.messages) + 25
            elif mode["kind"] == "prompt_exceeds":
                kwargs["max_total_tokens"] = 5
            else:
                kwargs["max_total_tokens"] = 512_000
            return real_engine_cls(*args, **kwargs)

        def patched_call_context(st):
            if mode["kind"] == "expired_before_chat" and st._active_run_state is not None:
                st._active_run_state.metadata["_engine_deadline_monotonic"] = time.monotonic() - 1.0
            elif mode["kind"] == "zero_tokens" and st._active_run_state is not None:
                st._active_run_state.metadata["_engine_remaining_output_tokens"] = 0
                st._active_run_state.metadata["_engine_remaining_tokens"] = 0
            return orig_call_context(st)

        def fake_chat(messages, llm_cfg, **kw):
            st = runner._existing_state(sid)
            meta = st._active_run_state.metadata
            seen_calls.append(
                {
                    "timeout_s": llm_cfg.timeout_s,
                    "total_timeout_s": llm_cfg.total_timeout_s,
                    "max_tokens": kw.get("max_tokens"),
                    "call_state_deadline": getattr(getattr(kw.get("should_cancel"), "call_state", None), "deadline", None),
                    "engine_deadline": meta.get("_engine_deadline_monotonic"),
                }
            )
            if mode["kind"] == "raise_deadline":
                dl = float(meta["_engine_deadline_monotonic"])
                wait_s = dl - time.monotonic() + 0.015
                if wait_s > 0:
                    threading.Event().wait(wait_s)
                raise LLMDeadlineExceeded("upstream deadline")
            return {"content": "ok", "finish_reason": "stop", "usage": {"total_tokens": 512_000}}

        monkeypatch.setattr(gateway_mod, "AgentEngine", patched_engine)
        monkeypatch.setattr(runner, "_auto_budget_call_context", patched_call_context)
        monkeypatch.setattr(gateway_mod, "chat", fake_chat)

        # 1. cfg.max_tokens (16384) must NEVER be raised to engine max_total_tokens (512000).
        res_cap = runner.run_message(sid, pid, "subsecond default cap")
        assert res_cap["status"] == "cancelled"
        assert len(seen_calls) == 1
        c1 = seen_calls[0]
        assert 0.05 <= c1["timeout_s"] <= 0.26
        assert c1["total_timeout_s"] == pytest.approx(1.0)
        assert c1["max_tokens"] == 16384
        assert c1["call_state_deadline"] <= c1["engine_deadline"] + 1e-5

        # 2. Tight max_total_tokens reserves prompt tokens and clamps max_tokens strictly below 16384.
        seen_calls.clear()
        mode["kind"] = "tight_prompt"
        runner.run_message(sid, pid, "tight prompt budget")
        assert len(seen_calls) == 1
        assert seen_calls[0]["max_tokens"] == 25

        # 3. Prompt exceeding max_total_tokens stops before provider call.
        seen_calls.clear()
        mode["kind"] = "prompt_exceeds"
        res_prompt = runner.run_message(sid, pid, "prompt exceeds budget")
        assert seen_calls == []
        assert res_prompt["status"] == "cancelled"

        seen_calls.clear()
        mode["kind"] = "expired_before_chat"
        res_exp = runner.run_message(sid, pid, "expired check")
        assert seen_calls == []
        assert res_exp["status"] == "cancelled"

        seen_calls.clear()
        mode["kind"] = "zero_tokens"
        res_tok = runner.run_message(sid, pid, "zero tokens check")
        assert seen_calls == []
        assert res_tok["status"] == "cancelled"

        seen_calls.clear()
        mode["kind"] = "raise_deadline"
        res_dl = runner.run_message(sid, pid, "raise deadline check")
        assert len(seen_calls) == 1
        assert res_dl["status"] == "cancelled"

        # 4. Watchdog sub-500ms clamping (not rounded up to 0.5s) and hard_deadline_monotonic pass-through.
        st = runner._state(sid, pid)
        captured_watchdogs: list[tuple[float, float | None]] = []
        monkeypatch.setattr(
            gateway_mod,
            "execute_with_watchdog",
            lambda _k, _l, _fn, *, policy, hard_deadline_monotonic=None, **_kw: (
                captured_watchdogs.append((policy.timeout_s, hard_deadline_monotonic))
                or {"error": None, "stdout": ""}
            ),
        )
        fake_lease = SimpleNamespace(kernel=SimpleNamespace(dispatcher=None))
        dl_sub500 = time.monotonic() + 0.15
        st._active_run_state = SimpleNamespace(
            metadata={"_engine_deadline_monotonic": dl_sub500}
        )
        out_clamp = runner._execute_with_watchdog(
            st, "x = 1", "agent", lambda _: None, language="r", lease=fake_lease
        )
        assert out_clamp == {"error": None, "stdout": ""}
        assert len(captured_watchdogs) == 1
        assert captured_watchdogs[0][0] == pytest.approx(0.15, abs=0.05)
        assert captured_watchdogs[0][1] == pytest.approx(dl_sub500, abs=1e-5)

        captured_watchdogs.clear()
        st._active_run_state = SimpleNamespace(
            metadata={"_engine_deadline_monotonic": time.monotonic() - 1.0}
        )
        out_expired = runner._execute_with_watchdog(
            st, "x = 1", "agent", lambda _: None, language="r", lease=fake_lease
        )
        assert out_expired == {"error": "wall_time_limit", "interrupted": True}
        assert captured_watchdogs == []

        # 5. execute_with_watchdog hard_deadline_monotonic breaks out of paused=True waits.
        unblock = threading.Event()
        fake_sup = SimpleNamespace(
            interrupt_if_current=lambda _lease: unblock.set() or True,
            kill_if_current=lambda _lease: True,
        )
        t0 = time.monotonic()
        wd_res = execute_with_watchdog(
            fake_sup,
            fake_lease,
            lambda _k: unblock.wait(timeout=5) and {"stdout": "", "error": "interrupted"},
            policy=WatchdogPolicy(timeout_s=10.0, poll_s=0.01, interrupt_grace_s=0.2, kill_grace_s=0.1),
            paused=lambda: True,
            hard_deadline_monotonic=t0 + 0.05,
        )
        assert time.monotonic() - t0 < 1.0
        assert wd_res.get("error") == "interrupted"
    finally:
        runner.close()


@pytest.mark.parametrize("reason", ["wall_time_limit", "token_limit"])
def test_budget_stop_flushes_partial_streamed_prose_on_reopen(reason):
    from openai4s.agent.events import RunFinished
    from openai4s.agent.models import EngineResult

    sent, visible = [], []
    sink = WebEventSink(sent.append, "f-budget", visible, lambda _: None)
    sink.emit(TurnStarted(0))
    sink.emit(TextDelta("Partial analysis before limit.\n```python\nx = 1\n", 0))
    sink.emit(RunFinished(EngineResult((), None, reason, 0, None)))

    assert [row["text"] for row in visible] == ["Partial analysis before limit."]
    drafts = [e for e in sent if e["type"] == "notebook_cell_draft"]
    assert drafts and drafts[-1]["status"] == "discarded"
    assert drafts[-1]["reason"] == "interrupted"


def test_rest_projects_budget_cancelled_and_v2_review_gate_with_cross_page_v1_preview(
    tmp_path,
):
    import openai4s.server.gateway as gateway_mod
    from openai4s.config import LLMConfig

    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="k", model="deepseek-chat"),
    )
    hub = SimpleNamespace(emitter=lambda _fid: lambda _e: None)
    runner = SessionRunner(cfg, hub, start_idle_sweeper=False)
    try:
        pid = runner.store.create_project(name="RestProj")["project_id"]
        fid = runner.store.new_frame(kind="turn", name="RestSess", project_id=pid)
        runner.store.add_message(
            root_frame_id=fid, branch_id=fid, role="user", content="Run", frame_id=fid
        )
        m_v1 = runner.store.add_message(
            root_frame_id=fid,
            branch_id=fid,
            role="assistant",
            content="Draft v1",
            frame_id=fid,
            metadata={"review_status": "candidate", "version": "v1", "turn_id": "t-1"},
        )
        runner.store.add_message(
            root_frame_id=fid,
            branch_id=fid,
            role="assistant",
            content="_Stopped token_",
            frame_id=fid,
            metadata={"cancelled": {"reason": "token_limit", "request_id": "req-tok"}},
        )
        runner.store.add_message(
            root_frame_id=fid,
            branch_id=fid,
            role="assistant",
            content="_Stopped wall_",
            frame_id=fid,
            metadata={"cancelled": {"reason": "wall_time_s", "request_id": "req-wall"}},
        )
        m_v2 = runner.store.add_message(
            root_frame_id=fid,
            branch_id=fid,
            role="assistant",
            content="Revised v2",
            frame_id=fid,
            metadata={
                "review_status": "verified",
                "version": "v2",
                "supersedes_message_id": m_v1["message_id"],
                "v1_message_id": m_v1["message_id"],
                "revision_round": 1,
                "revision_notice": "Updated denominator",
                "reviewed_candidate_sha256": "deadbeef1234",
                "anchors": ["s-1"],
                "coverage": {"file_integrity": True, "allow_download": True},
                "turn_id": "t-1",
            },
        )
        ckpt = runner.session_domain.create_checkpoint(fid, branch_id=fid, reason="branch-iso")
        other_br = runner.session_domain.fork_branch(
            fid, from_checkpoint_id=ckpt["checkpoint_id"], name="other-br"
        )["branch_id"]
        m_other_v1 = runner.store.add_message(
            root_frame_id=fid,
            branch_id=other_br,
            role="assistant",
            content="OTHER BRANCH SECRET v1",
            frame_id=fid,
            metadata={"review_status": "candidate", "version": "v1"},
        )
        m_v2_cross_branch = runner.store.add_message(
            root_frame_id=fid,
            branch_id=fid,
            role="assistant",
            content="Current branch v2",
            frame_id=fid,
            metadata={
                "review_status": "verified",
                "version": "v2",
                "supersedes_message_id": m_other_v1["message_id"],
                "v1_message_id": m_other_v1["message_id"],
                "revision_round": 1,
            },
        )

        handler_class = gateway_mod.make_handler(cfg, hub, runner)
        handler = object.__new__(handler_class)

        def fetch_page(query):
            replies = []
            handler._query = lambda: query
            handler._body = lambda: {}
            handler._json = lambda value, code=200: replies.append((code, value))
            handler._api("GET", f"/frames/{fid}/messages")
            return replies[-1]

        code, page = fetch_page({"newest_first": ["1"], "limit": ["3"]})
        assert code == 200
        by_id = {m["message_id"]: m for m in page["messages"]}
        v2_row = by_id[m_v2["message_id"]]
        gate = v2_row["review_status"]
        assert gate["status"] == "verified"
        assert gate["unverified"] is False
        assert gate["version"] == "v2"
        assert gate["v1_message_id"] == m_v1["message_id"]
        assert gate["supersedes_message_id"] == m_v1["message_id"]
        assert gate["reviewed_candidate_sha256"] == "deadbeef1234"
        assert gate["anchors"] == ["s-1"]
        assert gate["coverage"] == {"file_integrity": True, "allow_download": True}
        assert gate["v1_preview"]["message_id"] == m_v1["message_id"]
        assert gate["v1_preview"]["content"] == "Draft v1"
        assert "v1_preview" not in by_id[m_v2_cross_branch["message_id"]]["review_status"]

        code_full, full = fetch_page({"newest_first": ["1"], "limit": ["10"]})
        assert code_full == 200
        reasons = [m["cancelled"]["reason"] for m in full["messages"] if m.get("cancelled")]
        assert "token_limit" in reasons
        assert "wall_time_s" in reasons
        v2_full = next(m for m in full["messages"] if m["message_id"] == m_v2["message_id"])
        assert "v1_preview" not in v2_full["review_status"]

        # Orphaned completion_delivery metadata must fail closed on preview lookup.
        fid_bad = runner.store.new_frame(kind="turn", name="CorruptSess", project_id=pid)
        v1_bad = runner.store.add_message(
            root_frame_id=fid_bad,
            branch_id=fid_bad,
            role="assistant",
            content="Orphan delivery v1",
            frame_id=fid_bad,
            metadata={"completion_delivery": {"delivery_id": "missing-ledger-row"}},
        )
        with pytest.raises(RuntimeError, match="completion delivery"):
            runner.store.get_message_preview(fid_bad, v1_bad["message_id"], branch_id=fid_bad)
    finally:
        runner.close()


def test_unscoped_fts_does_not_let_profile_rows_crowd_out_authorized_results(
    monkeypatch, tmp_path
):
    from contextlib import closing
    from openai4s.store import Store
    from openscidesk import router as osd_router
    from openscidesk.migration import archive_search
    from openscidesk.migration.evidence_memory import (
        EvidenceMemory,
        connect_knowledge_db,
    )

    class _MemberHandler:
        def __init__(self):
            self._team_identity = SimpleNamespace(
                user_id="member-1", is_admin=False, role="member"
            )
            self.status = None
            self.payload = None

        def _body(self):
            return {}

        def _json(self, payload, status=200):
            self.status = status
            self.payload = payload

    cfg = Config(data_dir=tmp_path)
    store = Store(tmp_path / "openai4s.db")
    try:
        p1 = store.create_project(name="AuthorizedProj")["project_id"]
        store.governance.set_member(p1, "member-1", "member")
        mem = EvidenceMemory(tmp_path, store=store)
        token = "CROWD_TOKEN_XYZ"
        # Add 35 higher-ranked profile rows repeating the token, and 1 authorized project row.
        for idx in range(35):
            mem.add_memory(
                f"Private profile note {idx}: {token} {token} {token}",
                "stated",
                scope="profile",
            )
        mem.add_memory(
            f"Authorized project result: {token}",
            "observed",
            scope="project",
            project_id=p1,
        )
        assert archive_search.sync_archive_index(tmp_path)
        with closing(connect_knowledge_db(tmp_path)) as conn:
            meta_row = conn.execute(
                "SELECT COUNT(*) FROM osd_archive_meta WHERE scope='profile'"
            ).fetchone()
            assert meta_row[0] == 35

        # Direct archive search with include_profile=False and small limit must still find the project hit.
        hits_fts = archive_search.search_archive(
            tmp_path, token, limit=5, include_profile=False
        )
        assert len(hits_fts) == 1
        assert hits_fts[0]["project_id"] == p1
        assert token in hits_fts[0]["snippet"]

        # Unscoped HTTP route as non-admin member must behave identically.
        h_route = _MemberHandler()
        assert osd_router.handle(
            h_route, "GET", "/osd/migration/search", {"q": [token], "limit": ["5"]}, cfg, store, None
        )
        assert h_route.status == 200
        assert len(h_route.payload["results"]) == 1
        assert h_route.payload["results"][0]["project_id"] == p1
    finally:
        store.close()


def test_zero_cell_timeout_still_enforces_engine_hard_deadline(monkeypatch, tmp_path):
    import threading
    import time
    from openai4s.config import LLMConfig
    from openai4s.execution.watchdog import WatchdogPolicy, execute_with_watchdog

    started = threading.Event()
    interrupted = threading.Event()

    class _FakeKernel:
        def execute(self, code, **_kw):
            started.set()
            interrupted.wait(timeout=0.6)
            return {"stdout": "", "stderr": "", "error": "interrupted"}

    class _FakeSupervisor:
        def interrupt_if_current(self, _lease):
            interrupted.set()
            return True

        def kill_if_current(self, _lease):
            interrupted.set()
            return True

        def abandon_if_current(self, _lease):
            interrupted.set()

        def restart_if_current(self, _lease):
            return None

        def shutdown_if_current(self, _lease, **_kw):
            return None

    lease = SimpleNamespace(kernel=_FakeKernel(), generation=1)
    t0 = time.monotonic()
    res = execute_with_watchdog(
        _FakeSupervisor(),
        lease,
        lambda k: k.execute("sleep"),
        policy=WatchdogPolicy(
            timeout_s=0.0, poll_s=0.005, interrupt_grace_s=0.05, kill_grace_s=0.05
        ),
        paused=lambda: True,
        hard_deadline_monotonic=t0 + 0.02,
    )
    elapsed = time.monotonic() - t0
    assert interrupted.is_set()
    assert elapsed < 0.10
    assert "error" in res

    # Verify gateway _execute_with_watchdog with OPENAI4S_CELL_TIMEOUT=0 also enforces deadline.
    monkeypatch.setenv("OPENAI4S_CELL_TIMEOUT", "0")
    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="k", model="deepseek-chat"),
    )
    runner = SessionRunner(
        cfg,
        SimpleNamespace(emitter=lambda _fid: lambda _e: None),
        start_idle_sweeper=False,
    )
    try:
        pid = runner.store.create_project(name="ZeroTimeout")["project_id"]
        sid = runner.store.new_frame(kind="turn", name="ZeroTimeoutSess", project_id=pid)
        st = runner._state(sid, pid)
        gw_interrupted = threading.Event()

        class _GwKernel:
            def execute(self, code, **_kw):
                gw_interrupted.wait(timeout=0.6)
                return {"stdout": "", "stderr": "", "error": "interrupted"}

        gw_lease = SimpleNamespace(kernel=_GwKernel(), generation=1, language="python")
        monkeypatch.setattr(st.kernels, "interrupt_if_current", lambda _l: (gw_interrupted.set(), True)[1])
        monkeypatch.setattr(st.kernels, "kill_if_current", lambda _l: (gw_interrupted.set(), True)[1])
        monkeypatch.setattr(st.kernels, "abandon_if_current", lambda _l: gw_interrupted.set())
        monkeypatch.setattr(runner.sidecar_manifests, "record_result", lambda *_a, **_kw: None)
        st._active_run_state = SimpleNamespace(
            metadata={"_engine_deadline_monotonic": time.monotonic() + 0.02}
        )
        t1 = time.monotonic()
        out = runner._execute_with_watchdog(
            st, "sleep", "auto", lambda _chunk: None, language="python", lease=gw_lease
        )
        elapsed_gw = time.monotonic() - t1
        assert gw_interrupted.is_set()
        assert elapsed_gw < 0.12
        assert "error" in out
    finally:
        runner.close()


def test_chatgpt_plan_stream_and_reasoning_overrun_enforce_token_limit(monkeypatch, tmp_path):
    from openai4s import llm
    from openai4s.agent.compaction import estimate_tokens
    from openai4s.config import LLMConfig
    from openai4s.llm import chat

    cfg = LLMConfig(
        provider="chatgpt_plan",
        oauth_data_dir=tmp_path,
        model="test-plan-model",
        max_tokens=16384,
    )
    monkeypatch.setattr(
        "openai4s.llm.providers.responses.authorized_plan_model",
        lambda *_a, **_kw: "test-plan-token",
    )

    # 1. Multi-chunk SSE stream exceeding max_tokens=18 aborts early and ignores trailing usage=112.
    deltas: list[str] = []
    stream_checks: list[bool | None] = []

    def overrun_stream_sse(url, payload, headers, timeout, on_event):
        assert "max_output_tokens" not in payload
        for _ in range(10):
            res = on_event({"type": "response.output_text.delta", "delta": "abcdefghij " * 4})
            stream_checks.append(res)
            if res:
                return
        # Also verify if transport didn't break immediately, trailing completion is still ignored.
        on_event(
            {
                "type": "response.completed",
                "response": {
                    "output": [],
                    "usage": {"input_tokens": 12, "output_tokens": 100, "total_tokens": 112},
                },
            }
        )

    monkeypatch.setattr(llm.transport, "post_sse", overrun_stream_sse)
    reply1 = chat(
        [{"role": "user", "content": "hi"}],
        cfg,
        max_tokens=18,
        on_delta=deltas.append,
    )
    assert True in stream_checks
    assert reply1["finish_reason"] == "token_limit"
    assert estimate_tokens([{"role": "assistant", "content": "".join(deltas)}]) <= 30
    assert len("".join(deltas)) <= 18 * 4

    # 2. Hidden-reasoning overrun where delta fits but response.completed usage.output_tokens > cap.
    def hidden_reasoning_sse(url, payload, headers, timeout, on_event):
        on_event({"type": "response.output_text.delta", "delta": "ok"})
        on_event(
            {
                "type": "response.completed",
                "response": {
                    "output": [
                        {
                            "type": "function_call",
                            "call_id": "c1",
                            "name": "python",
                            "arguments": '{"code":"x=1"}',
                        }
                    ],
                    "usage": {"input_tokens": 12, "output_tokens": 100, "total_tokens": 112},
                },
            }
        )

    monkeypatch.setattr(llm.transport, "post_sse", hidden_reasoning_sse)
    reply2 = chat([{"role": "user", "content": "hi"}], cfg, max_tokens=18)
    assert reply2["finish_reason"] == "token_limit"
    assert reply2["tool_calls"] == []
    assert reply2["usage"]["total_tokens"] == 112

    # 3. End-to-end gateway ChatGPT Plan turn with 30-token total budget (reserve 12 -> max_tokens 18) stops on turn 1.
    runner = SessionRunner(
        Config(data_dir=tmp_path, llm=cfg),
        SimpleNamespace(emitter=lambda _fid: lambda _e: None),
        start_idle_sweeper=False,
    )
    try:
        pid = runner.store.create_project(name="PlanBudget")["project_id"]
        sid = runner.store.new_frame(kind="turn", name="PlanBudgetSess", project_id=pid)
        monkeypatch.setattr(runner, "_spawn_title_summary", lambda *a, **kw: None)
        import openai4s.server.gateway as gateway_mod

        real_engine = gateway_mod.AgentEngine

        def capped_engine(*args, **kwargs):
            st = runner._existing_state(sid)
            kwargs["max_total_tokens"] = estimate_tokens(st.messages) + 18
            return real_engine(*args, **kwargs)

        sse_calls = 0

        def long_sse(url, payload, headers, timeout, on_event):
            nonlocal sse_calls
            sse_calls += 1
            on_event({"type": "response.output_text.delta", "delta": "alpha beta " * 40})
            on_event(
                {
                    "type": "response.completed",
                    "response": {
                        "output": [],
                        "usage": {"input_tokens": 12, "output_tokens": 100, "total_tokens": 112},
                    },
                }
            )

        monkeypatch.setattr(gateway_mod, "AgentEngine", capped_engine)
        monkeypatch.setattr(llm.transport, "post_sse", long_sse)
        result = runner.run_message(sid, pid, "plan budget test")
        assert result["status"] == "cancelled"
        assert sse_calls == 1
        assistant_msgs = [
            m for m in runner.store.list_messages(sid) if m.get("role") == "assistant"
        ]
        assert len(assistant_msgs) == 2
        prose_body = str(assistant_msgs[0].get("content") or "")
        stop_body = str(assistant_msgs[1].get("content") or "")
        assert prose_body.startswith("alpha beta")
        assert len(prose_body) <= 18 * 4
        assert "_Stopped: this turn reached its token limit._" in stop_body
    finally:
        runner.close()


def test_chatgpt_plan_terminal_events_without_usage_enforce_cap(monkeypatch, tmp_path):
    import json
    from openai4s import llm
    from openai4s.agent.engine import AgentEngine
    from openai4s.agent.models import ExecutionOutcome
    from openai4s.agent.runtime import ChatModel
    from openai4s.config import LLMConfig
    from openai4s.llm import chat

    cfg = LLMConfig(
        provider="chatgpt_plan",
        oauth_data_dir=tmp_path,
        model="test-plan-model",
        max_tokens=16384,
    )
    monkeypatch.setattr(
        "openai4s.llm.providers.responses.authorized_plan_model",
        lambda *_a, **_kw: "test-plan-token",
    )

    # Probe A: response.output_item.done with ~20 tokens of tool arguments and no usage.
    def terminal_tool_item_sse(url, payload, headers, timeout, on_event):
        on_event(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "call_id": "call_over",
                    "name": "python",
                    "arguments": json.dumps({"code": "x = " + ("1 + " * 18) + "1"}),
                },
            }
        )
        on_event({"type": "response.completed", "response": {"output": []}})

    monkeypatch.setattr(llm.transport, "post_sse", terminal_tool_item_sse)
    reply_tool = chat([{"role": "user", "content": "hi"}], cfg, max_tokens=4)
    assert reply_tool["finish_reason"] == "token_limit"
    assert reply_tool["tool_calls"] == []

    executed: list = []
    engine = AgentEngine(
        ChatModel(cfg, lambda msgs, c, **kw: chat(msgs, c, max_tokens=4, **kw)),
        SimpleNamespace(execute=lambda *args: executed.append(args) or ExecutionOutcome()),
        max_turns=3,
        max_total_tokens=20,
    )
    res_tool = engine.run([{"role": "user", "content": "hi"}])
    assert res_tool.stop_reason == "token_limit"
    assert executed == []

    # Probe B: response.completed.output carrying over-budget message text with no deltas or usage.
    def completed_output_prose_sse(url, payload, headers, timeout, on_event):
        on_event(
            {
                "type": "response.completed",
                "response": {
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {"text": "alpha beta gamma delta " * 10},
                            ],
                        }
                    ]
                },
            }
        )

    monkeypatch.setattr(llm.transport, "post_sse", completed_output_prose_sse)
    reply_prose = chat([{"role": "user", "content": "hi"}], cfg, max_tokens=4)
    assert reply_prose["finish_reason"] == "token_limit"
    assert reply_prose["tool_calls"] == []
    assert len(reply_prose["content"]) <= 4 * 4


def test_expired_hard_deadline_refuses_to_start_cell_in_watchdog_and_gateway(
    monkeypatch, tmp_path
):
    import time
    from openai4s.config import LLMConfig
    from openai4s.execution.watchdog import WatchdogPolicy, execute_with_watchdog

    ran: list[str] = []
    fake_sup = SimpleNamespace(
        interrupt_if_current=lambda _l: True,
        kill_if_current=lambda _l: True,
        abandon_if_current=lambda _l: None,
        restart_if_current=lambda _l: None,
        shutdown_if_current=lambda _l, **_kw: None,
    )
    lease = SimpleNamespace(kernel=SimpleNamespace(), generation=1, language="python")
    with pytest.raises(TimeoutError, match="before execution started"):
        execute_with_watchdog(
            fake_sup,
            lease,
            lambda _k: ran.append("started") or {"stdout": "late"},
            policy=WatchdogPolicy(timeout_s=0.0, poll_s=0.005),
            hard_deadline_monotonic=time.monotonic() - 0.001,
        )
    assert ran == []

    # Gateway probe: recovery.touch consumes remaining 10 ms before watchdog runs -> cell must NOT start.
    monkeypatch.setenv("OPENAI4S_CELL_TIMEOUT", "0")
    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="k", model="deepseek-chat"),
    )
    runner = SessionRunner(
        cfg,
        SimpleNamespace(emitter=lambda _fid: lambda _e: None),
        start_idle_sweeper=False,
    )
    try:
        pid = runner.store.create_project(name="ExpiredStart")["project_id"]
        sid = runner.store.new_frame(kind="turn", name="ExpiredStartSess", project_id=pid)
        st = runner._state(sid, pid)
        gw_started: list[str] = []

        class _NeverStartKernel:
            def execute(self, code, **_kw):
                gw_started.append(code)
                return {"stdout": "should not run"}

        gw_lease = SimpleNamespace(kernel=_NeverStartKernel(), generation=1, language="python")
        orig_touch = runner.recovery.touch

        def slow_touch(st_arg, lang_arg, *, state: str = "active", **_kw):
            if state == "busy":
                time.sleep(0.025)
            return orig_touch(st_arg, lang_arg, state=state)

        monkeypatch.setattr(runner.recovery, "touch", slow_touch)
        st._active_run_state = SimpleNamespace(
            metadata={"_engine_deadline_monotonic": time.monotonic() + 0.01}
        )
        out = runner._execute_with_watchdog(
            st, "1 + 1", "auto", lambda _c: None, language="python", lease=gw_lease
        )
        assert out == {"error": "wall_time_limit", "interrupted": True}
        assert gw_started == []
    finally:
        runner.close()
