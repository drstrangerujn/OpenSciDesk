"""Tests for OpenSciDesk v1.0 Cutover Lane C2-A: /osd mount, adapter, engines, G8 & CLI."""

from __future__ import annotations

import ast
import concurrent.futures
import json
import os
import signal
import time
from pathlib import Path
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

import openscidesk
import openscidesk.cli as cli
import openscidesk.v1_app as v1_app
from openscidesk.api.routes.artifacts import persist_project_artifact
from openscidesk.api.security import SecurityConfig
from openscidesk.osd import (
    GatewayError,
    OsdError,
    WorkbenchError,
    accelerators,
    biosecurity,
    compute_states,
    egress_sync,
    files as osd_files,
)
from openscidesk.osd.adapter import OsdConfig, OsdRunner, OsdStore
from openscidesk.osd.local_folders import list_local_folders
from openscidesk.osd.mount import (
    MAX_BODY,
    OsdHandler,
    osd_endpoint,
    register_osd_handler,
    unregister_osd_handler,
)
from openscidesk.osd.preview_engine import TableMaterializationCache
from openscidesk.osd.science import ScienceConnectorService, public_url
from openscidesk.osd.skills_versions import (
    SkillVersionService,
    V1SkillVersionRepository,
    _slug,
)
from openscidesk.store import StoreDB

REPO_ROOT = Path(__file__).resolve().parents[1]
BASE_URL = "http://127.0.0.1:8765"
ORIGIN = "http://127.0.0.1:8765"


def _sec() -> SecurityConfig:
    return SecurityConfig(
        auth_token="c2a-test-bearer-tok",
        launch_token="c2a-test-launch-tok",
    )


def _headers(sec: SecurityConfig, *, mutate: bool = False) -> dict[str, str]:
    hdr = {"Authorization": f"Bearer {sec.auth_token}", "Origin": ORIGIN}
    if mutate:
        hdr["X-OSD"] = "1"
    return hdr


# ---------------------------------------------------------------------------
# 1. AST zero-openai4s guard
# ---------------------------------------------------------------------------


def test_zero_openai4s_imports_in_osd_cli_and_v1_app() -> None:
    targets: list[Path] = sorted((REPO_ROOT / "openscidesk" / "osd").rglob("*.py"))
    targets.extend(
        [
            REPO_ROOT / "openscidesk" / "cli.py",
            REPO_ROOT / "openscidesk" / "v1_app.py",
        ]
    )
    assert len(targets) >= 12
    violations: list[str] = []
    for py_file in targets:
        tree = ast.parse(py_file.read_text("utf-8"), filename=str(py_file))
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "openai4s" or alias.name.startswith("openai4s."):
                        violations.append(f"{rel}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "openai4s" or mod.startswith("openai4s."):
                    violations.append(f"{rel}:{node.lineno}: from {mod} import ...")
    assert violations == [], f"Forbidden openai4s imports: {violations}"


# ---------------------------------------------------------------------------
# 2. OsdHandler & osd_endpoint contract (JSON, binary, 304, 400, 404, 413, 500)
# ---------------------------------------------------------------------------


def test_osd_handler_and_endpoint_responses(monkeypatch: pytest.MonkeyPatch) -> None:
    def dispatch(handler: OsdHandler, method: str, path: str, query: dict, cfg, store, runner) -> bool:
        assert isinstance(query, dict)
        if path == "/osd/echo":
            body = handler._body()
            handler._json({"method": method, "query": query, "body": body}, 200)
            return True
        if path == "/osd/bin":
            handler._send(200, b"\x89PNG\r\n", "image/png", {"ETag": '"abc"'})
            return True
        if path == "/osd/not-modified":
            assert handler.headers.get("If-None-Match") == '"abc"'
            handler._send(304, b"ignored", "image/png", {"ETag": '"abc"'})
            return True
        if path == "/osd/osd-err":
            raise GatewayError(409, "conflict happened", "custom_conflict")
        if path == "/osd/wb-err":
            raise WorkbenchError(422, "bad table", "invalid_table")
        if path == "/osd/boom":
            raise RuntimeError("unexpected failure")
        if path == "/osd/silent":
            return True
        return False

    ep = osd_endpoint(dispatch, None, None, None)
    mini = Starlette(
        routes=[Route("/osd/{path:path}", ep, methods=["GET", "POST", "PUT", "PATCH", "DELETE"])]
    )
    with TestClient(mini) as client:
        # JSON + query dict[str, list[str]]
        r = client.post("/osd/echo?k=1&k=2", json={"hello": "world"})
        assert r.status_code == 200
        assert r.json() == {"method": "POST", "query": {"k": ["1", "2"]}, "body": {"hello": "world"}}
        assert r.headers["cache-control"] == "no-store"

        # Empty body -> {}
        r_empty = client.post("/osd/echo")
        assert r_empty.status_code == 200
        assert r_empty.json()["body"] == {}

        # Invalid JSON / non-object -> 400
        r_bad = client.post("/osd/echo", content=b"{bad-json", headers={"Content-Type": "application/json"})
        assert r_bad.status_code == 400
        assert r_bad.json()["code"] == "invalid_request"

        r_arr = client.post("/osd/echo", content=b"[1, 2, 3]", headers={"Content-Type": "application/json"})
        assert r_arr.status_code == 400

        # Binary response
        r_bin = client.get("/osd/bin")
        assert r_bin.status_code == 200
        assert r_bin.content == b"\x89PNG\r\n"
        assert r_bin.headers["content-type"] == "image/png"
        assert r_bin.headers["etag"] == '"abc"'

        # 304 Not Modified (no body, no Content-Type)
        r_304 = client.get("/osd/not-modified", headers={"if-none-match": '"abc"'})
        assert r_304.status_code == 304
        assert r_304.content == b""
        assert "content-type" not in r_304.headers
        assert r_304.headers["etag"] == '"abc"'

        # 404 unhandled
        r_404 = client.get("/osd/unknown")
        assert r_404.status_code == 404
        assert r_404.json()["code"] == "not_found"

        # OsdError & WorkbenchError
        r_osd = client.get("/osd/osd-err")
        assert r_osd.status_code == 409
        assert r_osd.json() == {"error": "conflict happened", "code": "custom_conflict"}

        r_wb = client.get("/osd/wb-err")
        assert r_wb.status_code == 422
        assert r_wb.json() == {"error": "bad table", "code": "invalid_table"}

        # 500 on unhandled exception or silent handled route
        assert client.get("/osd/boom").status_code == 500
        assert client.get("/osd/silent").status_code == 500

        # 413 when body exceeds MAX_BODY
        monkeypatch.setattr("openscidesk.osd.mount.MAX_BODY", 64)
        r_413 = client.post("/osd/echo", content=b"x" * 128)
        assert r_413.status_code == 413
        assert r_413.json()["code"] == "body_too_large"
        assert MAX_BODY == 32 << 20


# ---------------------------------------------------------------------------
# 3. /osd mount in v1_app: auth, X-OSD: 1, SPA isolation, pluggable dispatch, chatgpt-plan
# ---------------------------------------------------------------------------


def test_osd_mount_security_spa_isolation_and_pluggable_dispatch(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    ws_dir = tmp_path / "workspace"
    webui_dir = tmp_path / "webui"
    ws_dir.mkdir()
    webui_dir.mkdir()
    (webui_dir / "index.html").write_text("<html><body>SPA_INDEX</body></html>", "utf-8")

    sec = _sec()
    app = v1_app.build_v1_app(
        data_dir=data_dir,
        workspace=ws_dir,
        security=sec,
        webui_dir=webui_dir,
    )

    def demo_plugin(handler: OsdHandler, method: str, rest: str, query: dict, cfg, store, runner) -> bool:
        if method == "POST" and rest == "/ping":
            handler._json({"ok": True, "pong": handler._body().get("val", 1)}, 200)
            return True
        return False

    register_osd_handler("demo-plugin", demo_plugin)
    try:
        with TestClient(app, base_url=BASE_URL) as client:
            # Unauthenticated /osd request must be blocked with 401
            r_unauth = client.get("/osd/health", headers={"Origin": ORIGIN})
            assert r_unauth.status_code == 401

            # Authenticated GET /osd/health succeeds
            r_ok = client.get("/osd/health", headers=_headers(sec))
            assert r_ok.status_code == 200
            assert r_ok.json()["ok"] is True

            # Mutating /osd request without X-OSD: 1 is rejected with 403
            r_no_osd = client.post("/osd/demo-plugin/ping", headers=_headers(sec, mutate=False), json={"val": 7})
            assert r_no_osd.status_code == 403

            # Mutating /osd request with X-OSD: 1 + auth reaches pluggable handler
            r_plug = client.post("/osd/demo-plugin/ping", headers=_headers(sec, mutate=True), json={"val": 7})
            assert r_plug.status_code == 200
            assert r_plug.json() == {"ok": True, "pong": 7}

            # SPA isolation: unknown /osd/* returns JSON 404, never index.html
            r_miss = client.get("/osd/does-not-exist/foo", headers=_headers(sec))
            assert r_miss.status_code == 404
            assert "SPA_INDEX" not in r_miss.text
            assert r_miss.json()["code"] == "not_found"

            # SPA root still serves index.html
            r_spa = client.get("/", headers={"Origin": ORIGIN})
            assert r_spa.status_code == 200
            assert "SPA_INDEX" in r_spa.text

            # Legacy /osd/models/chatgpt-plan* routes bridge cleanly to v1
            r_plan = client.get("/osd/models/chatgpt-plan", headers=_headers(sec))
            assert r_plan.status_code == 200
            pjson = r_plan.json()
            assert pjson["ok"] is True
            assert "state" in pjson and "available" in pjson

            r_login_st = client.get("/osd/models/chatgpt-plan/login/status", headers=_headers(sec))
            assert r_login_st.status_code == 200
            assert r_login_st.json()["ok"] is True
    finally:
        unregister_osd_handler("demo-plugin")


# ---------------------------------------------------------------------------
# 4. G8: GET /osd/local-folders
# ---------------------------------------------------------------------------


def test_local_folders_g8_lists_dirs_hides_sensitive_and_rejects_bad_paths(tmp_path: Path) -> None:
    root = tmp_path / "browse"
    root.mkdir()
    (root / "alpha").mkdir()
    (root / "Beta").mkdir()
    (root / ".ssh").mkdir()
    (root / ".aws").mkdir()
    (root / ".gnupg").mkdir()
    (root / ".kube").mkdir()
    (root / ".openscidesk").mkdir()
    (root / ".openai4s").mkdir()
    sample_file = root / "notes.txt"
    sample_file.write_text("hi", "utf-8")

    # Direct helper check
    res = list_local_folders(str(root))
    assert res["path"] == str(root.resolve())
    assert res["parent"] == str(tmp_path.resolve())
    assert res["home"] == str(Path.home().resolve())
    names = [e["name"] for e in res["entries"]]
    assert names == ["alpha", "Beta"]
    assert all(e["is_dir"] is True for e in res["entries"])

    # Direct rejections
    with pytest.raises(ValueError):
        list_local_folders(str(sample_file))
    with pytest.raises(ValueError):
        list_local_folders(f"{root}\x00evil")
    with pytest.raises(ValueError):
        list_local_folders(str(root / ".ssh"))

    # HTTP route check via v1_app
    data_dir = tmp_path / "v1data"
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    sec = _sec()
    app = v1_app.build_v1_app(data_dir=data_dir, workspace=ws_dir, security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        r_ok = client.get("/osd/local-folders", params={"path": str(root)}, headers=_headers(sec))
        assert r_ok.status_code == 200
        assert [e["name"] for e in r_ok.json()["entries"]] == ["alpha", "Beta"]

        r_file = client.get("/osd/local-folders", params={"path": str(sample_file)}, headers=_headers(sec))
        assert r_file.status_code == 400

        r_nul = client.get("/osd/local-folders", params={"path": f"{root}\x00x"}, headers=_headers(sec))
        assert r_nul.status_code == 400

        r_ssh = client.get("/osd/local-folders", params={"path": str(root / ".ssh")}, headers=_headers(sec))
        assert r_ssh.status_code == 400


# ---------------------------------------------------------------------------
# 5. OsdStore.version_meta materialization & OsdRunner workspace safety
# ---------------------------------------------------------------------------


def test_osd_store_version_meta_materializes_pdf_and_runner_blocks_unsafe_roots(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    ws_dir = tmp_path / "project_ws"
    ws_dir.mkdir()
    sec = _sec()
    app = v1_app.build_v1_app(data_dir=data_dir, workspace=ws_dir, security=sec)

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_w = _headers(sec, mutate=True)
        pid = client.post(
            "/v2/projects", headers=hdr_w, json={"name": "P1", "root_path": str(ws_dir)}
        ).json()["id"]
        sid = client.post(
            f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S1"}
        ).json()["id"]

        ctx = app.state.ctx
        osd_store: OsdStore = app.state.osd_store
        osd_runner: OsdRunner = app.state.osd_runner

        # Persist a PDF artifact through v1 store
        pdf_bytes = b"%PDF-1.4\n%fake-pdf-payload\n%%EOF\n"
        created = persist_project_artifact(
            ctx,
            project_id=pid,
            rel_path="reports/paper.pdf",
            raw=pdf_bytes,
            kind="document",
            title="Paper",
            mime="application/pdf",
            session_id=sid,
        )
        ver_id = created["version"]["id"]
        sha = created["version"]["sha256"]

        # version_meta materializes <data_dir>/osd-cache/<sha256>.pdf
        meta = osd_store.version_meta(ver_id)
        assert meta is not None
        expected_cache = data_dir.resolve() / "osd-cache" / f"{sha}.pdf"
        assert Path(meta["snapshot_path"]) == expected_cache
        assert expected_cache.is_file()
        assert expected_cache.read_bytes() == pdf_bytes
        assert osd_store.resolve_artifact_path(created["id"]) == str(expected_cache)
        assert osd_store.db_path == app.state.store.path

        # Settings & secret settings
        osd_store.set_setting("ui.theme", "light")
        assert osd_store.get_setting("ui.theme") == "light"
        osd_store.set_secret_setting("demo_service_token", "demo-token-value-123")
        assert osd_store.get_secret_setting("demo_service_token") == "demo-token-value-123"
        assert osd_store.get_project(pid)["id"] == pid
        assert osd_store.get_frame(sid)["root_frame_id"] == sid
        assert osd_store.active_session_branch(sid) == [sid]
        assert len(osd_store.list_artifacts({"root_frame_id": sid})) == 1
        assert len(osd_store.list_versions(created["id"])) == 1

        # OsdRunner.active_workspace_for succeeds for safe workspace
        assert osd_runner.active_workspace_for(sid) == str(ws_dir.resolve())

        # OsdRunner.resolve_safe_path blocks .env
        env_file = ws_dir / ".env"
        env_file.write_text("SECRET=1\n", "utf-8")
        with pytest.raises(OsdError) as exc_env:
            osd_runner.resolve_safe_path(sid, ".env")
        assert exc_env.value.code == 403

        # OsdRunner.artifacts.register_file works on normal file and blocks .env
        data_file = ws_dir / "table.csv"
        data_file.write_text("a,b\n1,2\n", "utf-8")
        reg = osd_runner.artifacts.register_file(
            {"project_id": pid, "session_id": sid},
            data_file,
            None,
            osd_runner.hub.emitter(sid),
        )
        assert reg["path"] == "table.csv"
        with pytest.raises(OsdError) as exc_reg_env:
            osd_runner.artifacts.register_file(
                {"project_id": pid, "session_id": sid},
                env_file,
            )
        assert exc_reg_env.value.code == 403

        # Project root containing data_dir MUST be refused by active_workspace_for
        bad_pid = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "ParentContainsDataDir", "root_path": str(tmp_path)},
        ).json()["id"]
        bad_sid = client.post(
            f"/v2/projects/{bad_pid}/sessions", headers=hdr_w, json={"title": "Bad"}
        ).json()["id"]
        with pytest.raises(OsdError) as exc_root:
            osd_runner.active_workspace_for(bad_sid)
        assert exc_root.value.code == 403
        assert exc_root.value.error_code == "unsafe_workspace_root"


# ---------------------------------------------------------------------------
# 6. O21 bug fixes: table_cache "007", science concurrent isolation & public_url,
#    skills_versions CJK slug & frontmatter-only origin
# ---------------------------------------------------------------------------


def test_table_cache_preserves_leading_zero_ids() -> None:
    cache = TableMaterializationCache()
    page = cache.query_page(
        ("sample", "v1"),
        lambda: [
            ["sample_id", "count", "score"],
            ["007", "0", "0.5"],
            ["008", "42", "1.25"],
        ],
    )
    assert page["column_types"] == ["string", "integer", "number"]
    assert page["rows"][0] == ["007", 0, 0.5]
    assert page["rows"][1] == ["008", 42, 1.25]


def test_science_concurrent_receipt_isolation_and_public_url() -> None:
    assert (
        public_url("https://eutils.ncbi.nlm.nih.gov/esearch?db=pubmed&api_key=MYSECRET&retmax=5")
        == "https://eutils.ncbi.nlm.nih.gov/esearch?db=pubmed&retmax=5"
    )

    def fake_fetch(url: str, fmt: str, timeout: float, max_chars: int) -> dict[str, Any]:
        del fmt, timeout, max_chars
        # Small stagger to maximize thread interleaving
        time.sleep(0.002)
        if "TP53" in url:
            body = json.dumps(
                {
                    "results": [
                        {
                            "primaryAccession": "P04637",
                            "uniProtkbId": "P53_HUMAN",
                            "proteinDescription": {
                                "recommendedName": {"fullName": {"value": "Cellular tumor antigen p53"}}
                            },
                        }
                    ]
                }
            )
        else:
            body = json.dumps(
                {
                    "results": [
                        {
                            "primaryAccession": "P38398",
                            "uniProtkbId": "BRCA1_HUMAN",
                            "proteinDescription": {
                                "recommendedName": {"fullName": {"value": "BRCA1"}}
                            },
                        }
                    ]
                }
            )
        return {"content": body}

    svc = ScienceConnectorService(fetch=fake_fetch)

    def worker(gene: str, expected_acc: str) -> int:
        mismatches = 0
        for _ in range(20):
            res = svc.search("uniprot", gene, limit=1)
            receipts = res["provenance"]["responses"]
            if (
                len(receipts) != 1
                or gene not in receipts[0]["url"]
                or res["results"][0]["id"] != expected_acc
            ):
                mismatches += 1
        return mismatches

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(worker, "TP53", "P04637")
        f2 = pool.submit(worker, "BRCA1", "P38398")
        assert f1.result() == 0
        assert f2.result() == 0


def test_skills_versions_cjk_slug_fallback_and_frontmatter_only_publish(tmp_path: Path) -> None:
    # O21 §2.4 #7: CJK-only skill name gets deterministic skill-<hash> slug
    cjk_slug = _slug("单细胞")
    assert cjk_slug.startswith("skill-")
    assert len(cjk_slug) == len("skill-") + 12
    assert _slug("单细胞") == cjk_slug

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    store = StoreDB(data_dir / "openscidesk.db")
    try:
        cfg = OsdConfig(data_dir=data_dir, skills_dir=tmp_path / "empty_bundled")
        repo = V1SkillVersionRepository(store)
        svc = SkillVersionService(cfg, repository=repo)

        # Install CJK-only skill with `origin:` in body text (not in frontmatter)
        doc = "---\nname: 单细胞\n---\n# 指南\norigin: keep this body line untouched\n"
        installed = svc.install("单细胞", {"SKILL.md": doc}, scope="personal")
        assert installed["ok"] is True
        assert installed["slug"] == cjk_slug

        # O21 §2.4 #8: publish rewrites/adds origin: in frontmatter ONLY, leaving body intact
        published = svc.publish("单细胞", scope="personal")
        assert published["ok"] is True
        assert published["manifest"]["origin"] == "personal"

        on_disk = (data_dir / "user-skills" / cjk_slug / "SKILL.md").read_text("utf-8")
        assert "origin: personal" in on_disk.split("\n---", 1)[0]
        assert "origin: keep this body line untouched" in on_disk.split("\n---", 1)[1]

        # History & rollback work cleanly via V1SkillVersionRepository
        hist = svc.history("单细胞", scope="personal")
        assert len(hist["events"]) == 2
        rolled = svc.rollback("单细胞", installed["version_id"], scope="personal")
        assert rolled["version_id"] == installed["version_id"]
    finally:
        store.close()


def test_supporting_vendored_modules(tmp_path: Path) -> None:
    # biosecurity
    assert biosecurity.looks_biosecurity_relevant("enhance transmissibility of pathogen") is True
    assert biosecurity.looks_biosecurity_relevant("run DESeq2 differential expression") is False

    # files: harden_db, publish_once, open_verified_read
    db_file = tmp_path / "demo.db"
    db_file.write_bytes(b"sqlite")
    assert osd_files.harden_db(db_file) is True
    tmp_src = tmp_path / "src.txt"
    tmp_src.write_bytes(b"hello")
    dest = tmp_path / "dst.txt"
    assert osd_files.publish_once(tmp_src, dest) is True
    assert osd_files.publish_once(tmp_src, dest) is False

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "ok.txt").write_bytes(b"data123")
    (ws / ".env").write_bytes(b"SECRET=1")
    with osd_files.open_verified_read(ws, "ok.txt") as vf:
        assert vf.handle.read() == b"data123"
    with pytest.raises(osd_files.UnsafeWorkspaceCandidate):
        osd_files.open_verified_read(ws, ".env")

    # egress_sync: SSRF check blocks loopback/private
    with pytest.raises(egress_sync.EgressBlocked):
        egress_sync.check_url("http://127.0.0.1:8765/v2/health")
    with pytest.raises(egress_sync.EgressBlocked):
        egress_sync.check_url("http://169.254.169.254/latest/meta-data/")

    # accelerators
    acc = accelerators.LocalAcceleratorService(which=lambda _name: None)
    st = acc.status()
    assert st["available"] is False and st["gpu_count"] == 0

    # compute_states & owner stubs
    assert "running" in compute_states.LIVE_STATES
    assert compute_states.is_admin_only_surface("POST", "/osd/compute/hosts") is False
    assert compute_states.may_use_session(None, None, "s1") is True
    assert compute_states.may_change_instance_config(None) is True


# ---------------------------------------------------------------------------
# 7. Rewritten v1 cli.py (--version, status --json, url, stop, chatgpt-plan status)
# ---------------------------------------------------------------------------


def test_cli_version_status_url_stop_and_chatgpt_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # --version / -V
    assert cli.main(["--version"]) == 0
    assert openscidesk.__version__ in capsys.readouterr().out
    assert cli.main(["-V"]) == 0
    assert openscidesk.__version__ in capsys.readouterr().out

    data_dir = tmp_path / "v1"
    # status --json when stopped
    rc_stopped = cli.main(["status", "--json", "--data-dir", str(data_dir)])
    assert rc_stopped == 1
    stopped_out = json.loads(capsys.readouterr().out)
    assert stopped_out["running"] is False
    assert stopped_out["pid"] is None

    # Write server.json for mocked running daemon
    run_dir = data_dir / "run"
    run_dir.mkdir(parents=True)
    server_json = run_dir / "server.json"
    server_json.write_text(
        json.dumps(
            {
                "pid": 424242,
                "port": 9123,
                "boot_id": "boot_test_1",
                "version": "1.0.0",
                "bearer": "cli-test-bearer-val",
            }
        ),
        "utf-8",
    )

    alive = {"flag": True}
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: alive["flag"] and pid == 424242)

    def fake_http_json(method: str, url: str, *, headers=None, timeout: float = 5.0):
        del timeout
        if method == "GET" and url.endswith("/v2/health"):
            return 200, {
                "status": "ok",
                "version": "1.0.0",
                "boot_id": "boot_test_1",
            }
        if method == "POST" and url.endswith("/v2/auth/launch-token"):
            assert headers is not None
            assert headers.get("Authorization") == "Bearer cli-test-bearer-val"
            assert headers.get("X-OSD") == "1"
            return 200, {
                "token": "minted-tok-xyz",
                "url": "http://127.0.0.1:9123/#token=minted-tok-xyz",
            }
        return 404, {}

    monkeypatch.setattr(cli, "_http_json", fake_http_json)

    # status --json when running & healthy
    rc_run = cli.main(["status", "--json", "--data-dir", str(data_dir)])
    assert rc_run == 0
    running_out = json.loads(capsys.readouterr().out)
    assert running_out["running"] is True
    assert running_out["pid"] == 424242
    assert running_out["port"] == 9123
    assert running_out["url"] == "http://127.0.0.1:9123"
    assert running_out["version"] == "1.0.0"

    # url mints one-time launch URL (and supports --public-url)
    rc_url = cli.main(["url", "--data-dir", str(data_dir)])
    assert rc_url == 0
    assert capsys.readouterr().out.strip() == "http://127.0.0.1:9123/#token=minted-tok-xyz"

    rc_pub = cli.main(
        ["url", "--data-dir", str(data_dir), "--public-url", "https://lab.example.org:8443"]
    )
    assert rc_pub == 0
    assert (
        capsys.readouterr().out.strip()
        == "https://lab.example.org:8443/#token=minted-tok-xyz"
    )

    # stop sends SIGTERM and cleans up server.json
    killed: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        killed.append((pid, sig))
        alive["flag"] = False

    monkeypatch.setattr(os, "kill", fake_kill)
    rc_stop = cli.main(["stop", "--data-dir", str(data_dir)])
    assert rc_stop == 0
    assert killed == [(424242, signal.SIGTERM)]
    assert not server_json.exists()
    capsys.readouterr()

    # chatgpt-plan status (directly via openscidesk.chatgpt_plan_auth, zero openai4s)
    rc_plan = cli.main(["chatgpt-plan", "status", "--data-dir", str(data_dir)])
    assert rc_plan == 0
    plan_out = json.loads(capsys.readouterr().out)
    assert isinstance(plan_out, dict)
    assert plan_out["available"] is False
    assert "accounts" in plan_out
