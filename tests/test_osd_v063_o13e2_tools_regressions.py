"""Regression tests for OpenSciDesk v0.6.3 Branch 7F (O13e-2 domain tools)."""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s import execution_principal
from openai4s.config import Config
from openai4s.host.files import WorkspaceFileService
from openai4s.store import get_store
from openai4s.tools.contexts import ControlToolContext
from openai4s.tools.delegation import DelegateTaskTool, StopChildTool
from openai4s.tools.env_create import EnvCreateTool
from openai4s.tools.env_use import EnvUseTool
from openai4s.tools.osd_review import FreezeAnalysisPlanTool, StyleLintTool
from openai4s.tools.osd_science_suite import (
    ArtifactSchemaDiffTool,
    BioNemoInferTool,
    HandoffExportTool,
    ManagePackagesTool,
    ManageSpecialistTool,
    StatSanityTool,
    SwitchSpecialistTool,
    TableInspectTool,
    UpdateWritingProfileTool,
    _nim_outputs,
    execute_science_suite_host,
)
from openai4s.tools.registry import execute_tool_call, format_tool_result, get_tool
from openai4s.tools.remote_compute import (
    CancelRemoteComputeJobTool,
    CloseRemoteComputeTool,
    GetRemoteComputeJobResultTool,
    RemoteComputeStatusTool,
    SubmitRemoteComputeJobTool,
)
from openai4s.tools.science import ScienceSearchTool
from openai4s.tools.session import CreateCheckpointTool, ForkSessionTool


# ---------------------------------------------------------------------------
# P1-1: Shared result renderer preserves structured fields (metadata first)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "result", "expected_tokens"),
    [
        (
            StyleLintTool(),
            {
                "ok": True,
                "passed": False,
                "violations": [{"rule": "template_phrase", "span": "crucial role"}],
            },
            ["passed", "false", "violations", "template_phrase"],
        ),
        (
            GetRemoteComputeJobResultTool(),
            {
                "status": "failed",
                "exit_code": 137,
                "stderr_tail": "oom killed",
                "output_files": ["metrics.csv"],
                "hint": "do not resubmit",
            },
            ["exit_code=137", "failed", "oom killed", "metrics.csv", "do not resubmit"],
        ),
        (
            CreateCheckpointTool(),
            {"ok": True, "checkpoint_id": "ckpt-001"},
            ["checkpoint_id", "ckpt-001"],
        ),
        (
            ForkSessionTool(),
            {"ok": True, "fork_frame_id": "frame-fork-9"},
            ["fork_frame_id", "frame-fork-9"],
        ),
        (
            ManageSpecialistTool(),
            {
                "ok": True,
                "active_specialist": "REVIEWER",
                "specialists": [{"name": "REVIEWER", "builtin": True, "enabled": True}],
            },
            ["active_specialist", "REVIEWER", "specialists"],
        ),
        (
            ManagePackagesTool(),
            {"ok": True, "packages": ["scanpy", "anndata"], "mode": "hot"},
            ["packages", "scanpy", "anndata", "hot"],
        ),
        (
            FreezeAnalysisPlanTool(),
            {"ok": True, "record": {"plan_id": "plan-7", "sha256": "abc123"}},
            ["plan_id", "plan-7", "abc123"],
        ),
        (
            SwitchSpecialistTool(),
            {
                "ok": True,
                "active_specialist": "SCIENTIST",
                "description": "Primary investigator",
                "kernel_preserved": True,
            },
            ["active_specialist", "SCIENTIST", "kernel_preserved"],
        ),
        (
            EnvUseTool(),
            {
                "ok": True,
                "env": {"name": "bio"},
                "note": "put your imports in a new cell",
            },
            ["bio", "put your imports in a new cell"],
        ),
        (
            DelegateTaskTool(),
            {
                "output": "partial summary",
                "task_status": "partial",
                "missing_artifacts": ["figure1.png"],
            },
            ["partial summary", "task_status", "partial", "missing_artifacts", "figure1.png"],
        ),
    ],
)
def test_p1_1_result_renderer_preserves_structured_fields(tool, result, expected_tokens):
    rendered = format_tool_result(tool, result)
    for token in expected_tokens:
        assert token in rendered, f"missing {token!r} in:\n{rendered}"


def test_p1_1_sole_ok_key_stays_concise_and_metadata_precedes_bulky_output():
    assert format_tool_result(CreateCheckpointTool(), {"ok": True}) == (
        "[Tool: create_checkpoint]\nok=True"
    )
    rendered = format_tool_result(
        DelegateTaskTool(),
        {
            "output": "x" * 25_000,
            "task_status": "partial",
            "missing_artifacts": ["table.csv"],
        },
    )
    assert "task_status" in rendered
    assert "missing_artifacts" in rendered
    assert "table.csv" in rendered
    assert rendered.index("task_status") < rendered.index("[output]")


def test_p1_1_preserves_truncation_notes_from_o13e1():
    rendered = format_tool_result(
        get_tool("content_search"),
        {
            "matches": [{"file": "a.txt", "line": 1, "text": "hit"}],
            "truncated": True,
            "scan_truncated": True,
            "files_skipped": 2,
        },
    )
    assert "truncated=true" in rendered
    assert "scan_truncated=true" in rendered
    assert "files_skipped=2" in rendered


# ---------------------------------------------------------------------------
# P1-2: Structured failures count as failed tool calls
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tool_cls",
    [
        SubmitRemoteComputeJobTool,
        RemoteComputeStatusTool,
        GetRemoteComputeJobResultTool,
        CancelRemoteComputeJobTool,
        CloseRemoteComputeTool,
    ],
)
def test_p1_2_remote_compute_declared_failure_recognizes_structured_errors(tool_cls):
    tool = tool_cls()
    payload = {
        "error": "remote submit timed out",
        "error_kind": "transient",
        "indeterminate": True,
    }
    reason = tool.declared_failure(payload)
    assert reason is not None
    assert "remote submit timed out" in reason
    assert "transient" in reason
    assert "indeterminate" in reason

    rendered = format_tool_result(tool, payload)
    assert "error_kind" in rendered
    assert "indeterminate" in rendered
    assert "true" in rendered.lower()

    obs, ok = execute_tool_call(lambda _m, _a: payload, {"name": tool.name, "arguments": _sample_args(tool.name)})
    assert ok is False
    assert "indeterminate" in obs


def _sample_args(tool_name: str) -> dict:
    if tool_name == "compute_submit":
        return {"provider": "ssh:lab", "command": "echo hi", "intent": "smoke"}
    if tool_name == "compute_status":
        return {}
    if tool_name in {"compute_result", "compute_cancel"}:
        return {"provider": "ssh:lab", "job_id": "job-1"}
    if tool_name == "compute_close":
        return {"provider": "ssh:lab", "job_ids": ["job-1"]}
    return {}


def test_p1_2_env_create_declared_failure_for_ok_false_and_switch_error():
    tool = EnvCreateTool()
    failed = {"ok": False, "failed": [{"name": "scipy", "error": "solver conflict"}]}
    reason = tool.declared_failure(failed)
    assert reason is not None and "scipy" in reason
    rendered = format_tool_result(tool, failed)
    assert "failed" in rendered and "solver conflict" in rendered

    switch_failed = {
        "ok": True,
        "name": "bio_env",
        "isolated": True,
        "switch_error": "kernel busy",
    }
    assert "kernel busy" in (tool.declared_failure(switch_failed) or "")


# ---------------------------------------------------------------------------
# P1-3 & P2-2: env_create derives session/env from ControlToolContext and
# surfaces switch refusal
# ---------------------------------------------------------------------------


def test_p1_3_and_p2_2_env_create_uses_control_context_and_reports_switch_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    captured: list[dict] = []

    def fake_install(packages, **kwargs):
        captured.append({"packages": packages, **kwargs})
        return {
            "ok": True,
            "isolated": True,
            "name": kwargs["name"] or f"task-{kwargs['session_id']}",
            "installed": list(packages),
        }

    monkeypatch.setattr("openscidesk.conda_isolation.install_isolated", fake_install)

    def make_ctx(frame_id: str, env_bin: str, on_switch):
        ws = WorkspaceFileService(
            data_dir=tmp_path / "data",
            frame_id=lambda: frame_id,
            workspace=lambda: tmp_path / frame_id,
        )
        return ControlToolContext(
            ws,
            get_active_env_bin=lambda: env_bin,
            get_active_r_env=lambda: None,
            set_active_r_env=lambda _v: None,
            get_on_env_switch=lambda: on_switch,
        )

    switched: list[str] = []
    ctx_a = make_ctx("sess-aaaa1111", "/conda/envs/cell_a/bin", switched.append)
    ctx_b = make_ctx("sess-bbbb2222", "/conda/envs/cell_b/bin", switched.append)
    EnvCreateTool().execute(ctx_a, {"packages": ["numpy"]})
    EnvCreateTool().execute(ctx_b, {"packages": ["numpy"]})
    assert captured[0]["session_id"] == "sess-aaaa1111"
    assert captured[0]["current_env"] == "cell_a"
    assert captured[1]["session_id"] == "sess-bbbb2222"
    assert captured[1]["current_env"] == "cell_b"

    def refuse(_env: str):
        raise RuntimeError("kernel restart refused")

    ctx_refuse = make_ctx("sess-cccc3333", "/conda/envs/cell_c/bin", refuse)
    result = EnvCreateTool().execute(ctx_refuse, {"name": "new_env", "packages": ["numpy"]})
    assert result["switch_error"] == "kernel restart refused"
    assert EnvCreateTool().declared_failure(result) is not None


# ---------------------------------------------------------------------------
# P1-4: handoff_export packages artifacts stored in cfg.artifacts_dir
# ---------------------------------------------------------------------------


def test_p1_4_handoff_export_accepts_artifacts_dir_snapshot(tmp_path: Path):
    cfg = Config(host="127.0.0.1", port=0, data_dir=tmp_path / "data")
    store = get_store(cfg.db_path)
    project = store.create_project(name="Export Project")
    pid = project["project_id"]
    fid = store.new_frame(project_id=pid, kind="session", name="Export Session")
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    src = ws / "results.csv"
    src.write_text("gene,val\nTP53,1.2\n", encoding="utf-8")

    # Simulate save_artifact placing snapshot under cfg.artifacts_dir.
    cfg.artifacts_dir.mkdir(parents=True, exist_ok=True)
    snap = cfg.artifacts_dir / "v-abc123__results.csv"
    snap.write_bytes(src.read_bytes())
    store.save_artifact(
        filename="results.csv",
        path=str(snap),
        content_type="text/csv",
        size_bytes=snap.stat().st_size,
        checksum=None,
        project_id=pid,
        frame_id=fid,
        root_frame_id=fid,
        producing_cell_id=None,
    )

    ctx = {
        "store": store,
        "cfg": cfg,
        "frame_id": fid,
        "project_id": pid,
        "workspace": ws,
        "is_admin": True,
    }
    res = execute_science_suite_host(
        HandoffExportTool.host_method,
        {"include": {"artifacts": True, "notebook": False}},
        runtime_context=ctx,
    )
    assert "error" not in res, res
    zip_path = ws / res["path"]
    assert zip_path.is_file()
    with zipfile.ZipFile(zip_path) as zf:
        assert any(name.endswith("results.csv") for name in zf.namelist())


# ---------------------------------------------------------------------------
# P1-5: Team-mode admin principal is honored (and absent principal fails closed)
# ---------------------------------------------------------------------------


def test_p1_5_team_admin_principal_honored_and_absent_fails_closed(tmp_path: Path):
    cfg = Config(host="127.0.0.1", port=0, data_dir=tmp_path / "data", team_mode=True)
    store = get_store(cfg.db_path)
    fid = store.new_frame(project_id="default", kind="session")
    ws = tmp_path / "ws"
    ws.mkdir()
    ctx = {
        "store": store,
        "cfg": cfg,
        "frame_id": fid,
        "project_id": "default",
        "workspace": ws,
        "is_admin": False,  # Mirrors host_dispatch default in team mode.
    }

    # No principal bound -> fails closed.
    denied = execute_science_suite_host("bionemo_catalog", {}, runtime_context=ctx)
    assert "error" in denied and "administrator" in denied["error"]

    # Non-admin member principal -> still refused.
    member = execution_principal.Principal(
        user_id="u-mem", username="member", role="member", kind="user"
    )
    with execution_principal.scope(member):
        denied_member = execute_science_suite_host(
            "manage_specialist",
            {"op": "create", "name": "TEAM_SPEC", "system_prompt": "Be rigorous."},
            runtime_context=ctx,
        )
        assert "error" in denied_member and "administrator" in denied_member["error"]

    # Admin principal -> allowed even when legacy context["is_admin"] is False.
    admin = execution_principal.Principal(
        user_id="u-adm", username="admin", role="admin", kind="user"
    )
    with execution_principal.scope(admin):
        cat = execute_science_suite_host("bionemo_catalog", {}, runtime_context=ctx)
        assert "models" in cat
        created = execute_science_suite_host(
            "manage_specialist",
            {"op": "create", "name": "TEAM_SPEC", "system_prompt": "Be rigorous."},
            runtime_context=ctx,
        )
        assert created.get("ok") is True
        wp = execute_science_suite_host(
            "update_writing_profile",
            {"default_tone": "academic"},
            runtime_context=ctx,
        )
        assert wp.get("ok") is True


# ---------------------------------------------------------------------------
# P1-6: Approval targets include distinguishing arguments
# ---------------------------------------------------------------------------


def test_p1_6_permission_targets_distinguish_operations_and_options():
    env_tool = EnvCreateTool()
    plain = env_tool.permission_target({"packages": ["numpy"]})
    with_channel = env_tool.permission_target(
        {"packages": ["numpy"], "channels": ["untrusted-ch"]}
    )
    with_pip = env_tool.permission_target({"packages": ["numpy"], "use_pip": True})
    with_name = env_tool.permission_target({"name": "custom_env", "packages": ["numpy"]})
    assert len({plain, with_channel, with_pip, with_name}) == 4

    spec_tool = ManageSpecialistTool()
    assert spec_tool.permission_target({"op": "create", "name": "A"}) == "create A"
    assert spec_tool.permission_target({"op": "delete", "name": "B"}) == "delete B"

    pkg_tool = ManagePackagesTool()
    assert pkg_tool.permission_target(
        {"op": "install", "mode": "hot", "language": "python", "packages": ["numpy"]}
    ) != pkg_tool.permission_target(
        {"op": "install", "mode": "isolated", "language": "python", "packages": ["scipy"]}
    )
    assert pkg_tool.permission_target(
        {"op": "list", "language": "python"}
    ) != pkg_tool.permission_target(
        {"op": "install", "language": "python", "packages": ["numpy"]}
    )

    assert SwitchSpecialistTool.permission_target({"name": "REVIEWER"}) == "REVIEWER"
    assert UpdateWritingProfileTool.permission_target({"default_tone": "formal"}) == "formal"


# ---------------------------------------------------------------------------
# P2-1: env_use updates active_r_env only after switch hook succeeds
# ---------------------------------------------------------------------------


def test_p2_1_env_use_does_not_mutate_active_r_env_when_switch_refused(monkeypatch):
    fake_env = SimpleNamespace(
        name="r_bio",
        language="r",
        interpreter=None,
        rscript="/usr/bin/Rscript",
        description=lambda: "R env",
        notable=lambda: [],
    )
    monkeypatch.setattr("openai4s.kernel.environments.get_environment", lambda _n: fake_env)

    def refuse(_name: str):
        raise RuntimeError("busy")

    runtime = SimpleNamespace(active_r_env="r_orig", on_env_switch=refuse)
    res = EnvUseTool().execute(runtime, {"name": "r_bio"})
    assert "error" in res and "refused" in res["error"]
    assert runtime.active_r_env == "r_orig"

    runtime_ok = SimpleNamespace(active_r_env="r_orig", on_env_switch=lambda _n: None)
    ok_res = EnvUseTool().execute(runtime_ok, {"name": "r_bio"})
    assert ok_res["ok"] is True
    assert runtime_ok.active_r_env == "r_bio"


# ---------------------------------------------------------------------------
# P2-3: stop_child accepts both str and dict
# ---------------------------------------------------------------------------


def test_p2_3_stop_child_accepts_str_or_dict():
    calls: list[tuple[str, tuple]] = []
    runtime = SimpleNamespace(invoke=lambda m, *a: calls.append((m, a)) or {"ok": True})
    StopChildTool().execute(runtime, "child-str-1")
    StopChildTool().execute(runtime, {"child_id": "child-dict-2"})
    assert calls == [
        ("stop_child", ("child-str-1",)),
        ("stop_child", ("child-dict-2",)),
    ]


# ---------------------------------------------------------------------------
# P2-4: science_search rejects unsupported cursors and filters on non-delegated DBs
# ---------------------------------------------------------------------------


def test_p2_4_non_delegated_science_search_rejects_unsupported_cursor_and_filters():
    tool = ScienceSearchTool()
    runtime = SimpleNamespace(store=None, stage10_enabled=lambda: False)

    bad_cursor = tool.execute(
        runtime,
        {"database": "crossref", "query": "cancer", "cursor": "page-2"},
    )
    assert "error" in bad_cursor and "cursor" in bad_cursor["error"]

    bad_filter = tool.execute(
        runtime,
        {"database": "crossref", "query": "cancer", "filters": {"year_from": 2020}},
    )
    assert "error" in bad_filter and "year_from" in bad_filter["error"]


# ---------------------------------------------------------------------------
# P2-5: Disabled specialists cannot be switched to / activated and list accurately
# ---------------------------------------------------------------------------


def test_p2_5_disabled_specialists_enforced_in_list_switch_and_activate(tmp_path: Path):
    cfg = Config(host="127.0.0.1", port=0, data_dir=tmp_path / "data")
    store = get_store(cfg.db_path)
    pid = store.create_project(name="Spec Disable Proj")["project_id"]
    fid = store.new_frame(project_id=pid, kind="session")
    ctx = {
        "store": store,
        "cfg": cfg,
        "frame_id": fid,
        "project_id": pid,
        "workspace": tmp_path,
        "is_admin": True,
    }

    # Disable built-in REVIEWER using the capability state service.
    store.specialist_profiles(project_id=pid, session_id=fid).capabilities.set_enabled(
        "specialist", "REVIEWER", False
    )
    listed = execute_science_suite_host("manage_specialist", {"op": "list"}, runtime_context=ctx)
    reviewer_row = next(r for r in listed["specialists"] if r["name"] == "REVIEWER")
    assert reviewer_row["enabled"] is False

    switched = execute_science_suite_host(
        "switch_specialist", {"name": "REVIEWER"}, runtime_context=ctx
    )
    assert "error" in switched and "disabled" in switched["error"]

    # Create a custom specialist, disable it, then try to activate via update.
    execute_science_suite_host(
        "manage_specialist",
        {"op": "create", "name": "CUSTOM_DIS", "system_prompt": "Keep clean."},
        runtime_context=ctx,
    )
    store.specialist_profiles(project_id=pid, session_id=fid).capabilities.set_enabled(
        "specialist", "CUSTOM_DIS", False
    )
    bad_activate = execute_science_suite_host(
        "manage_specialist",
        {"op": "update", "name": "CUSTOM_DIS", "activate": True},
        runtime_context=ctx,
    )
    assert "error" in bad_activate and "disabled" in bad_activate["error"]


# ---------------------------------------------------------------------------
# P2-6: stat_sanity auto mode isolates per-check ValueError into not_assessable
# ---------------------------------------------------------------------------


def test_p2_6_stat_sanity_auto_isolates_check_value_errors(monkeypatch):
    import openai4s.tools.osd_science_suite as suite

    monkeypatch.setattr(suite, "_json_table", lambda _rows: object())

    def fake_check(kind, _table, _spec):
        if kind == "survival":
            raise ValueError("event indicator must be binary")
        if kind == "multiple_testing":
            return True, [{"check_type": kind, "message": "unadjusted"}]
        return False, []

    monkeypatch.setattr(suite, "_check_stat", fake_check)
    res = StatSanityTool.run_host({}, {"check_type": "auto", "spec": {}})
    assert "multiple_testing" in res["assessed"]
    assert "survival" in res["not_assessable"]
    assert res["not_assessable_reasons"]["survival"] == "event indicator must be binary"
    assert len(res["findings"]) == 1


# ---------------------------------------------------------------------------
# P2-7: artifact_schema_diff sorts mixed int/str column names
# ---------------------------------------------------------------------------


def test_p2_7_artifact_schema_diff_sorts_mixed_column_types(tmp_path: Path, monkeypatch):
    pytest.importorskip("pandas")
    import pandas as pd

    import openai4s.tools.osd_science_suite as suite

    left_df = pd.DataFrame({2019: [1, 2], "gene": ["A", "B"]})
    right_df = pd.DataFrame({2019: [1, 3], 2020: [4, 5], "gene": ["A", "C"]})
    dfs = iter([left_df, right_df])
    monkeypatch.setattr(suite, "_dataframe", lambda _p: next(dfs))

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.csv").write_text("x\n1\n", encoding="utf-8")
    (ws / "b.csv").write_text("x\n2\n", encoding="utf-8")
    ctx = {"workspace": ws, "frame_id": "f1"}
    diff = ArtifactSchemaDiffTool.run_host(ctx, {"left": "a.csv", "right": "b.csv"})
    assert diff["added_columns"] == [2020]
    assert diff["removed_columns"] == []
    assert diff["row_counts"] == {"left": 2, "right": 2}


# ---------------------------------------------------------------------------
# P2-8: BioNeMo _nim_outputs resolves temp directory before is_relative_to
# ---------------------------------------------------------------------------


def test_p2_8_nim_outputs_accepts_symlinked_temp_dir(tmp_path: Path, monkeypatch):
    import openai4s.tools.osd_science_suite as suite

    real_dir = tmp_path / "real_tmp"
    real_dir.mkdir()
    link_dir = tmp_path / "link_tmp"
    os.symlink(real_dir, link_dir)
    out = real_dir / "pred.pdb"
    out.write_text("ATOM\n", encoding="utf-8")

    published: list[tuple[str, Path]] = []
    monkeypatch.setattr(suite, "_publish", lambda _ctx, rel, src: published.append((rel, src)))

    res = _nim_outputs({}, link_dir, {"status": "completed", "artifacts": [{"path": "pred.pdb"}]})
    assert res["status"] == "completed"
    assert len(published) == 1
    assert published[0][0] == "pred.pdb"


# ---------------------------------------------------------------------------
# P2-9: table_inspect fits rows to budget and returns accurate next_offset
# ---------------------------------------------------------------------------


def test_p2_9_table_inspect_fits_rows_within_budget_with_next_offset(tmp_path: Path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "big.csv").write_text("id,val\n1,a\n", encoding="utf-8")

    big_rows = [[f"row-{i:04d}"] + [f"cell-{i}-{j}-" + ("x" * 10) for j in range(10)] for i in range(500)]
    fake_page = {
        "columns": [f"c{j}" for j in range(11)],
        "rows": big_rows,
        "offset": 10,
        "limit": 500,
        "row_count": 500,
        "truncated": False,
    }
    monkeypatch.setattr("openscidesk.preview.tabular.inspect_table", lambda _p, **_kw: fake_page)

    result = TableInspectTool.run_host({"workspace": ws, "frame_id": "f1"}, {"path": "big.csv", "offset": 10, "limit": 500})
    rendered = format_tool_result(TableInspectTool(), result)
    assert len(rendered) <= TableInspectTool().output_limit
    assert result["truncated"] is True
    assert result["limit"] == len(result["rows"])
    assert 0 < len(result["rows"]) < 500
    assert result["next_offset"] == 10 + len(result["rows"])
    assert "… [truncated]" not in rendered
    body = rendered.split("\n", 1)[1]
    assert body.startswith("[meta: truncated=true]\n")
    parsed = json.loads(body.split("\n", 1)[1])
    assert parsed["next_offset"] == result["next_offset"]
