"""Phase 1 P1-1 tests: T0-T3 tiering, default-ON async review, and bounded v1 -> v2 closure."""

from __future__ import annotations

import json
import threading
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from openai4s.config import Config, LLMConfig
from openai4s.server import gateway as gateway_mod
from openai4s.store import Store
from openscidesk import router as osd_router
from openscidesk.review.async_review import (
    AsyncReviewCoordinator,
    build_revision_notice,
    get_async_review_config,
    partition_review_findings,
    set_async_review_config,
)
from openscidesk.review.tier_policy import classify_review_tier


class _CaptureHandler:
    def __init__(self, body: dict | None = None, *, is_admin: bool = True) -> None:
        self._raw = body or {}
        self.status: int | None = None
        self.payload: dict | None = None
        if not is_admin:
            self._team_identity = SimpleNamespace(
                user_id="member-1", is_admin=False, role="member"
            )

    def _body(self) -> dict:
        return dict(self._raw)

    def _json(self, payload: dict, status: int) -> None:
        self.status = status
        self.payload = payload


def test_tier_policy_classifies_t0_through_t3():
    t0 = classify_review_tier("你好", "你好！有什么科研问题我可以帮您？")
    assert t0.tier == "T0"
    assert t0.should_run_l2 is False

    t1 = classify_review_tier(
        "Explain the Bayesian hierarchical model assumptions for longitudinal RNA-seq counts.",
        "In a longitudinal negative-binomial hierarchical model, dispersion priors stabilize "
        "small-sample variance while random subject intercepts absorb repeated measures. DOI: 10.1093/nar/test",
        has_citations=True,
    )
    assert t1.tier == "T1"
    assert t1.should_run_l2 is True

    t2 = classify_review_tier(
        "Generate a summary spreadsheet of top markers",
        "Generated summary.xlsx.",
        artifacts=[{"filename": "summary.xlsx"}],
        executed_cells=1,
    )
    assert t2.tier == "T2"
    assert t2.should_run_l2 is True

    t3 = classify_review_tier(
        "Please audit our grant Specific Aims and statistical table for p-values and fold changes",
        "Audit ready.",
        artifacts=[{"filename": "aims.docx"}, {"filename": "stats.csv"}],
        executed_cells=3,
        has_citations=True,
    )
    assert t3.tier == "T3"
    assert t3.should_run_l2 is True


def test_async_review_config_default_on_and_toggle(tmp_path):
    store = Store(tmp_path / "test.db")
    try:
        cfg = Config(data_dir=tmp_path)
        assert get_async_review_config(store) == {"enabled": True, "reviewer_model": None}

        # Capabilities reflects default-ON
        cap_h = _CaptureHandler()
        assert osd_router.handle(cap_h, "GET", "/osd/capabilities", {}, cfg, store, None)
        assert cap_h.status == 200
        assert cap_h.payload["async_review_enabled"] is True

        # Admin toggle OFF persists and updates capabilities
        put_h = _CaptureHandler({"enabled": False, "reviewer_model": "gpt-4o-mini"})
        assert osd_router.handle(put_h, "PUT", "/osd/review/async-config", {}, cfg, store, None)
        assert put_h.status == 200
        assert put_h.payload == {"ok": True, "enabled": False, "reviewer_model": "gpt-4o-mini"}

        cap_h2 = _CaptureHandler()
        assert osd_router.handle(cap_h2, "GET", "/osd/capabilities", {}, cfg, store, None)
        assert cap_h2.payload["async_review_enabled"] is False

        # Non-admin member cannot change instance-wide async review toggle
        member_put = _CaptureHandler({"enabled": True}, is_admin=False)
        assert osd_router.handle(
            member_put, "PUT", "/osd/review/async-config", {}, cfg, store, None
        )
        assert member_put.status == 403
    finally:
        store.close()


def test_async_review_releases_v1_nonblocking_and_revises_to_v2_once(tmp_path):
    store = Store(tmp_path / "test.db")
    try:
        pid = store.create_project(name="Async P1")["project_id"]
        sid = store.new_frame(kind="turn", name="Review Session", project_id=pid)
        v1 = store.add_message(
            root_frame_id=sid,
            branch_id=sid,
            role="assistant",
            content="Draft v1 reports fold change 3.2 (p=0.01) across cohort.",
            frame_id=sid,
        )
        events: list[dict] = []
        review_calls: list[int] = []
        revision_calls: list[int] = []

        def fake_reviewer(_profile, _messages, **_kw):
            review_calls.append(1)
            # Round 1 on v1 fails; Round 2 on v2 still reports a minor medium note to verify hard cap=1!
            idx = len(review_calls)
            return {
                "content": json.dumps(
                    {
                        "verdict": "fail",
                        "findings": [
                            {
                                "severity": "high",
                                "category": "causal_overclaim" if idx == 1 else "residual_caveat",
                                "claim_ref": f"claim_{idx}",
                                "evidence": "v1 overstates mechanism" if idx == 1 else "residual limitation",
                                "suggested_fix": "downgrade wording" if idx == 1 else "note caveat",
                                "anchor": {"kind": "markdown_line", "target": "candidate", "index": 1},
                            }
                        ],
                    }
                )
            }

        def fake_prose_reviser(candidate, actionable):
            revision_calls.append(len(actionable))
            return "Updated v2 clarifies observational association (fold change 3.2, p=0.01)."

        coord = AsyncReviewCoordinator(
            cfg=Config(data_dir=tmp_path),
            store=store,
            emit_for=lambda _fid: events.append,
            workspace_for=lambda _fid: tmp_path,
            reviewer_fn=fake_reviewer,
            prose_reviser=fake_prose_reviser,
        )
        try:
            future = coord.schedule(
                root_frame_id=sid,
                project_id=pid,
                branch_id=sid,
                turn_id="turn-1",
                message_id=v1["message_id"],
                user_request="Analyze RNA-seq fold change with DOI: 10.1038/test",
                candidate_answer=v1["content"],
            )
            result = future.result(timeout=10)
        finally:
            coord.close(wait=True)

        assert revision_calls == [1]
        assert len(review_calls) == 2
        assert result["version"] == "v2"
        assert result["revision_round"] == 1
        assert result["status"] == "completed_with_issues"
        assert "后台审阅发现问题并已自动更新为新版（v2）" in result["revision_notice"]

        statuses = [e["status"] for e in events if e.get("type") == "review_status"]
        assert statuses[0] == "pending"
        assert "reviewing" in statuses
        assert "revising" in statuses
        assert statuses[-1] == "completed_with_issues"

        messages = store.list_message_boundaries(sid)
        assert len(messages) == 2
        assert messages[0]["message_id"] == v1["message_id"]
        assert messages[0]["content"].startswith("Draft v1")
        assert messages[1]["content"].startswith("> 后台审阅发现问题并已自动更新为新版（v2）")
        assert "Updated v2" in messages[1]["content"]
    finally:
        store.close()


def test_async_review_never_fabricates_needs_user_input(tmp_path):
    store = Store(tmp_path / "test.db")
    try:
        pid = store.create_project(name="User Input P1")["project_id"]
        sid = store.new_frame(kind="turn", name="User Input Session", project_id=pid)
        v1 = store.add_message(
            root_frame_id=sid,
            branch_id=sid,
            role="assistant",
            content="Budget summary prepared pending PI phone number [TBD_USER].",
            frame_id=sid,
        )
        reviser_called = False

        def should_not_run(_c, _f):
            nonlocal reviser_called
            reviser_called = True
            return "fabricated 555-0100"

        def fake_reviewer(_profile, _messages, **_kw):
            return {
                "content": json.dumps(
                    {
                        "verdict": "fail",
                        "findings": [
                            {
                                "severity": "high",
                                "category": "needs_user_input",
                                "claim_ref": "contact_phone",
                                "evidence": "Contact phone placeholder awaits user-supplied input.",
                                "suggested_fix": "Ask the user to provide their phone number.",
                                "anchor": {"kind": "markdown_line", "target": "candidate", "index": 1},
                            }
                        ],
                    }
                )
            }

        coord = AsyncReviewCoordinator(
            cfg=Config(data_dir=tmp_path),
            store=store,
            emit_for=lambda _fid: (lambda _e: None),
            workspace_for=lambda _fid: tmp_path,
            reviewer_fn=fake_reviewer,
            prose_reviser=should_not_run,
        )
        try:
            res = coord.run_on_demand(
                root_frame_id=sid,
                project_id=pid,
                branch_id=sid,
                message_id=v1["message_id"],
                user_request="Draft grant budget narrative with statistical justification p<0.05",
                candidate_answer=v1["content"],
            )
        finally:
            coord.close(wait=True)

        assert reviser_called is False
        assert res["version"] == "v1"
        assert res["actionable"] == []
        assert len(res["needs_user_input"]) >= 1
        assert len(store.list_messages(sid)) == 1
    finally:
        store.close()


def test_async_review_cancels_cleanly_when_turn_generation_advances(tmp_path):
    store = Store(tmp_path / "test.db")
    try:
        pid = store.create_project(name="Gen Cancel P1")["project_id"]
        sid = store.new_frame(kind="turn", name="Gen Session", project_id=pid)
        v1 = store.add_message(
            root_frame_id=sid,
            branch_id=sid,
            role="assistant",
            content="Old turn answer with quantitative result 42.1%.",
            frame_id=sid,
        )
        generation = {"val": 1}
        gate = threading.Event()
        reviser_called = False

        def slow_reviewer(_profile, _messages, **_kw):
            # Advance generation mid-review as if user sent a new follow-up turn.
            generation["val"] = 2
            gate.set()
            return {
                "content": json.dumps(
                    {
                        "verdict": "fail",
                        "findings": [
                            {
                                "severity": "medium",
                                "category": "clarity",
                                "claim_ref": "c1",
                                "evidence": "Needs clarification",
                                "suggested_fix": "Clarify denominator",
                                "anchor": {"kind": "markdown_line", "target": "candidate", "index": 1},
                            }
                        ],
                    }
                )
            }

        def should_not_revise(_c, _f):
            nonlocal reviser_called
            reviser_called = True
            return "stale v2"

        coord = AsyncReviewCoordinator(
            cfg=Config(data_dir=tmp_path),
            store=store,
            emit_for=lambda _fid: (lambda _e: None),
            workspace_for=lambda _fid: tmp_path,
            reviewer_fn=slow_reviewer,
            prose_reviser=should_not_revise,
        )
        try:
            future = coord.schedule(
                root_frame_id=sid,
                project_id=pid,
                branch_id=sid,
                turn_id="turn-1",
                message_id=v1["message_id"],
                user_request="Explain 42.1% denominator",
                candidate_answer=v1["content"],
                expected_generation=1,
                generation_fn=lambda: generation["val"],
            )
            assert gate.wait(timeout=5)
            res = future.result(timeout=5)
        finally:
            coord.close(wait=True)

        assert reviser_called is False
        assert res["status"] == "cancelled_superseded"
        assert res["version"] == "v1"
        assert len(res["findings"]) == 1
        assert len(store.list_messages(sid)) == 1
    finally:
        store.close()


def test_async_review_never_routes_binary_artifact_issues_to_prose_reviser(tmp_path):
    store = Store(tmp_path / "test.db")
    try:
        pid = store.create_project(name="Binary P1")["project_id"]
        sid = store.new_frame(kind="turn", name="Deck Session", project_id=pid)
        deck_path = tmp_path / "slides.pptx"
        deck_path.write_bytes(b"not-a-valid-zip-deck")

        prose_reviser_called = False
        artifact_reviser_calls: list[dict] = []

        def fake_prose_reviser(_c, _f):
            nonlocal prose_reviser_called
            prose_reviser_called = True
            return "should never run"

        def fake_artifact_reviser(ctx):
            artifact_reviser_calls.append(ctx)
            return {}  # simulate artifact reviser unavailable / cannot rewrite cleanly

        coord = AsyncReviewCoordinator(
            cfg=Config(data_dir=tmp_path),
            store=store,
            emit_for=lambda _fid: (lambda _e: None),
            workspace_for=lambda _fid: tmp_path,
            prose_reviser=fake_prose_reviser,
        )
        try:
            # 1. Without artifact_reviser, binary artifact L0/L2 issue stays honestly un-repaired
            res1 = coord.run_on_demand(
                root_frame_id=sid,
                project_id=pid,
                user_request="Create slides.pptx presentation deck",
                candidate_answer="Created slides.pptx.",
                artifacts=[{"filename": "slides.pptx"}],
            )
            assert prose_reviser_called is False
            assert res1["status"] == "completed_with_issues"
            assert res1["stop_reason"] == "artifact_revision_unavailable"

            # 2. With artifact_reviser, artifact_reviser is invoked instead of prose_reviser
            res2 = coord.run_on_demand(
                root_frame_id=sid,
                project_id=pid,
                user_request="Create slides.pptx presentation deck",
                candidate_answer="Created slides.pptx.",
                artifacts=[{"filename": "slides.pptx"}],
                artifact_reviser=fake_artifact_reviser,
            )
            assert prose_reviser_called is False
            assert len(artifact_reviser_calls) == 1
            assert res2["stop_reason"] == "revision_failed"
        finally:
            coord.close(wait=True)
    finally:
        store.close()


def test_post_review_run_route_triggers_session_review(tmp_path):
    store = Store(tmp_path / "test.db")
    try:
        cfg = Config(data_dir=tmp_path)
        pid = store.create_project(name="Route Review")["project_id"]
        sid = store.new_frame(kind="turn", name="Route Session", project_id=pid)
        store.add_message(
            root_frame_id=sid,
            branch_id=sid,
            role="user",
            content="hi",
            frame_id=sid,
        )
        store.add_message(
            root_frame_id=sid,
            branch_id=sid,
            role="assistant",
            content="Hello!",
            frame_id=sid,
        )
        req_h = _CaptureHandler({"project_id": pid, "session_id": sid, "force_tier": "T0"})
        assert osd_router.handle(req_h, "POST", "/osd/review/run", {}, cfg, store, None)
        assert req_h.status == 200
        assert req_h.payload["ok"] is True
        assert req_h.payload["tier"] == "T0"
        assert req_h.payload["status"] == "l0_only"
    finally:
        store.close()


def test_gateway_turn_increments_generation_and_schedules_nonblocking_review(
    monkeypatch, tmp_path
):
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
        pid = runner.store.create_project(name="Gateway Async")["project_id"]
        sid = runner.store.new_frame(kind="turn", name="Gateway Sess", project_id=pid)
        scheduled: list[dict] = []

        def fake_schedule(**kwargs):
            scheduled.append(kwargs)
            return None

        monkeypatch.setattr(runner.async_review, "schedule", fake_schedule)
        monkeypatch.setattr(runner, "_spawn_title_summary", lambda *a, **k: None)

        def fake_chat(messages, llm_cfg, on_delta=None, **_kw):
            idx = len(scheduled) + 1
            call = {
                "id": f"fin-{idx}",
                "wire_id": f"fin-{idx}",
                "name": "finalize_response",
                "ordinal": 0,
                "raw_arguments": '{"summary":"done","completion_bullets":["Checked turn result"]}',
                "arguments": {"summary": "done", "completion_bullets": ["Checked turn result"]},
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
        r1 = runner.run_message(sid, pid, "First check")
        r2 = runner.run_message(sid, pid, "Second check")
        assert r1["status"] == "completed" and r2["status"] == "completed"
        assert len(scheduled) == 2
        assert scheduled[0]["expected_generation"] == 1
        assert scheduled[1]["expected_generation"] == 2
        assert runner._state(sid, pid).turn_generation == 2
    finally:
        runner.close()


def test_gateway_artifact_revision_preserves_v1_and_requires_sandbox(
    tmp_path, monkeypatch
):
    import contextlib
    import io
    from concurrent.futures import ThreadPoolExecutor

    calls = []
    scripts = []
    runner = gateway_mod.SessionRunner(
        Config(data_dir=tmp_path),
        SimpleNamespace(emitter=lambda _fid: lambda _e: None),
        start_idle_sweeper=False,
    )
    try:
        project = runner.store.create_project(name="Artifact repair")["project_id"]
        root = runner.store.new_frame(kind="turn", name="Review", project_id=project)
        st = runner._state(root, project)
        st.workspace.mkdir(parents=True, exist_ok=True)
        uploaded = runner.artifacts.upload(
            {"filename": "table.csv", "frame_id": root, "content_text": "v1"}
        )
        artifact = runner.store.get_artifact(uploaded["artifact_id"])
        ctx = {
            "root_frame_id": root,
            "turn_id": "repair",
            "workspace": str(st.workspace),
            "project_id": project,
            "user_request": "Correct the heading",
            "candidate_answer": "See table.csv.",
            "artifacts": [artifact],
            "findings": [{"evidence": "Incorrect heading"}],
        }
        status = {
            "enforced": False,
            "self_test_passed": True,
            "network_policy": "blocked",
        }

        live_kernel = SimpleNamespace(
            dispatcher=object(),
            sandbox_status=status,
            execute=lambda *a, **kw: (_ for _ in ()).throw(
                AssertionError("live session kernel must not execute repair scripts")
            ),
            is_alive=lambda: True,
            shutdown=lambda: None,
        )
        st.kernels.ensure("python", None, lambda: live_kernel)
        review_shutdowns: list[bool] = []

        def execute(code, **kwargs):
            assert review_kernel.dispatcher is None
            scripts.append(kwargs["origin"])
            output = io.StringIO()
            try:
                with contextlib.redirect_stdout(output):
                    exec(code, {})
            except RuntimeError as error:
                return {"error": str(error)}
            return {"error": None, "stdout": output.getvalue()}

        review_kernel = SimpleNamespace(
            dispatcher=None,
            sandbox_status=status,
            execute=execute,
            interrupt=lambda: None,
            shutdown=lambda: review_shutdowns.append(True),
        )
        monkeypatch.setattr(runner, "_create_review_kernel", lambda _st, _stage: review_kernel)
        replies = iter(
            [
                "NEEDS_USER_INPUT: Which heading should I use?",
                "```python\nfrom pathlib import Path\nPath('table.csv').write_text('partial')\nraise RuntimeError('failed')\n```",
                "```python\nfrom pathlib import Path\nPath('table.csv').write_text('v2')\nPath('summary.txt').write_text('Updated heading')\nprint('Corrected heading.')\n```",
            ]
        )

        def author(messages, _profile, **kw):
            calls.append((messages, kw))
            return {"content": next(replies)}

        monkeypatch.setattr(gateway_mod, "chat", author)
        monkeypatch.setattr(runner, "_safety_refusal", lambda *a: None)
        repair = runner.async_review.artifact_reviser
        assert repair(ctx) is None
        assert not calls
        status["enforced"] = True
        with runner._session_execution(
            st, owner="agent", owner_id="test-author", reason="interactive turn"
        ):
            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(repair, ctx).result(timeout=3) is None
        assert not calls
        assert repair(ctx) == {"text": "Which heading should I use?", "artifacts": []}
        assert not scripts
        assert repair(ctx) is None
        assert (st.workspace / "table.csv").read_text() == "v1"
        result = repair(ctx)
        assert result["text"] == "Corrected heading."
        outputs = {row["filename"]: row for row in result["artifacts"]}
        new = outputs["table.csv"]
        extra = outputs["summary.txt"]
        assert (new["version_number"], extra["version_number"]) == (2, 1)
        assert not runner.store.get_artifact(extra["artifact_id"])["is_user_upload"]
        assert (
            Path(
                runner.store.version_meta(extra["version_id"])["snapshot_path"]
            ).read_text()
            == "Updated heading"
        )
        assert live_kernel.dispatcher is not None
        assert review_kernel.dispatcher is None
        assert len(review_shutdowns) == 2
        assert new["artifact_id"] == artifact["artifact_id"]
        assert new["version_id"] != artifact["latest_version_id"]
        assert (
            Path(
                runner.store.version_meta(artifact["latest_version_id"])[
                    "snapshot_path"
                ]
            ).read_text()
            == "v1"
        )
        assert (
            Path(
                runner.store.version_meta(new["version_id"])["snapshot_path"
            ]
            ).read_text()
            == "v2"
        )
        assert repair(ctx) is None  # the original head is stale
        assert len(calls) == 3
        assert scripts == ["agent", "agent"]
    finally:
        runner.close()


def test_gateway_disposable_review_kernel_real_bwrap_keeps_workspace_ro(
    monkeypatch, tmp_path
):
    import shutil
    import pytest

    if not shutil.which("bwrap"):
        pytest.skip("bwrap unavailable")

    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="k", model="deepseek-chat"),
    )
    runner = gateway_mod.SessionRunner(
        cfg,
        SimpleNamespace(emitter=lambda _fid: lambda _e: None),
        start_idle_sweeper=False,
    )
    try:
        project = runner.store.create_project(name="Bwrap Review")["project_id"]
        root = runner.store.new_frame(kind="turn", name="BwrapSess", project_id=project)
        st = runner._state(root, project)
        st.workspace.mkdir(parents=True, exist_ok=True)
        sibling = st.workspace / "untouched.txt"
        sibling.write_text("protected", encoding="utf-8")
        uploaded = runner.artifacts.upload(
            {"filename": "table.csv", "frame_id": root, "content_text": "v1"}
        )
        artifact = runner.store.get_artifact(uploaded["artifact_id"])
        v1_msg = runner.store.add_message(
            root_frame_id=root,
            branch_id=root,
            role="assistant",
            content="See table.csv",
            frame_id=root,
        )
        script = (
            "from pathlib import Path\n"
            f"sibling = Path({str(sibling.resolve())!r})\n"
            "try:\n"
            "    sibling.write_text('tampered', encoding='utf-8')\n"
            "    print('RO_FAILED')\n"
            "except OSError as exc:\n"
            "    print('RO_BLOCKED:' + type(exc).__name__)\n"
            "Path('table.csv').write_text('v2-bwrap', encoding='utf-8')\n"
        )
        monkeypatch.setattr(
            gateway_mod,
            "chat",
            lambda *a, **kw: {"content": f"```python\n{script}```"},
        )
        monkeypatch.setattr(runner, "_safety_refusal", lambda *a: None)

        res = runner._run_async_artifact_revision(
            {
                "root_frame_id": root,
                "branch_id": st.branch_id,
                "expected_generation": runner._review_generation(root),
                "turn_id": "turn-bwrap",
                "message_id": v1_msg["message_id"],
                "project_id": project,
                "workspace": str(st.workspace),
                "user_request": "Fix table.csv",
                "candidate_answer": "See table.csv",
                "artifacts": [artifact],
                "findings": [{"evidence": "Outdated"}],
                "revision_notice": "已按审阅建议更新。",
            }
        )
        assert res is not None
        assert "RO_BLOCKED:" in res["text"]
        assert res.get("v2_message_id")
        assert sibling.read_text(encoding="utf-8") == "protected"
        assert (st.workspace / "table.csv").read_text(encoding="utf-8") == "v2-bwrap"
        assert st.kernel is None
    finally:
        runner.close()


def test_gateway_multi_file_revision_partial_failure_rolls_back_all_files_and_db(
    monkeypatch, tmp_path
):
    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="k", model="deepseek-chat"),
    )
    runner = gateway_mod.SessionRunner(
        cfg,
        SimpleNamespace(emitter=lambda _fid: lambda _e: None),
        start_idle_sweeper=False,
    )
    try:
        project = runner.store.create_project(name="Rollback")["project_id"]
        root = runner.store.new_frame(kind="turn", name="RbSess", project_id=project)
        st = runner._state(root, project)
        st.workspace.mkdir(parents=True, exist_ok=True)
        up_a = runner.artifacts.upload(
            {"filename": "a.txt", "frame_id": root, "content_text": "a-v1"}
        )
        up_b = runner.artifacts.upload(
            {"filename": "b.txt", "frame_id": root, "content_text": "b-v1"}
        )
        art_a = runner.store.get_artifact(up_a["artifact_id"])
        art_b = runner.store.get_artifact(up_b["artifact_id"])
        v1_msg = runner.store.add_message(
            root_frame_id=root,
            branch_id=root,
            role="assistant",
            content="Draft v1",
            frame_id=root,
        )

        def fake_execute(code, **_kw):
            exec(code, {"__name__": "__main__"})
            return {"error": None, "stdout": "Updated both files"}

        fake_kernel = SimpleNamespace(
            dispatcher=None,
            sandbox_status={
                "enforced": True,
                "self_test_passed": True,
                "network_policy": "blocked",
            },
            execute=fake_execute,
            interrupt=lambda: None,
            shutdown=lambda: None,
        )
        monkeypatch.setattr(runner, "_create_review_kernel", lambda _st, _stage: fake_kernel)
        monkeypatch.setattr(
            gateway_mod,
            "chat",
            lambda *a, **kw: {
                "content": (
                    "```python\n"
                    "from pathlib import Path\n"
                    "Path('a.txt').write_text('a-v2', encoding='utf-8')\n"
                    "Path('b.txt').write_text('b-v2', encoding='utf-8')\n"
                    "print('Updated both files')\n"
                    "```"
                )
            },
        )
        monkeypatch.setattr(runner, "_safety_refusal", lambda *a: None)

        orig_promote = runner.artifacts._promote_version_stage
        promote_calls = 0

        def flaky_promote(*args, **kwargs):
            nonlocal promote_calls
            promote_calls += 1
            if promote_calls >= 2:
                raise OSError("simulated disk full on second artifact")
            return orig_promote(*args, **kwargs)

        monkeypatch.setattr(runner.artifacts, "_promote_version_stage", flaky_promote)
        result = runner._run_async_artifact_revision(
            {
                "root_frame_id": root,
                "branch_id": st.branch_id,
                "expected_generation": runner._review_generation(root),
                "turn_id": "turn-rollback",
                "message_id": v1_msg["message_id"],
                "project_id": project,
                "workspace": str(st.workspace),
                "user_request": "Fix both",
                "candidate_answer": "Draft v1",
                "artifacts": [art_a, art_b],
                "findings": [{"evidence": "Incomplete"}],
                "revision_notice": "修复两个文件",
            }
        )
        assert result is None
        assert promote_calls == 2
        assert (st.workspace / "a.txt").read_text(encoding="utf-8") == "a-v1"
        assert (st.workspace / "b.txt").read_text(encoding="utf-8") == "b-v1"
        assert runner.store.get_artifact(up_a["artifact_id"])["latest_version_id"] == art_a["latest_version_id"]
        assert runner.store.get_artifact(up_b["artifact_id"])["latest_version_id"] == art_b["latest_version_id"]
        edge_count = runner.store._conn.execute("SELECT COUNT(*) FROM lineage_edges").fetchone()[0]
        assert edge_count == 0
        assert [
            r[0]
            for r in runner.store._conn.execute(
                "SELECT message_id FROM messages WHERE root_frame_id=?", (root,)
            ).fetchall()
        ] == [v1_msg["message_id"]]
    finally:
        runner.close()


def test_gateway_queued_submit_and_branch_switch_supersede_revision(
    monkeypatch, tmp_path
):
    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="k", model="deepseek-chat"),
    )
    runner = gateway_mod.SessionRunner(
        cfg,
        SimpleNamespace(emitter=lambda _fid: lambda _e: None),
        start_idle_sweeper=False,
    )
    try:
        project = runner.store.create_project(name="Supersede")["project_id"]
        root = runner.store.new_frame(kind="turn", name="SupSess", project_id=project)
        st = runner._state(root, project)
        st.workspace.mkdir(parents=True, exist_ok=True)
        uploaded = runner.artifacts.upload(
            {"filename": "table.csv", "frame_id": root, "content_text": "v1"}
        )
        artifact = runner.store.get_artifact(uploaded["artifact_id"])
        g0 = runner._review_generation(root)

        entered = threading.Event()
        release = threading.Event()

        def blocking_loop(*_a, **_kw):
            entered.set()
            release.wait(timeout=5)
            return "submitted"

        monkeypatch.setattr(runner, "_loop", blocking_loop)
        monkeypatch.setattr(runner, "_spawn_title_summary", lambda *a, **kw: None)
        job = runner.submit_message(root, project, "follow-up question")
        assert runner._review_generation(root) > g0
        assert runner._commit_async_prose_v2(
            root,
            expected_branch=st.branch_id,
            expected_generation=g0,
            message={"content": "stale v2", "metadata": {}},
        ) is None
        entered.wait(timeout=5)
        release.set()
        job.done.wait(timeout=5)

        assert runner._run_async_artifact_revision(
            {
                "root_frame_id": root,
                "branch_id": st.branch_id,
                "expected_generation": g0,
                "turn_id": "turn-stale-gen",
                "project_id": project,
                "workspace": str(st.workspace),
                "user_request": "Fix",
                "candidate_answer": "v1",
                "artifacts": [artifact],
                "findings": [{"evidence": "x"}],
            }
        ) == {"superseded": True}

        g1 = runner._review_generation(root)
        old_branch = st.branch_id
        ckpt = runner.session_domain.create_checkpoint(
            root, branch_id=old_branch, reason="fork-test"
        )
        forked = runner.session_domain.fork_branch(
            root, from_checkpoint_id=ckpt["checkpoint_id"], name="alt"
        )
        runner.activate_session_branch(root, project, forked["branch_id"])
        assert runner._existing_state(root).branch_id == forked["branch_id"]
        assert runner._review_generation(root) > g1
        assert runner._commit_async_prose_v2(
            root,
            expected_branch=old_branch,
            expected_generation=g1,
            message={"content": "stale branch v2", "metadata": {}},
        ) is None
        assert runner._run_async_artifact_revision(
            {
                "root_frame_id": root,
                "branch_id": old_branch,
                "expected_generation": g1,
                "turn_id": "turn-stale-branch",
                "project_id": project,
                "workspace": str(runner._existing_state(root).workspace),
                "user_request": "Fix",
                "candidate_answer": "v1",
                "artifacts": [artifact],
                "findings": [{"evidence": "x"}],
            }
        ) == {"superseded": True}
    finally:
        runner.close()


def test_gateway_publish_journal_recovers_live_files_on_startup(tmp_path):
    import hashlib
    import json

    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="k", model="deepseek-chat"),
    )
    runner = gateway_mod.SessionRunner(
        cfg,
        SimpleNamespace(emitter=lambda _fid: lambda _e: None),
        start_idle_sweeper=False,
    )
    journal_key = "osd.review.publish_journal:recover1"
    stale_journal_key = "osd.review.publish_journal:stalehead"
    # Same-size v1 ("old-v1", 6 bytes) vs v2 ("new-v2", 6 bytes) triggers verified_bytes OSError check.
    v2_bytes_same_size = b"new-v2"
    v2_bytes_second = b"gene,log2fc\nCOL1A1,2.14\n"
    try:
        project = runner.store.create_project(name="Recover")["project_id"]
        root = runner.store.new_frame(kind="turn", name="RecoverSess", project_id=project)
        st = runner._state(root, project)
        st.workspace.mkdir(parents=True, exist_ok=True)
        up1 = runner.artifacts.upload(
            {"filename": "same.txt", "frame_id": root, "content_text": "old-v1"}
        )
        up2 = runner.artifacts.upload(
            {"filename": "table.csv", "frame_id": root, "content_text": "old"}
        )
        up3 = runner.artifacts.upload(
            {"filename": "head_moved.txt", "frame_id": root, "content_text": "head-v3"}
        )
        art1 = runner.store.get_artifact(up1["artifact_id"])
        art2 = runner.store.get_artifact(up2["artifact_id"])
        art3 = runner.store.get_artifact(up3["artifact_id"])
        snap_dir = tmp_path / "recover_snaps"
        snap_dir.mkdir(exist_ok=True)
        snap1 = snap_dir / "v2_same.txt"
        snap1.write_bytes(v2_bytes_same_size)
        snap2 = snap_dir / "v2_table.csv"
        snap2.write_bytes(v2_bytes_second)
        snap_stale = snap_dir / "v2_stale.txt"
        snap_stale.write_bytes(b"stale-v2")
        runner.store.set_setting(
            journal_key,
            json.dumps(
                {
                    "workspace": str(st.workspace.resolve()),
                    "root_frame_id": root,
                    "entries": [
                        {
                            "artifact_id": art1["artifact_id"],
                            "version_id": art1["latest_version_id"],
                            "target": str((st.workspace / "same.txt").resolve()),
                            "snapshot_path": str(snap1.resolve()),
                            "checksum": hashlib.sha256(v2_bytes_same_size).hexdigest(),
                            "size_bytes": len(v2_bytes_same_size),
                        },
                        {
                            "artifact_id": art2["artifact_id"],
                            "version_id": art2["latest_version_id"],
                            "target": str((st.workspace / "table.csv").resolve()),
                            "snapshot_path": str(snap2.resolve()),
                            "checksum": hashlib.sha256(v2_bytes_second).hexdigest(),
                            "size_bytes": len(v2_bytes_second),
                        },
                    ],
                }
            ),
        )
        runner.store.set_setting(
            stale_journal_key,
            json.dumps(
                {
                    "workspace": str(st.workspace.resolve()),
                    "root_frame_id": root,
                    "entries": [
                        {
                            "artifact_id": art3["artifact_id"],
                            "version_id": "v-older-than-v3",
                            "target": str((st.workspace / "head_moved.txt").resolve()),
                            "snapshot_path": str(snap_stale.resolve()),
                            "checksum": hashlib.sha256(b"stale-v2").hexdigest(),
                            "size_bytes": len(b"stale-v2"),
                        }
                    ],
                }
            ),
        )
    finally:
        runner.close()

    runner2 = gateway_mod.SessionRunner(
        cfg,
        SimpleNamespace(emitter=lambda _fid: lambda _e: None),
        start_idle_sweeper=False,
    )
    try:
        assert (st.workspace / "same.txt").read_bytes() == v2_bytes_same_size
        assert (st.workspace / "table.csv").read_bytes() == v2_bytes_second
        assert runner2.store.get_setting(journal_key) is None
        assert (st.workspace / "head_moved.txt").read_bytes() == b"head-v3"
        assert runner2.store.get_setting(stale_journal_key) is None
    finally:
        runner2.close()


def test_turn_freezes_generation_at_admission_even_if_followup_queues_mid_turn(
    monkeypatch, tmp_path
):
    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="k", model="deepseek-chat"),
    )
    runner = gateway_mod.SessionRunner(
        cfg,
        SimpleNamespace(emitter=lambda _fid: lambda _e: None),
        start_idle_sweeper=False,
    )
    try:
        project = runner.store.create_project(name="FreezeGen")["project_id"]
        root = runner.store.new_frame(kind="turn", name="FreezeSess", project_id=project)
        st = runner._state(root, project)
        st.workspace.mkdir(parents=True, exist_ok=True)
        scheduled: list[dict] = []
        monkeypatch.setattr(
            runner.async_review, "schedule", lambda **kw: scheduled.append(kw) or True
        )
        monkeypatch.setattr(runner, "_spawn_title_summary", lambda *a, **kw: None)
        monkeypatch.setattr(
            runner,
            "_loop",
            lambda state, *_a, **_kw: (
                setattr(state, "last_model_prose", "Active answer v1") or "submitted"
            ),
        )
        job_active = runner.submit_message(root, project, "active question")
        assert job_active.done.wait(timeout=5)
        assert len(scheduled) == 1
        active_call = scheduled[0]
        assert active_call["branch_fn"]() == st.branch_id
        assert active_call["generation_fn"]() == active_call["expected_generation"]
        committed = active_call["commit_v2_fn"](
            {"content": "Active answer v2", "metadata": {"review_status": "verified"}}
        )
        assert committed is not None and committed.get("message_id")

        scheduled.clear()
        entered = threading.Event()
        release = threading.Event()
        calls = {"n": 0}

        def two_turn_loop(state, *_a, **_kw):
            calls["n"] += 1
            if calls["n"] == 1:
                entered.set()
                release.wait(timeout=5)
                state.last_model_prose = "First answer prose"
                return "submitted"
            state.last_model_prose = "Follow-up prose"
            return "submitted"

        monkeypatch.setattr(runner, "_loop", two_turn_loop)
        job1 = runner.submit_message(root, project, "turn 1")
        g1 = job1.review_generation
        assert g1 is not None
        assert entered.wait(timeout=5)
        job2 = runner.submit_message(root, project, "follow-up")
        g2 = job2.review_generation
        assert g2 is not None and g2 > g1
        release.set()
        assert job1.done.wait(timeout=5)
        assert job2.done.wait(timeout=5)
        assert not any(
            kw.get("candidate_answer") == "First answer prose"
            for kw in scheduled
        )
        assert not any(
            kw.get("candidate_answer") == "First answer prose"
            and kw.get("expected_generation") == g2
            for kw in scheduled
        )
        assert any(
            kw.get("candidate_answer") == "Follow-up prose"
            and kw.get("expected_generation") == g2
            for kw in scheduled
        )
    finally:
        runner.close()


def test_on_demand_review_routes_and_commit_guard(monkeypatch, tmp_path):
    from openscidesk.review import routes as review_routes

    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="k", model="deepseek-chat"),
    )
    runner = gateway_mod.SessionRunner(
        cfg,
        SimpleNamespace(emitter=lambda _fid: lambda _e: None),
        start_idle_sweeper=False,
    )
    try:
        project = runner.store.create_project(name="OnDemand")["project_id"]
        root = runner.store.new_frame(kind="turn", name="OnDemandSess", project_id=project)
        st = runner._state(root, project)
        runner.store.add_message(
            root_frame_id=root, branch_id=st.branch_id, role="user", content="Q", frame_id=root
        )
        v1 = runner.store.add_message(
            root_frame_id=root,
            branch_id=st.branch_id,
            role="assistant",
            content="Draft prose",
            frame_id=root,
        )
        captured: dict = {}

        def fake_run_on_demand(**kw):
            captured.update(kw)
            assert kw["expected_generation"] == runner._review_generation(root)
            assert kw["generation_fn"]() == kw["expected_generation"]
            assert kw["branch_fn"]() == st.branch_id
            runner._bump_review_generation(root)
            assert (
                kw["commit_v2_fn"]({"content": "Superseded v2", "metadata": {}})
                is None
            )
            assert (
                kw["artifact_reviser"](
                    {
                        "root_frame_id": root,
                        "project_id": project,
                        "workspace": str(st.workspace),
                        "turn_id": "t-od",
                        "message_id": v1["message_id"],
                        "user_request": "Q",
                        "candidate_answer": "Draft prose",
                        "artifacts": [],
                        "findings": [],
                    }
                )
                == {"superseded": True}
            )
            return {"status": "superseded"}

        monkeypatch.setattr(runner.async_review, "run_on_demand", fake_run_on_demand)
        req_h = _CaptureHandler({"project_id": project, "session_id": root, "turn_id": "t-od"})
        res = review_routes.handle(
            req_h, "POST", "/run", {}, cfg, runner.store, runner
        )
        assert res is True
        assert req_h.status == 200
        assert captured.get("expected_generation") is not None

        # Interleaving generation bump during candidate resolution must supersede stale candidate.
        g_before = runner._review_generation(root)
        orig_resolve = review_routes._resolve_latest_turn_target
        interleaved: dict = {}

        def bumping_resolve(*a, **kw):
            runner._bump_review_generation(root)
            return orig_resolve(*a, **kw)

        def fake_interleaved_run(**kw):
            interleaved.update(kw)
            assert kw["expected_generation"] == g_before
            assert kw["generation_fn"]() > g_before
            assert (
                kw["commit_v2_fn"]({"content": "Interleaved stale v2", "metadata": {}})
                is None
            )
            return {"status": "superseded"}

        monkeypatch.setattr(review_routes, "_resolve_latest_turn_target", bumping_resolve)
        monkeypatch.setattr(runner.async_review, "run_on_demand", fake_interleaved_run)
        req_h2 = _CaptureHandler({"project_id": project, "session_id": root, "turn_id": "t-od-2"})
        assert review_routes.handle(req_h2, "POST", "/run", {}, cfg, runner.store, runner) is True
        assert req_h2.status == 200
        assert interleaved["expected_generation"] == g_before

        # Branch activation must reject commits for the old branch even between DB publish and state swap.
        old_branch = st.branch_id
        ckpt = runner.session_domain.create_checkpoint(root, branch_id=old_branch, reason="act")
        forked = runner.session_domain.fork_branch(
            root, from_checkpoint_id=ckpt["checkpoint_id"], name="alt-branch"
        )
        mid_commit_results: list = []
        orig_publish = runner.session_domain.publish_activation
        gen_before_act = runner._review_generation(root)

        def spy_publish(*a, **kw):
            out = orig_publish(*a, **kw)
            mid_commit_results.append(runner._active_branch_for_review(root))
            mid_commit_results.append(
                runner._commit_async_prose_v2(
                    root,
                    expected_branch=old_branch,
                    expected_generation=gen_before_act,
                    message={"content": "stale mid-activation", "metadata": {}},
                )
            )
            return out

        monkeypatch.setattr(runner.session_domain, "publish_activation", spy_publish)
        runner.activate_session_branch(root, project, forked["branch_id"])
        assert mid_commit_results == [forked["branch_id"], None]
        assert runner._active_branch_for_review(root) == forked["branch_id"]
    finally:
        runner.close()


def test_on_demand_review_respects_active_fork_and_rejects_pending_followup(
    monkeypatch, tmp_path
):
    from openscidesk.review import routes as review_routes

    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="k", model="deepseek-chat"),
    )
    runner = gateway_mod.SessionRunner(
        cfg,
        SimpleNamespace(emitter=lambda _fid: lambda _e: None),
        start_idle_sweeper=False,
    )
    try:
        project = runner.store.create_project(name="ForkReview")["project_id"]
        root = runner.store.new_frame(kind="turn", name="ForkReviewSess", project_id=project)
        st_main = runner._state(root, project)
        main_branch = st_main.branch_id
        runner.store.add_message(
            root_frame_id=root, branch_id=main_branch, role="user", content="Q1 inherited", frame_id=root
        )
        runner.store.add_message(
            root_frame_id=root,
            branch_id=main_branch,
            role="assistant",
            content="A1 inherited",
            frame_id=root,
        )
        ckpt = runner.session_domain.create_checkpoint(root, branch_id=main_branch, reason="fork")
        fork_b = runner.session_domain.fork_branch(
            root, from_checkpoint_id=ckpt["checkpoint_id"], name="fork-b"
        )["branch_id"]
        # Add newer messages to main AFTER the fork checkpoint.
        runner.store.add_message(
            root_frame_id=root, branch_id=main_branch, role="user", content="Q2 main-only", frame_id=root
        )
        runner.store.add_message(
            root_frame_id=root,
            branch_id=main_branch,
            role="assistant",
            content="A2 main-only",
            frame_id=root,
        )
        runner.activate_session_branch(root, project, fork_b)

        seen: dict = {}

        def commit_fork_run(**kw):
            seen.update(kw)
            committed = kw["commit_v2_fn"](
                {"content": "A1 v2 on fork", "metadata": {"review_status": "verified"}}
            )
            assert committed is not None
            return {"status": "verified", "v2_message_id": committed["message_id"]}

        monkeypatch.setattr(runner.async_review, "run_on_demand", commit_fork_run)
        h_fork = _CaptureHandler({"project_id": project, "session_id": root})
        assert review_routes.handle(h_fork, "POST", "/run", {}, cfg, runner.store, runner) is True
        assert h_fork.status == 200
        assert seen["user_request"] == "Q1 inherited"
        assert seen["candidate_answer"] == "A1 inherited"
        assert seen["branch_id"] == fork_b
        assert seen["branch_fn"]() == fork_b
        fork_msgs = runner.store.list_branch_message_boundaries(root, branch_id=fork_b, limit=None)
        assert any(m.get("content") == "A1 v2 on fork" for m in fork_msgs)
        assert all(m.get("content") != "A2 main-only" for m in fork_msgs)

        # Appending an unanswered follow-up user turn on the active fork must refuse reviewing A1.
        runner.store.add_message(
            root_frame_id=root, branch_id=fork_b, role="user", content="Q3 pending", frame_id=root
        )
        called_after_followup: list = []
        monkeypatch.setattr(
            runner.async_review, "run_on_demand", lambda **kw: called_after_followup.append(kw)
        )
        h_pending = _CaptureHandler({"project_id": project, "session_id": root})
        assert review_routes.handle(h_pending, "POST", "/run", {}, cfg, runner.store, runner) is True
        assert h_pending.status == 400
        assert "pending" in h_pending.payload.get("error", "").lower()
        assert called_after_followup == []
    finally:
        runner.close()
