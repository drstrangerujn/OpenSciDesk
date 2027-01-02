"""Regression tests for Stage 1 (Playbook 04) backend P1/P2 fixes & /v2 artifact routes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from openscidesk import v1_app
from openscidesk.api.app import create_app
from openscidesk.api.cell_exec import _RunCellHost
from openscidesk.api.routes.artifacts import persist_project_artifact
from openscidesk.api.security import ApiHttpError, SecurityConfig
from openscidesk.api.tools import _CURRENT_TOOL_CTX, ToolRegistry, ToolRunContext
from openscidesk.connectors import routes as connector_routes
from openscidesk.control.ledger import finish_run, now_ms, record_run_start
from openscidesk.runtime.compute import ComputePathError, _validate_fetch_relpath
from openscidesk.store import StoreDB

BASE_URL = "http://127.0.0.1:8765"


def _sec() -> SecurityConfig:
    return SecurityConfig(
        auth_token="test-opt04-token-0123456789abcdef",
        launch_token="test-opt04-launch-0123456789abcdef",
        server_port=8765,
    )


def _hdr(sec: SecurityConfig, *, mutate: bool = False) -> dict[str, str]:
    h = {"Authorization": f"Bearer {sec.auth_token}", "Origin": BASE_URL}
    if mutate:
        h["X-OSD"] = "1"
    return h


def _make_project_and_session(store: StoreDB, ws: Path) -> tuple[str, str]:
    ts = now_ms()
    pid, sid = "p_opt04", "s_opt04"
    with store.tx() as db:
        db.execute(
            "INSERT INTO project (id, name, root_path, created_at) VALUES (?, ?, ?, ?)",
            (pid, "Opt04", str(ws), ts),
        )
        db.execute(
            "INSERT INTO session (id, project_id, title, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (sid, pid, "Chat", ts, ts),
        )
    return pid, sid


def test_bug015_cell_host_load_rejects_deleted_and_sensitive_artifacts(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    store = StoreDB(tmp_path / "openscidesk.db")
    try:
        pid, sid = _make_project_and_session(store, ws)
        app = create_app(store, security=_sec())
        ctx = app.state.ctx
        bridge = _RunCellHost(
            ctx,
            project_id=pid,
            project_root=str(ws),
            session_id=sid,
        )
        # Soft-deleted artifact must NOT be loaded back to workspace.
        art = persist_project_artifact(
            ctx,
            project_id=pid,
            rel_path="report.txt",
            raw=b"secret-deleted",
            kind="document",
        )
        with store.tx() as db:
            db.execute("UPDATE artifact SET deleted_at = ? WHERE id = ?", (now_ms(), art["id"]))
        with pytest.raises(FileNotFoundError):
            asyncio.run(bridge.call("r_test", "load", {"ref": art["id"]}))
        assert not (ws / "report.txt").exists()

        # Sensitive path injected directly in DB row must be blocked on load.
        ts = now_ms()
        sha = store.put_blob(b"SECRET=1", created_at=ts)
        with store.tx() as db:
            db.execute(
                "INSERT INTO artifact (id, project_id, path, kind, title, pinned, created_at) VALUES (?, ?, ?, ?, ?, 0, ?)",
                ("ar_env", pid, ".env", "other", ".env", ts),
            )
            db.execute(
                "INSERT INTO artifact_version (id, artifact_id, version_no, sha256, mime, meta, created_at) VALUES (?, ?, 1, ?, 'text/plain', '{}', ?)",
                ("av_env", "ar_env", sha, ts),
            )
        with pytest.raises(ApiHttpError) as exc_info:
            asyncio.run(bridge.call("r_test", "load", {"ref": "ar_env"}))
        assert exc_info.value.code == "sensitive_path_blocked"
        assert not (ws / ".env").exists()

        # Existing symlink destination must not be overwritten (checked when row exists and dest is symlink).
        safe_art = persist_project_artifact(
            ctx,
            project_id=pid,
            rel_path="linked.txt",
            raw=b"payload",
            kind="document",
        )
        outside = tmp_path / "outside.txt"
        outside.write_text("orig", encoding="utf-8")
        (ws / "linked.txt").symlink_to(outside)
        with pytest.raises((ApiHttpError, PermissionError)):
            asyncio.run(bridge.call("r_test", "load", {"ref": safe_art["id"]}))
        assert outside.read_text(encoding="utf-8") == "orig"
    finally:
        store.close()


def test_bug016_persist_project_artifact_blocks_sensitive_paths(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    store = StoreDB(tmp_path / "openscidesk.db")
    try:
        pid, _sid = _make_project_and_session(store, ws)
        app = create_app(store, security=_sec())
        ctx = app.state.ctx
        for bad_path in (".env", ".env.local", ".ssh/id_rsa", "credentials.json"):
            with pytest.raises(ApiHttpError) as exc_info:
                persist_project_artifact(
                    ctx,
                    project_id=pid,
                    rel_path=bad_path,
                    raw=b"bad",
                )
            assert exc_info.value.code == "sensitive_path_blocked"
    finally:
        store.close()


def test_bug017_local_grep_fallback_blocks_symlinks_and_bad_regex(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "notes.txt").write_text("alpha needle\n", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("needle outside\n", encoding="utf-8")
    (ws / "escape.txt").symlink_to(outside)
    (ws / ".env").write_text("API_KEY=needle\n", encoding="utf-8")

    store = StoreDB(tmp_path / "openscidesk.db")
    try:
        pid, sid = _make_project_and_session(store, ws)
        app = create_app(store, security=_sec(), host=None)
        ctx = app.state.ctx
        ctx.get_host_for_root = lambda _root: None  # type: ignore[method-assign]
        tools = ToolRegistry(lambda: ctx)
        tctx = ToolRunContext(session_id=sid, project_id=pid, root_path=str(ws))
        tok = _CURRENT_TOOL_CTX.set(tctx)
        try:
            # Invalid regex returns structured error instead of crashing.
            bad = asyncio.run(tools.execute("grep", {"pattern": "[unclosed"}, 5.0))
            assert bad.status == "error"
            assert bad.error_name == "InvalidRegex"

            # Symlink & sensitive files are excluded from matches.
            ok = asyncio.run(tools.execute("grep", {"pattern": "needle"}, 5.0))
            assert ok.status == "ok"
            assert "notes.txt:1:" in ok.preview
            assert "escape.txt" not in ok.preview
            assert ".env" not in ok.preview
        finally:
            _CURRENT_TOOL_CTX.reset(tok)
    finally:
        store.close()


def test_bug018_validate_fetch_relpath_rejects_shell_metachars_and_spaces() -> None:
    assert _validate_fetch_relpath("out/figure_1.png").as_posix() == "out/figure_1.png"
    for bad in (
        "file with space.txt",
        "a;id.txt",
        "$(whoami).txt",
        "`id`.txt",
        "*.txt",
        "-rf/out.txt",
        "a'b.txt",
        'a"b.txt',
        "../escape.txt",
    ):
        with pytest.raises(ComputePathError):
            _validate_fetch_relpath(bad)


def test_v2_artifact_lineage_environment_and_diff_routes(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    store = StoreDB(tmp_path / "openscidesk.db")
    try:
        pid, sid = _make_project_and_session(store, ws)
        sec = _sec()
        app = create_app(store, security=sec)
        ctx = app.state.ctx
        with store._lock:
            record_run_start(
                store.conn,
                run_id="r_prov",
                project_id=pid,
                session_id=sid,
                turn_id=None,
                title="Plot",
                lang="python",
                code="print('v1')",
                kernel_id="k1",
                kernel_epoch=1,
                env_lock={
                    "v": 1,
                    "lang": "python",
                    "python_version": "3.12.1",
                    "packages": [{"name": "numpy", "version": "2.0.0"}],
                },
                inputs=[{"path": "data.csv", "sha256": "0" * 64, "size": 12}],
                status="running",
                blob_dir=store.blobs_dir,
            )
            finish_run(
                store.conn,
                run_id="r_prov",
                status="ok",
                output_bytes=b"v1\n",
                blob_dir=store.blobs_dir,
            )
        v1 = persist_project_artifact(
            ctx,
            project_id=pid,
            rel_path="summary.txt",
            raw=b"line1\nold\n",
            kind="document",
            mime="text/plain",
            run_id="r_prov",
        )
        v2 = persist_project_artifact(
            ctx,
            project_id=pid,
            rel_path="summary.txt",
            raw=b"line1\nnew\n",
            kind="document",
            mime="text/plain",
            run_id="r_prov",
        )
        aid = v1["id"]
        v1_id = v1["version"]["id"]
        v2_id = v2["version"]["id"]

        with TestClient(app, base_url=BASE_URL) as client:
            lin = client.get(f"/v2/artifacts/{aid}/lineage?version_id={v1_id}", headers=_hdr(sec))
            assert lin.status_code == 200
            lin_data = lin.json()
            assert lin_data["artifact_id"] == aid
            assert lin_data["version_id"] == v1_id
            assert lin_data["dependency_mappings"]["inputs"] == ["data.csv"]
            assert lin_data["producer"]["producing_cell_id"] == "r_prov"
            assert lin_data["producer"]["source"] == "print('v1')"

            env = client.get(f"/v2/artifacts/{aid}/environment?version_id={v1_id}", headers=_hdr(sec))
            assert env.status_code == 200
            env_data = env.json()
            assert env_data["source"] == "captured"
            assert env_data["python_version"] == "3.12.1"
            assert env_data["packages"] == [{"name": "numpy", "version": "2.0.0"}]
            assert env_data["package_count"] == 1

            diff = client.get(
                f"/v2/artifacts/{aid}/diff?from={v1_id}&to={v2_id}",
                headers=_hdr(sec),
            )
            assert diff.status_code == 200
            diff_data = diff.json()
            assert diff_data["changed"] is True
            assert "-old" in diff_data["diff"]
            assert "+new" in diff_data["diff"]
    finally:
        store.close()


def test_bug072_build_v1_app_closes_owned_runtime_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[object] = []

    class _FakeRt:
        credentials = None
        egress = None
        llm = None
        host = None
        isolation = None
        kernels = None
        compute = None
        mcp = None

    fake_rt = _FakeRt()

    async def _fake_close(rt: Any) -> None:
        closed.append(rt)

    monkeypatch.setattr(v1_app, "build_runtime", lambda _cfg: fake_rt)
    monkeypatch.setattr(v1_app, "close_runtime", _fake_close)
    monkeypatch.setattr(
        v1_app,
        "create_app",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    with pytest.raises(RuntimeError, match="boom"):
        v1_app.build_v1_app(data_dir=tmp_path / "data", workspace=tmp_path / "ws")

    assert closed == [fake_rt]


def test_bug089_verify_citation_passes_store(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    class _FakeConnector:
        def __init__(self, *, store: Any = None, **_kw: Any) -> None:
            seen.append(store)

        def verify_citation(self, kind: str, val: str) -> dict[str, Any]:
            return {"ok": True, "kind": kind, "value": val}

    class _FakeHandler:
        def __init__(self, body: dict[str, Any]) -> None:
            self.headers: dict[str, str] = {}
            self._raw = json.dumps(body).encode("utf-8")
            self.status: int | None = None
            self.payload: Any = None

        def _body(self) -> dict[str, Any]:
            return json.loads(self._raw.decode("utf-8"))

        def _json(self, payload: Any, status: int = 200) -> None:
            self.status = status
            self.payload = payload

    monkeypatch.setattr(connector_routes, "UnifiedScienceConnector", _FakeConnector)
    sentinel_store = object()
    h = _FakeHandler({"doi": "10.1000/test"})
    assert connector_routes.handle(h, "POST", "/verify-citation", {}, None, sentinel_store, None)
    assert h.status == 200
    assert seen == [sentinel_store]
