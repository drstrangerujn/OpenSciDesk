"""Offline contracts at the product launch, prompt, host, and review boundaries."""

from __future__ import annotations

import hashlib
import importlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openai4s.store import Store
from openscidesk.migration.evidence_memory import EvidenceMemory, connect_knowledge_db


@pytest.fixture
def store(tmp_path):
    with closing(Store(tmp_path / "openai4s.db")) as database:
        yield database


@pytest.mark.parametrize(
    "field",
    [
        "stage8_live_notebook_lineage",
        "stage9_artifact_workbench",
        "stage11_durable_remote_compute",
    ],
)
def test_stage_flags_belong_to_product_launcher(field, monkeypatch):
    from openai4s.config import RoadmapFeatureFlags
    from openscidesk.cli import _LAUNCH_DEFAULTS, _apply_product_llm_defaults

    key = "OPENAI4S_" + field.upper()
    monkeypatch.delenv(key, raising=False)
    assert not getattr(RoadmapFeatureFlags(), field)
    assert _LAUNCH_DEFAULTS[key] == "1"
    for setting in _LAUNCH_DEFAULTS:
        monkeypatch.setenv(setting, "")
        monkeypatch.delenv(setting)
    _apply_product_llm_defaults()
    assert getattr(RoadmapFeatureFlags(), field)
    monkeypatch.setenv(key, "0")
    _apply_product_llm_defaults()
    assert not getattr(RoadmapFeatureFlags(), field)


def test_recall_filters_ranks_and_bounds_scopes(tmp_path):
    memory = EvidenceMemory(tmp_path)
    memory.add_memory("calibration units", "stated", scope="profile")
    memory.add_memory("calibration method", project_id="p")
    memory.add_memory(
        "calibration drift",
        "inferred",
        project_id="p",
        scope="frame",
        frame_id="f",
        evidence_refs=["cell:8"],
    )
    memory.add_memory(
        "calibration curve", project_id="p", scope="artifact", artifact_id="a"
    )
    for args in (
        {"project_id": "other"},
        {"project_id": "p", "scope": "frame", "frame_id": "other"},
        {"project_id": "p", "scope": "artifact", "artifact_id": "other"},
        {"project_id": "p", "evidence_tier": "hypothesis"},
    ):
        memory.add_memory("calibration withheld", **args)

    scope = dict(project_id="p", frame_id="f", artifact_ids=["a"])
    rows = memory.recall_items("calibration", **scope)
    assert [row["evidence_tier"] for row in rows] == [
        "stated",
        "observed",
        "observed",
        "inferred",
    ]
    assert {r["scope"] for r in rows} == {"profile", "project", "frame", "artifact"}
    assert all("withheld" not in r["body"] for r in rows)
    assert [
        r["body"] for r in memory.list_memories(scope="frame", evidence_refs=["cell:8"])
    ] == ["calibration drift"]
    now = datetime.now(timezone.utc) + timedelta(days=2, minutes=3)
    block = memory.recall_for_turn("calibration", **scope, limit=2, now=now)
    assert block.startswith("<memory_recall>") and block.endswith("</memory_recall>")
    assert "[stated]" in block and "2d ago" in block and block.count("calibration") == 2
    for chars in (0, 1, 26, 70, 100):
        block = memory.recall_for_turn("calibration", **scope, max_chars=chars)
        assert len(block) <= chars
        assert not block or (
            block.startswith("<memory_recall>") and block.endswith("</memory_recall>")
        )
    assert not memory.recall_for_turn("calibration", **scope, limit=0)


def test_lexical_match_outranks_newer_same_tier(tmp_path):
    memory = EvidenceMemory(tmp_path)
    memory.add_memory("viscosity calibration", project_id="p")
    memory.add_memory("unrelated units", project_id="p")
    assert (
        memory.recall_items("viscosity", project_id="p", limit=1)[0]["body"]
        == "viscosity calibration"
    )


def test_native_memory_grounding_and_store_supersession(tmp_path, store):
    from openai4s.tools.osd_memory import execute_memory_host

    ctx = dict(data_dir=tmp_path, store=store, project_id="p", frame_id="f")
    write = dict(
        scope="project", body="outlier from calibration", evidence_tier="inferred"
    )
    with pytest.raises(ValueError):
        execute_memory_host("osd_memory_write", write, **ctx)
    for overrides in ({"scope": "anywhere"}, {"evidence_tier": "certain"}):
        with pytest.raises(ValueError):
            execute_memory_host(
                "osd_memory_write",
                {**write, "evidence": "derived from replicates", **overrides},
                **ctx,
            )
    row = execute_memory_host(
        "osd_memory_write", {**write, "evidence_refs": ["cell:12"]}, **ctx
    )["memory"]
    assert row["evidence_refs"] == ["cell:12"]
    assert any(row["body"] in r["content"] for r in store.list_memories("p"))
    memory = EvidenceMemory(tmp_path, store=store)
    newer = memory.supersede_memory(row["id"], "validated calibration", "observed")
    assert memory.get_memory(row["id"])["superseded_by"] == str(newer["id"])
    mirrored = [r["content"] for r in store.list_memories("p")]
    assert any(newer["body"] in content for content in mirrored)
    assert all(row["body"] not in content for content in mirrored)
    assert [r["id"] for r in memory.recall_items("calibration", project_id="p")] == [
        newer["id"]
    ]


def test_prompt_memory_setting_and_query(tmp_path, store):
    from openscidesk.prompt_synthesis import build_session_context_addendum

    memory = EvidenceMemory(tmp_path)
    memory.add_memory(
        "plot residuals on log scale",
        "stated",
        project_id="p",
        scope="artifact",
        artifact_id="a",
    )
    args = dict(
        cfg=SimpleNamespace(data_dir=tmp_path),
        store=store,
        project_id="p",
        session_id="f",
        user_query="residuals",
        artifact_ids=["a"],
    )
    assert "plot residuals on log scale" in build_session_context_addendum(**args)
    store.set_setting("memory_enabled", "0")
    assert "<memory_recall>" not in build_session_context_addendum(**args)


@pytest.mark.parametrize("table", ["execution_cells", "cells"])
def test_archive_cells_and_exact_compaction(tmp_path, table):
    from openscidesk.migration.archive_search import read_archive_entry, search_archive

    text = '  [\r\n {"content": "calibration α"},\n {"content": "β"} ]\n'
    with closing(connect_knowledge_db(tmp_path)) as db, db:
        db.execute(
            "INSERT INTO osd_frames(source_origin,source_id,project_id) VALUES('fixture','f','p')"
        )
        db.execute(
            "INSERT INTO osd_compaction_archives(source_origin,source_id,frame_id,messages,summary) "
            "VALUES('fixture','entry','f',?,'résumé')",
            (text,),
        )
    code = 'print("calibration α")\n'
    with closing(sqlite3.connect(tmp_path / "openai4s.db")) as db, db:
        db.execute(
            f"CREATE TABLE {table}(cell_id TEXT, frame_id TEXT, project_id TEXT, language TEXT, code TEXT)"
        )
        db.execute(f"INSERT INTO {table} VALUES('c','f','p','python',?)", (code,))
    for kind, expected in (("compaction", text), ("cell", code)):
        (hit,) = search_archive(tmp_path, "calibration", project_id="p", kind=kind)
        assert (hit["project_id"], hit["frame_id"]) == ("p", "f")
        assert (
            search_archive(tmp_path, "calibration", project_id="other", kind=kind) == []
        )
        parts = []
        for start in range(0, len(expected), 7):
            page = read_archive_entry(
                tmp_path, hit["ref_id"], kind=kind, offset=start, limit=7
            )
            assert page["kind"] == kind and page["ref_id"] == hit["ref_id"]
            assert (
                page["source_sha256"] == hashlib.sha256(expected.encode()).hexdigest()
            )
            assert page["truncated"] == (start + 7 < len(expected))
            assert page["total_length"] == len(expected)
            parts.append(page["text"])
        assert "".join(parts) == expected


def test_output_spill_receipt_is_verifiable(tmp_path):
    from openai4s.agent.runtime import (
        OBSERVATION_SECTION_BUDGET,
        build_persisted_output_receipt,
    )

    inline = "μ" * OBSERVATION_SECTION_BUDGET
    receipt = build_persisted_output_receipt(inline, workspace=str(tmp_path))
    assert receipt == dict(
        truncated=False,
        total_length=len(inline),
        sha256=hashlib.sha256(inline.encode()).hexdigest(),
        ref=None,
        preview=inline,
        encoding="utf-8",
    )
    full = inline + "\r\nlast line\n"
    receipt = build_persisted_output_receipt(
        full, kind="stdout", workspace=str(tmp_path), preview_head=4, preview_tail=10
    )
    assert receipt["truncated"] and receipt["total_length"] == len(full)
    assert receipt["preview"].startswith("μμμμ") and receipt["preview"].endswith(
        full[-10:]
    )
    raw = (tmp_path / receipt["ref"]).read_bytes()
    assert raw == full.encode() and hashlib.sha256(raw).hexdigest() == receipt["sha256"]


@pytest.mark.parametrize(
    "module_name,tools",
    [
        (
            "osd_memory",
            {
                "MemorySearchTool": True,
                "MemoryWriteTool": False,
                "MemorySupersedeTool": False,
            },
        ),
        ("osd_archive", {"ArchiveSearchTool": True, "ArchiveReadTool": True}),
        ("osd_review", {"FreezeAnalysisPlanTool": False, "StyleLintTool": True}),
    ],
)
def test_tools_declare_effects_and_delegate(module_name, tools):
    from openai4s.tools.base import Tool

    module = importlib.import_module("openai4s.tools." + module_name)
    assert not any(isinstance(value, Tool) for value in vars(module).values())
    assert set(tools) <= set(module.__all__)
    for name, read_only in tools.items():
        cls = getattr(module, name)
        assert issubclass(cls, Tool)
        tool = cls()
        schema = tool.input_schema()
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) <= set(schema["properties"])
        assert tool.read_only is read_only and tool.requires_approval is False
        assert tool.side_effect_class == (
            "read_only" if read_only else "runtime_mutation"
        )
        assert (
            not tool.needs_network and not tool.writes_files and tool.output_limit > 0
        )
        assert tool.host_method == "osd_" + tool.name
        runtime = Mock()
        args = {
            "memory_search": {"query": "calibration"},
            "memory_write": {
                "body": "calibration",
                "evidence_tier": "observed",
                "scope": "project",
            },
            "memory_supersede": {
                "old_id": 1,
                "new_body": "new count",
                "evidence_tier": "observed",
            },
            "archive_search": {"query": "calibration"},
            "archive_read": {"ref_id": "c"},
            "style_lint": {"text": "calibration"},
            "freeze_analysis_plan": {"plan": {"endpoint": "count"}},
        }[tool.name]
        assert tool.validation_error(args) is None
        assert tool.validation_error({**args, "unknown_field": True})
        assert tool.execute(runtime, args) is runtime.invoke.return_value
        runtime.invoke.assert_called_once_with(tool.host_method, args)


def test_native_review_helpers_use_bound_scope(store):
    from openai4s.tools.osd_review import execute_review_host
    from openscidesk.review.plan_freeze import list_analysis_plans

    args = {"plan": {"endpoint": "calibrated mean", "n": 10}}
    record = execute_review_host(
        "osd_freeze_analysis_plan", args, store=store, project_id="p", frame_id="f"
    )["record"]
    assert list_analysis_plans(store, "p", "f") == [record]
    assert list_analysis_plans(store, "p", "other") == []
    lint = execute_review_host(
        "osd_style_lint", {"text": "Result\nIt is worth noting this."}
    )
    assert not lint["passed"] and lint["violations"][0]["line"] == 2


def _snapshot(frame="f", **overrides):
    return {
        "identity": {
            "root_frame_id": frame,
            "branch_id": frame,
            "turn_id": "turn",
            "execution_id": "exec",
        },
        "user_request": "Report the observed count for the calibration.",
        "candidate_answer": "The observed count was N=12.",
        "project_id": "p",
        **overrides,
    }


def test_bridge_precheck_verifies_frozen_head_and_zero_token_anchors(tmp_path, store):
    from openscidesk.review.bridge import run_osd_precheck
    from openscidesk.review.plan_freeze import freeze_analysis_plan

    store.create_project(name="Calibration", project_id="p")
    session = store.new_frame(project_id="p")
    plan = freeze_analysis_plan(store, "p", session, {"endpoint": "count"})
    result = run_osd_precheck(
        _snapshot(
            session, candidate_answer="Observed count.\nIt is worth noting N=12."
        ),
        data_dir=tmp_path,
        store=store,
        workspace=tmp_path,
    )
    assert result["gate_receipt"]["tokens_used"] == 0
    assert result["frozen_plan_hash"] == plan["plan_hash"]
    finding = next(
        row for row in result["findings"] if row["category"] == "scientific_style"
    )
    assert (
        finding["anchor"]["kind"] == "markdown_line" and finding["anchor"]["index"] == 2
    )


def test_bridge_courtesy_no_slots_and_same_model(tmp_path):
    from openscidesk.dual_slot.profiles import ModelProfile
    from openscidesk.review.bridge import run_osd_turn_review

    common = dict(
        data_dir=tmp_path,
        reviewer_fn=lambda *a, **kw: pytest.fail("unexpected inference"),
    )
    skipped = run_osd_turn_review(
        _snapshot(user_request="Thanks", candidate_answer="Welcome!"), **common
    )
    assert skipped["stop_reason"] == "casual_chat"
    l1 = run_osd_turn_review(_snapshot(), **common)
    assert (
        l1["stop_reason"] == "l1_only_no_fast_slot"
        and l1["gate_receipt"]["tokens_used"] == 0
    )
    author = ModelProfile(
        "author", "ollama_local", "http://localhost/v1", "author-model"
    )
    calls = []
    same = run_osd_turn_review(
        _snapshot(),
        data_dir=tmp_path,
        author_profile=author,
        reviewer_profile=author,
        author_tokens=2000,
        reviewer_fn=lambda profile, messages, *, max_tokens: calls.append(
            profile.id
        )
        or {"verdict": "pass", "findings": []},
    )
    # Same identity is permitted and runs as its own reviewer call.
    assert calls == ["author"]
    assert same["status"] == "verified"
    assert same["reviewer_selection"] == "explicit_same_identity"
    assert same["reviewer_same_identity"] is True


def test_bridge_automatic_single_model_runs_labelled_l2(store, monkeypatch):
    from openscidesk.dual_slot.profiles import ModelProfile, ModelSlotConfig
    from openscidesk.review import bridge

    author = ModelProfile(
        id="author",
        provider="deepseek",
        base_url="https://api.example/v1",
        model="only-model",
        api_key="test-key",
    )
    monkeypatch.setattr(bridge, "load_profiles", lambda _store: {"author": author})
    calls = []

    def audit(profile, messages, *, max_tokens):
        calls.append(profile.id)
        return {"verdict": "pass", "findings": []}

    result = bridge.run_osd_turn_review(
        _snapshot(),
        store=store,
        slots=ModelSlotConfig(
            author_profile_id="author",
            reviewer_profile_id="",
            review_mode="auto_fix",
        ),
        author_profile=author,
        author_tokens=2000,
        reviewer_fn=audit,
    )
    assert calls == ["author"]
    assert result["status"] == "verified"
    assert result["requested_reviewer_profile_id"] == ""
    assert result["effective_reviewer_profile_id"] == "author"
    assert result["reviewer_selection"] == "automatic_same_identity"
    assert result["reviewer_same_identity"] is True


def test_bridge_stale_explicit_reviewer_is_not_replaced(store, monkeypatch):
    from openscidesk.dual_slot.profiles import ModelProfile, ModelSlotConfig
    from openscidesk.review import bridge

    author = ModelProfile(
        id="author",
        provider="deepseek",
        base_url="https://api.example/v1",
        model="author-model",
        api_key="test-key",
    )
    fallback = ModelProfile(
        id="fallback",
        provider="deepseek",
        base_url="https://api.example/v1",
        model="fallback-flash",
        api_key="test-key",
        is_fast_tier=True,
    )
    monkeypatch.setattr(
        bridge, "load_profiles", lambda _store: {"fallback": fallback}
    )
    calls = []

    def audit(profile, messages, *, max_tokens):
        calls.append(profile.id)
        return {"verdict": "pass", "findings": []}

    result = bridge.run_osd_turn_review(
        _snapshot(),
        store=store,
        slots=ModelSlotConfig(
            author_profile_id="author",
            reviewer_profile_id="ghost",
            review_mode="auto_fix",
        ),
        author_profile=author,
        author_tokens=2000,
        reviewer_fn=audit,
    )
    assert calls == []
    assert result["stop_reason"] == "l1_only_no_fast_slot"
    assert result["reviewer_selection"] == "missing"
    assert result["effective_reviewer_profile_id"] is None


def test_bridge_unavailable_explicit_reviewer_is_not_called(store, monkeypatch):
    from openscidesk.dual_slot.profiles import ModelProfile, ModelSlotConfig
    from openscidesk.review import bridge

    author = ModelProfile(
        id="author",
        provider="deepseek",
        base_url="https://api.example/v1",
        model="author-model",
        api_key="test-key",
    )
    stale = ModelProfile(
        id="stale",
        provider="deepseek",
        base_url="https://api.example/v1",
        model="stale-model",
        api_key="",
    )
    monkeypatch.setattr(bridge, "load_profiles", lambda _store: {"stale": stale})
    calls = []

    def audit(profile, messages, *, max_tokens):
        calls.append(profile.id)
        return {"verdict": "pass", "findings": []}

    result = bridge.run_osd_turn_review(
        _snapshot(),
        store=store,
        slots=ModelSlotConfig(
            author_profile_id="author",
            reviewer_profile_id="stale",
            review_mode="auto_fix",
        ),
        author_profile=author,
        author_tokens=2000,
        reviewer_fn=audit,
    )
    assert calls == []
    assert result["stop_reason"] == "l1_only_no_fast_slot"
    assert result["reviewer_selection"] == "unavailable"
    assert result["effective_reviewer_profile_id"] is None


def test_bridge_spends_only_one_allowance_across_repairs(tmp_path):
    from openscidesk.dual_slot.profiles import ModelProfile
    from openscidesk.review.bridge import run_osd_turn_review

    author = ModelProfile(
        "author", "ollama_local", "http://localhost/v1", "author-model"
    )
    reviewer = ModelProfile(
        "fast", "ollama_local", "http://localhost/v1", "reviewer-model"
    )
    requests = []
    finding = dict(
        severity="high",
        category="statistics",
        claim_ref="count",
        evidence="No source provided",
        suggested_fix="Cite the table",
        anchor=dict(kind="markdown_line", index=1, target="candidate"),
    )

    def audit(_profile, messages, *, max_tokens):
        assert "private-marker" not in json.dumps(messages)
        requests.append(max_tokens)
        return {"verdict": "fail", "findings": [finding]}

    result = run_osd_turn_review(
        _snapshot(author_reasoning="private-marker"),
        data_dir=tmp_path,
        author_profile=author,
        reviewer_profile=reviewer,
        reviewer_fn=audit,
        repair_fn=lambda text, findings: text + " Revised.",
        author_tokens=2000,
    )
    assert requests and sum(requests) <= 300
    assert result["repair_rounds"] <= 2 and result["status"] != "verified"


def test_service_projects_l1_without_mutating_snapshot_and_scopes_latest(
    tmp_path, store, monkeypatch
):
    from openai4s.config import Config
    from openai4s.server import team_policy
    from openai4s.server.evidence_snapshot import freeze_evidence_snapshot
    from openai4s.server.scientific_review import ScientificReviewService
    from openscidesk import router
    from openscidesk.dual_slot.profiles import ModelSlotConfig

    monkeypatch.setenv("OPENAI4S_STAGE2_AUTO_RUN_STORAGE", "1")
    cfg = Config(data_dir=tmp_path)
    store.create_project(name="Calibration", project_id="p")
    session = store.new_frame(project_id="p")
    ModelSlotConfig(reviewer_profile_id="removed-profile").save(store)
    frozen = freeze_evidence_snapshot(_snapshot(session))
    digest = frozen["snapshot_sha256"]
    service = ScientificReviewService(
        store=store,
        config=cfg,
        chat_call=lambda *a, **kw: pytest.fail("unexpected L2 call"),
    )
    llm = SimpleNamespace(
        provider="ollama", model="local", base_url="http://localhost/v1"
    )
    result = service.evaluate(
        frozen, result_review_mode="review_only", agent_cfg=llm, reviewer_cfg=llm
    )
    assert result["snapshot"]["snapshot_sha256"] == frozen["snapshot_sha256"] == digest
    assert "osd_review" not in result["snapshot"]
    assert result["osd_review"]["stop_reason"] == "l1_only_no_fast_slot"
    # Evaluation can also be used for a repair draft. Persist the separate
    # advisory assessment explicitly before the scoped panel can read it.
    assert store.get_setting(f"osd.review.latest:{session}") is None
    store.ensure_session_branch(root_frame_id=session, branch_id=session)
    service.persist_review_result(
        **frozen["identity"], project_id="p", mode_override="review_only",
        result=result, round_index=0, gates_completion=False,
    )
    handler = SimpleNamespace(_json=Mock())
    args = (
        handler,
        "GET",
        "/osd/review/session-latest",
        {"session_id": [session]},
        cfg,
        store,
        None,
    )
    assert router.handle(*args)
    latest, status = handler._json.call_args.args
    assert status == 200 and latest["ok"] and latest["session_id"] == session
    assert {
        "status",
        "stop_reason",
        "repair_rounds",
        "reviewed_candidate_sha256",
        "frozen_plan_hash",
        "budget",
        "gate_receipt",
        "audit",
        "findings",
    } <= latest.keys()
    assert (
        latest["gate_receipt"]["tokens_used"] == 0
        and latest["stop_reason"] == "l1_only_no_fast_slot"
    )
    monkeypatch.setattr(team_policy, "may_use_session", lambda *args: False)
    assert router.handle(*args)
    assert handler._json.call_args.args[1] == 404


def test_native_archive_reads_live_store_and_isolates_projects(tmp_path, store):
    from openai4s.tools.osd_archive import execute_archive_host

    messages = [{"role": "user", "content": "Measure calibration β\n"}]
    store.create_project(project_id="p", name="Calibration")
    frame = store.new_frame(project_id="p")
    entry = store.archive_compaction(
        frame_id=frame, summary="Prior work", compacted=messages, project_id="p"
    )
    cell = store.log_cell(
        frame_id=frame,
        project_id="p",
        code="mean(calibration)",
        language="r",
        result={"stdout": "[1] 4.2\n"},
        visibility="scientific",
    )
    for kind, ref in (("compaction", entry), ("cell", cell)):
        args = {"query": "calibration", "kind": kind}
        ctx = {"data_dir": tmp_path, "project_id": "p"}
        (hit,) = execute_archive_host("osd_archive_search", args, **ctx)["results"]
        assert hit["ref_id"] == ref
        page = execute_archive_host(
            "osd_archive_read", {"kind": kind, "ref_id": ref}, **ctx
        )
        if kind == "compaction":
            assert json.loads(page["text"]) == messages
        else:
            assert "mean(calibration)" in page["text"] and "[1] 4.2" in page["text"]
        denied = execute_archive_host(
            "osd_archive_read",
            {"kind": kind, "ref_id": ref, "project_id": "p"},
            data_dir=tmp_path,
            project_id="other",
        )
        assert "error" in denied and "text" not in denied


def test_reimport_preserves_explicit_scopes_and_reference_filters(tmp_path, store):
    from openscidesk.migration.operon_importer import import_operon_sqlite

    source = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(source)) as db, db:
        db.execute(
            "CREATE TABLE memories(id INTEGER PRIMARY KEY, scope TEXT, body TEXT, "
            "subject_project_id TEXT, subject_artifact_id TEXT, subject_frame_id TEXT, "
            "evidence TEXT, evidence_refs TEXT, created_at TEXT, updated_at TEXT)"
        )
        for i, scope in enumerate(("profile", "project", "frame", "artifact"), 1):
            db.execute(
                "INSERT INTO memories VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    i,
                    scope,
                    f"{scope} calibration",
                    "p",
                    "a",
                    "f",
                    "observed",
                    '["run:7"]',
                    "2026-01-01",
                    "2026-01-01",
                ),
            )
    for _ in range(2):
        import_operon_sqlite(source, data_dir=tmp_path, store=store)
    memory = EvidenceMemory(tmp_path)
    assert len(memory.list_memories(evidence_refs=["run:7"])) == 4
    assert len(store.list_memories("operon_p")) == 4
    rows = memory.recall_items("calibration", project_id="operon_p", frame_id="f")
    assert {row["scope"] for row in rows} == {"profile", "project", "frame"}
    assert [
        row["scope"] for row in memory.recall_items("calibration", project_id="other")
    ] == ["profile"]


def test_migration_routes_grounded_supersession_and_recall(tmp_path, store):
    from openscidesk import router

    def call(method, suffix, body=None, query=None):
        handler = SimpleNamespace(_body=lambda: body or {}, _json=Mock())
        assert router.handle(
            handler,
            method,
            "/osd/migration/memories" + suffix,
            query or {},
            SimpleNamespace(data_dir=tmp_path),
            store,
            None,
        )
        return handler._json.call_args.args

    note = dict(
        body="adjusted calibration",
        project_id="p",
        scope="frame",
        frame_id="f",
        evidence_tier="inferred",
    )
    assert call("POST", "", note)[1] == 400
    old, status = call("POST", "", {**note, "evidence_refs": ["cell:8"]})
    assert status == 200
    newer, status = call(
        "POST",
        "/supersede",
        dict(
            old_id=old["memory"]["id"],
            new_body="fresh calibration",
            scope="frame",
            frame_id="f",
            evidence_refs=["cell:9"],
            evidence_tier="observed",
        ),
    )
    assert status == 200
    result, status = call(
        "GET",
        "",
        query={"scope": ["frame"], "evidence_refs": ["cell:9"], "frame_id": ["f"]},
    )
    assert status == 200 and [m["id"] for m in result["memories"]] == [
        newer["memory"]["id"]
    ]
    result, status = call(
        "POST", "/recall", dict(project_id="p", frame_id="f", query="calibration")
    )
    assert (
        status == 200
        and "fresh calibration" in result["recall"]
        and "adjusted" not in result["recall"]
    )


def test_automatic_service_calls_only_heterogeneous_slot_and_charges_once(
    tmp_path, store, monkeypatch
):
    from openai4s.config import Config
    from openai4s.server.scientific_review import (
        ScientificReviewService,
        durable_review_matches,
    )
    from openscidesk.dual_slot.profiles import ModelSlotConfig

    store.create_project(project_id="p", name="Calibration")
    session = store.new_frame(project_id="p")
    monkeypatch.setenv("OPENAI4S_STAGE2_AUTO_RUN_STORAGE", "1")
    store.ensure_session_branch(root_frame_id=session, branch_id=session)
    address = "http://localhost/v1"
    profiles = [
        {"id": model, "provider": "ollama_local", "model": model, "base_url": address}
        for model in ("author", "fast")
    ]
    store.set_setting("osd.model_profiles", json.dumps(profiles))
    ModelSlotConfig("author", "fast", "review_only").save(store=store)
    model = SimpleNamespace(provider="ollama", model="author", base_url=address)
    fast = SimpleNamespace(provider="ollama", model="fast", base_url=address)
    calls = []

    def chat(messages, cfg, *, max_tokens, **kwargs):
        assert cfg.model == "fast" and "hidden-marker" not in json.dumps(messages)
        calls.append(max_tokens)
        return {
            "content": json.dumps({"verdict": "pass", "findings": []}),
            "usage": {"output_tokens": 30},
        }

    service = ScientificReviewService(
        store=store, config=Config(data_dir=tmp_path), chat_call=chat
    )
    candidate = _snapshot(session, author_tokens=2000, author_reasoning="hidden-marker")
    result = service.evaluate(
        candidate, result_review_mode="review_only", agent_cfg=model, reviewer_cfg=fast
    )
    receipt = result["osd_review"]
    assert len(calls) == 1 and 0 < calls[0] <= 300
    assert (
        receipt["audit"]["verdict"] == "pass" and receipt["budget"]["tokens_used"] == 30
    )
    assert (
        receipt["reviewed_candidate_sha256"]
        == hashlib.sha256(candidate["candidate_answer"].encode()).hexdigest()
    )
    identity = candidate["identity"]
    persisted = service.persist_review_result(
        **identity,
        project_id="p",
        mode_override="review_only",
        result=result,
        round_index=0,
        gates_completion=True,
    )
    assert durable_review_matches(
        persisted, candidate_answer=candidate["candidate_answer"], **identity
    )
    assert not durable_review_matches(
        persisted, candidate_answer="changed after review", **identity
    )
    from openscidesk.review.bridge import latest_review

    latest = latest_review(store, session)
    assert latest["review_run_id"] == persisted["durable_review"]["review_run_id"]
    assert latest["status"] == "candidate" and len(calls) == 1
    assert latest["stop_reason"] == "awaiting_delivery"


def test_short_scientific_turn_preserves_hard_percentage(store):
    from openscidesk.dual_slot.profiles import ModelProfile
    from openscidesk.review.bridge import run_osd_turn_review

    common = dict(provider="ollama_local", base_url="http://localhost/v1")
    result = run_osd_turn_review(
        _snapshot(),
        store=store,
        author_profile=ModelProfile(id="author", model="large", **common),
        reviewer_profile=ModelProfile(id="reviewer", model="small", **common),
        author_tokens=400,
        reviewer_fn=lambda *args, **kw: pytest.fail("256 would exceed 15% of 400"),
    )
    assert result["stop_reason"] == "review_budget_below_minimum"
    assert result["budget"]["tokens_used"] == 0


def test_recheck_consumes_same_allowance_across_executions(store):
    from openscidesk.dual_slot.profiles import ModelProfile
    from openscidesk.review.bridge import run_osd_turn_review

    common = dict(provider="ollama_local", base_url="http://localhost/v1")
    kwargs = dict(
        store=store,
        author_profile=ModelProfile(id="large", model="large", **common),
        reviewer_profile=ModelProfile(id="small", model="small", **common),
        author_tokens=2000,
    )
    seen = []

    def audit(profile, messages, *, max_tokens):
        seen.append(max_tokens)
        return {"verdict": "pass", "findings": []}

    snapshot = _snapshot()
    first = run_osd_turn_review(snapshot, reviewer_fn=audit, **kwargs)
    assert first["status"] == "verified" and first["budget"]["tokens_used"] == 300
    revised = {
        **snapshot,
        "identity": {**snapshot["identity"], "execution_id": "next"},
        "candidate_answer": "The observed count was N=14.",
    }
    second = run_osd_turn_review(revised, reviewer_fn=audit, **kwargs)
    assert seen == [300] and second["stop_reason"] == "review_budget_exhausted"


def test_l1_only_distinguishes_advisory_and_broken_plan(store):
    from openscidesk.review.bridge import run_osd_turn_review
    from openscidesk.review.plan_freeze import freeze_analysis_plan

    store.create_project(project_id="p", name="Calibration")
    frame = store.new_frame(project_id="p")
    freeze_analysis_plan(store, "p", frame, {"endpoint": "mean"})
    snapshot = _snapshot(frame, candidate_answer="It is worth noting that N=12.")
    advisory = run_osd_turn_review(snapshot, store=store)
    assert advisory["stop_reason"] == "l1_only_no_fast_slot" and advisory["findings"]
    critical = run_osd_turn_review(
        {
            **snapshot,
            "identity": {**snapshot["identity"], "turn_id": "later"},
            "frozen_plan_hash": "wrong",
        },
        store=store,
    )
    assert critical["stop_reason"] == "l1_failed"
    assert any(f["category"] == "invalid_frozen_plan" for f in critical["findings"])


def test_overlapping_import_source_ids_can_each_be_read(tmp_path):
    from openscidesk.migration.archive_search import read_archive_entry, search_archive

    with closing(connect_knowledge_db(tmp_path)) as db, db:
        for origin in ("one", "two"):
            db.execute(
                "INSERT INTO osd_compaction_archives(source_origin, source_id, messages)"
                " VALUES (?, '1', ?)",
                (origin, f"calibration {origin}"),
            )
    hits = search_archive(tmp_path, "calibration", kind="compaction")
    assert len(hits) == 2
    assert {read_archive_entry(tmp_path, hit["ref_id"])["text"] for hit in hits} == {
        "calibration one",
        "calibration two",
    }


def test_precheck_merges_ledgers_and_keeps_retractions(tmp_path, store):
    from openscidesk.connectors.literature_ledger import LiteratureLedger
    from openscidesk.connectors.routes import _scope_path
    from openscidesk.review.bridge import run_osd_precheck

    store.create_project(project_id="p", name="Calibration")
    session = store.new_frame(project_id="p")
    # The session scope marks the paper retracted; the project scope has a
    # clean copy. The merge must not let the clean copy downgrade it.
    session_ledger = LiteratureLedger()
    session_ledger.add(
        {"doi": "10.1234/merge", "title": "Merged", "is_retracted": True},
        source="crossref",
    )
    session_ledger.save(_scope_path(store, session))
    project_ledger = LiteratureLedger()
    project_ledger.add(
        {"doi": "10.1234/merge", "title": "Merged", "is_retracted": False},
        source="pubmed",
    )
    project_ledger.save(_scope_path(store, "p"))
    snapshot = {
        "identity": {
            "root_frame_id": session,
            "branch_id": session,
            "turn_id": "turn",
            "execution_id": "exec",
        },
        "user_request": "Check the reference.",
        "candidate_answer": "See 10.1234/merge.",
        "project_id": "p",
    }

    result = run_osd_precheck(
        snapshot, store=store, data_dir=tmp_path, workspace=tmp_path
    )

    checks = {
        row["identifier"]: row for row in result["gate_receipt"]["citation_checks"]
    }
    assert checks["10.1234/merge"]["is_retracted"] is True
    assert checks["10.1234/merge"]["status"] == "retracted_citation"
    assert any(
        finding["category"] == "retracted_citation"
        for finding in result["findings"]
    )


def test_frozen_plan_activates_l1_before_slot_setup(tmp_path, store, monkeypatch):
    from openai4s.config import Config
    from openai4s.server.scientific_review import ScientificReviewService
    from openscidesk.review.plan_freeze import freeze_analysis_plan

    monkeypatch.setenv(
        "OPENAI4S_CODEX_AUTH_PATH", str(tmp_path / "missing-codex-auth.json")
    )
    store.create_project(project_id="p", name="Calibration")
    session = store.new_frame(project_id="p")
    plan = freeze_analysis_plan(
        store, "p", session, {"contrast": "week 4 minus week 0"}
    )
    llm = SimpleNamespace(
        provider="ollama", model="local", base_url="http://localhost/v1"
    )
    result = ScientificReviewService(
        store=store, config=Config(data_dir=tmp_path)
    ).evaluate(
        _snapshot(session),
        result_review_mode="review_only",
        agent_cfg=llm,
        reviewer_cfg=llm,
    )
    assert result["osd_review"]["frozen_plan_hash"] == plan["plan_hash"]
    # The single runtime model is now an eligible, separate L2 reviewer. No
    # author tokens were supplied, so the preserved minimum-budget cutoff stops
    # the call honestly instead of reporting the old "no slot" state.
    assert result["osd_review"]["stop_reason"] == "review_budget_below_minimum"
    assert result["osd_review"]["reviewer_selection"] == "automatic_same_identity"


def _plan_transport(output_tokens):
    def post_sse(url, payload, headers, timeout, on_event):
        post_sse.calls.append((url, payload, headers))
        on_event(
            {
                "type": "response.output_text.delta",
                "delta": '{"verdict":"pass","findings":[]}',
            }
        )
        on_event(
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [],
                    "usage": {
                        "input_tokens": 500,
                        "output_tokens": output_tokens,
                        "total_tokens": 500 + output_tokens,
                    },
                },
            }
        )

    post_sse.calls = []
    return post_sse


def _plan_bridge_case(tmp_path, monkeypatch, output_tokens):
    from openai4s import llm
    from openai4s.llm import chatgpt_plan
    from openscidesk import chatgpt_plan_auth
    from openscidesk.dual_slot.profiles import ModelProfile, ModelSlotConfig
    from openscidesk.review import bridge

    monkeypatch.setattr(chatgpt_plan_auth, "plan_access_token", lambda _: "test-app-token")
    monkeypatch.setattr(chatgpt_plan, "plan_catalog", lambda _: (("test-plan-model", "Test Plan Model"),))
    transport = _plan_transport(output_tokens)
    monkeypatch.setattr(llm.transport, "post_sse", transport)
    author = ModelProfile(
        id="author",
        provider="deepseek",
        base_url="https://api.example/v1",
        model="author-model",
        api_key="test-key",
    )
    reviewer = ModelProfile(
        id="plan",
        provider="chatgpt_plan",
        base_url="https://api.openai.com/v1",
        model="test-plan-model",
        protocol="chatgpt_plan",
        data_dir=tmp_path,
        plan_state="ready",
    )
    monkeypatch.setattr(bridge, "load_profiles", lambda _store: {"plan": reviewer})
    result = bridge.run_osd_turn_review(
        _snapshot(),
        data_dir=tmp_path,
        slots=ModelSlotConfig(
            author_profile_id="author",
            reviewer_profile_id="",
            review_mode="auto_fix",
        ),
        author_profile=author,
        author_tokens=2000,
    )
    return result, transport


def test_bridge_plan_reviewer_uses_responses_transport(tmp_path, monkeypatch):
    result, transport = _plan_bridge_case(tmp_path, monkeypatch, 90)

    assert result["status"] == "verified"
    assert result["reviewer_selection"] == "automatic"
    assert result["effective_reviewer_profile_id"] == "plan"
    assert result["budget"]["tokens_used"] == 90
    (url, payload, headers), = transport.calls
    assert url == "https://api.openai.com/v1/responses"
    assert "max_output_tokens" not in payload
    assert headers["Authorization"] == "Bearer test-app-token"


def test_bridge_plan_overrun_reports_actual_spend(tmp_path, monkeypatch):
    result, _transport = _plan_bridge_case(tmp_path, monkeypatch, 500)

    assert result["status"] == "unavailable"
    assert result["stop_reason"] == "reviewer_budget_overrun"
    assert result["budget"]["max_tokens"] == 300
    # Honest accounting: the actual measured spend, even above the cap.
    assert result["budget"]["tokens_used"] == 500


def test_short_turn_min_tokens_enables_l2_with_evidence_bundle(tmp_path):
    import json as _json
    from openscidesk.dual_slot.profiles import ModelProfile, ModelSlotConfig
    from openscidesk.review.bridge import run_osd_turn_review

    author = ModelProfile(
        id="author",
        provider="openai",
        base_url="https://api.example/v1",
        model="gpt-6.2-sol",
        api_key="test-key",
    )
    reviewer = ModelProfile(
        id="reviewer",
        provider="deepseek",
        base_url="https://review.example/v1",
        model="deepseek-v4.1-flash",
        is_fast_tier=True,
        api_key="test-key",
    )
    seen_payloads = []

    def reviewer_fn(_profile, messages, *, max_tokens):
        seen_payloads.append((max_tokens, _json.loads(messages[1]["content"])))
        return {
            "content": _json.dumps({"verdict": "pass", "findings": []}),
            "usage": {"output_tokens": 18},
        }

    (tmp_path / "stats.csv").write_text("value\n2\n4\n", encoding="utf-8")
    result = run_osd_turn_review(
        {
            "identity": {"root_frame_id": "s1", "branch_id": "s1", "turn_id": "t1"},
            "user_request": "Check stats.csv",
            "candidate_answer": "Mean is 3.0 across N=2 rows in stats.csv.",
            "artifacts": [{"filename": "stats.csv"}],
            "cells": [{"cell_id": "c1", "language": "python", "stdout": "mean=3.0 n=2"}],
            "adapters": [
                {
                    "artifact_id": "a1",
                    "version_id": "v1",
                    "adapter": "table",
                    "complete": True,
                    "summary": {"row_count": 2},
                }
            ],
        },
        author_tokens=400,
        slots=ModelSlotConfig(
            author_profile_id="author",
            reviewer_profile_id="reviewer",
            review_mode="auto_fix",
            short_turn_min_tokens=384,
        ),
        author_profile=author,
        reviewer_profile=reviewer,
        reviewer_fn=reviewer_fn,
        workspace=tmp_path,
    )
    assert result["status"] == "verified"
    assert result["budget"]["max_tokens"] == 384
    assert len(seen_payloads) == 1
    assert seen_payloads[0][0] >= 240
    bundle = seen_payloads[0][1]["evidence_bundle"]
    assert bundle["cells"][0]["stdout"] == "mean=3.0 n=2"
    assert bundle["adapters"][0]["summary"]["row_count"] == 2
