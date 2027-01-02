"""Regression tests for Stage 3 Cost & Latency Audit (opt/05-cost-latency)."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

from starlette.testclient import TestClient

from openscidesk.activity_routes import _heatmap_payload
from openscidesk.api import security as security_mod
from openscidesk.api.http_util import sha256_file
from openscidesk.api.review_util import gather_review_payload
from openscidesk.api.routes.artifacts import persist_project_artifact
from openscidesk.api.security import SecurityConfig, StaticGzipMiddleware
from openscidesk.api.ws import State
from openscidesk.api.ws_pump import WsPump
from openscidesk.connectors.cache import ConnectorResultCache
from openscidesk.control.ledger import session_evidence
from openscidesk.control.turns import estimate_tokens
from openscidesk.review.reviewer import load_prompt
from openscidesk.v1_app import build_v1_app


def _make_app(tmp_path: Path):
    data_dir = tmp_path / "data"
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    sec = SecurityConfig(auth_token="opt05-bearer", launch_token="opt05-launch")
    app = build_v1_app(
        data_dir=data_dir,
        workspace=ws_dir,
        security=sec,
        auto_drive=False,
        lock_data_dir=False,
    )
    return app, sec, data_dir, ws_dir


def test_blob_304_and_osd_cache_guards(tmp_path: Path) -> None:
    app, sec, _data_dir, ws_dir = _make_app(tmp_path)
    store = app.state.store
    osd_store = app.state.osd_store
    headers = {"Authorization": f"Bearer {sec.auth_token}", "Origin": "http://127.0.0.1:8765"}

    # Disk blob (>64 KiB) to exercise disk existence guard on 304
    big = b"Z" * (128 * 1024)
    sha = store.put_blob(big)
    called = 0
    orig = store.get_blob

    def _spy(digest: str, verify: bool = True) -> bytes:
        nonlocal called
        called += 1
        return orig(digest, verify=verify)

    store.get_blob = _spy
    try:
        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            r304 = client.get(f"/v2/blobs/{sha}", headers={**headers, "If-None-Match": f'"{sha}"'})
            assert r304.status_code == 304
            assert called == 0

            # Warm osd-cache hit skips get_blob
            osd_store._materialize_blob(sha, ".bin")
            assert called == 1
            osd_store._materialize_blob(sha, ".bin")
            assert called == 1

            # Symlink in osd-cache is NOT trusted as warm hit
            sym_dir = osd_store.osd_cache_dir
            sym_target = sym_dir / f"{sha}.sym"
            decoy = ws_dir / "decoy.bin"
            decoy.write_bytes(big)
            os.symlink(decoy, sym_target)
            osd_store._materialize_blob(sha, ".sym")
            assert called == 2

            # Deleted disk blob MUST return 404 even with matching If-None-Match
            store.blob_path(sha).unlink()
            r404 = client.get(f"/v2/blobs/{sha}", headers={**headers, "If-None-Match": f'"{sha}"'})
            assert r404.status_code == 404
    finally:
        store.get_blob = orig


def test_immutable_static_cache_and_selective_gzip(tmp_path: Path) -> None:
    app, sec, _data_dir, _ws_dir = _make_app(tmp_path)
    headers = {"Authorization": f"Bearer {sec.auth_token}", "Origin": "http://127.0.0.1:8765"}
    assets_dir = Path(__file__).resolve().parents[1] / "openscidesk" / "webui" / "dist" / "assets"
    wb_js = sorted(assets_dir.glob("feature-workbench-*.js"))[0].name

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        with client.stream("GET", f"/assets/{wb_js}", headers={"Accept-Encoding": "gzip"}) as resp:
            assert resp.status_code == 200
            assert resp.headers["cache-control"] == "public, max-age=31536000, immutable"
            assert resp.headers.get("content-encoding") == "gzip"
            assert "accept-encoding" in (resp.headers.get("vary") or "").lower()

        r_root = client.get("/")
        assert r_root.status_code == 200
        assert r_root.headers["cache-control"] == "no-store"

        r_css = client.get("/static/style.css", headers={"Accept-Encoding": "gzip"})
        assert r_css.status_code == 200
        assert r_css.headers["cache-control"] == "no-store"
        assert r_css.headers.get("content-encoding") == "gzip"

        r_font = client.get(
            "/static/vendor/fonts/OpenSciDeskSansSC-3dce9983.woff2",
            headers={"Accept-Encoding": "gzip"},
        )
        if r_font.status_code == 200:
            assert r_font.headers["cache-control"] == "public, max-age=31536000, immutable"
            assert r_font.headers.get("content-encoding") is None

        r_api = client.get("/v2/projects", headers={**headers, "Accept-Encoding": "gzip"})
        assert r_api.status_code == 200
        assert r_api.headers["cache-control"] == "no-store"
        assert r_api.headers.get("content-encoding") is None


def test_wspump_deadline_wait_and_mid_flush_live_wakeup() -> None:
    class _Transport:
        def __init__(self) -> None:
            self.sent: list[dict] = []
            self._hello = False

        async def receive_text(self) -> str:
            if not self._hello:
                self._hello = True
                return json.dumps({"t": "hello", "proto": 2, "subs": [{"session_id": "s1", "after": 0}]})
            await asyncio.sleep(5)
            return ""

        async def send_text(self, data: str) -> None:
            self.sent.append(json.loads(data))
            # Simulate push_live arriving mid-flush AFTER _live was scanned
            if len(self.sent) == 2 and not getattr(self, "_injected", False):
                self._injected = True
                pump.push_live("s1", "stream1", "late-chunk")

        async def close(self, code: int = 1000, reason: str = "") -> None:
            del code, reason

    transport = _Transport()
    pump = WsPump(
        transport,
        boot_id="b1",
        fetch_items=lambda *_a, **_k: [],
        session_info=lambda sid: (
            0,
            State(session_id=sid, turn=None, auto=None, kernel=None, pending=0),
        ),
        hb_interval_s=15.0,
        hb_timeout_s=15.0,
    )

    async def _run() -> None:
        task = asyncio.create_task(pump.run(authenticated=True, origin_allowed=True))
        t0 = time.monotonic()
        while time.monotonic() - t0 < 2.0:
            if any(m.get("t") == "live" and m.get("text") == "late-chunk" for m in transport.sent):
                break
            await asyncio.sleep(0.02)
        pump._closed = True
        pump._wake.set()
        await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(_run())
    assert any(m.get("t") == "live" and m.get("text") == "late-chunk" for m in transport.sent)


def test_stage1_fast_path_sql_stream_hash_and_cache(tmp_path: Path) -> None:
    app, sec, _data_dir, ws_dir = _make_app(tmp_path)
    store = app.state.store
    ctx = app.state.ctx
    headers = {"Authorization": f"Bearer {sec.auth_token}", "Origin": "http://127.0.0.1:8765"}
    hdr_w = {**headers, "X-OSD": "1"}

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "P", "root_path": str(ws_dir)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]
        persist_project_artifact(
            ctx, project_id=pid, rel_path="t.csv", raw=b"a,b\n1,2\n", kind="table", title="T", mime="text/csv", session_id=sid
        )
        now = int(time.time() * 1000)
        c_sha = store.put_blob(b"print(1)\n")
        e_sha = store.put_blob(b"{}")
        o_sha = store.put_blob(b"1\n")
        with store.tx() as conn:
            conn.execute(
                "INSERT INTO turn (id, session_id, ordinal, origin, status, model, started_at, ended_at) "
                "VALUES ('t1', ?, 1, 'user', 'done', 'm', ?, ?)",
                (sid, now, now + 1),
            )
            conn.execute(
                "INSERT INTO run (id, project_id, ledger_no, session_id, turn_id, title, lang, target, "
                "code_sha256, env_sha256, output_sha256, status, result_digest, created_at) "
                "VALUES ('r1', ?, 1, ?, 't1', 'R1', 'python', 'local', ?, ?, ?, 'running', 'd1', ?)",
                (pid, sid, c_sha, e_sha, o_sha, now),
            )
            conn.execute("INSERT INTO reported_value (run_id, name, value, raw, unit) VALUES ('r1', 'hr', 1.5, '1.5', '')")
            conn.execute("UPDATE run SET status = 'ok', ended_at = ? WHERE id = 'r1'", (now + 5,))

        p1, sha1 = gather_review_payload(
            store, sid=sid, pid=pid, subject_text="hr is 1.5", subject_item_id=None, subject_av_id=None, turn_id="t1", include_stage2_context=False
        )
        assert sha1 == "" and p1["runs"] == [] and p1["tables"] == [] and p1["source_texts"] == ["1\n"]
        seen = session_evidence(store.conn, sid)
        assert "hr=1.5" in seen and "rv:hr=1.5" in seen and "run:d1" in seen

    assert estimate_tokens("abcd" * 100) == 100
    assert estimate_tokens("") == 0
    assert load_prompt() == load_prompt()

    f = tmp_path / "sample.bin"
    payload = b"stream-test-" * 100_000
    f.write_bytes(payload)
    digest, sz = sha256_file(f)
    import hashlib
    assert digest == hashlib.sha256(payload).hexdigest() and sz == len(payload)

    # ConnectorResultCache: L2 hit returns fresh copy without corrupting L1
    cache = ConnectorResultCache(tmp_path / "cache.db")
    cache.set("k1", {"items": [1, 2]}, ttl_s=60)
    cache._mem.clear()
    h1 = cache.get("k1")
    assert h1 == {"items": [1, 2]}
    h1["cached"] = True
    h2 = cache.get("k1")
    assert "cached" not in h2


def test_static_gzip_lru_cache_hits_and_invalidates_on_content_change(tmp_path: Path, monkeypatch) -> None:
    app, _sec, _data_dir, _ws_dir = _make_app(tmp_path)
    calls = 0
    orig_compress = security_mod.gzip.compress

    def _spy(data: bytes, compresslevel: int = 9, *, mtime: float | None = None) -> bytes:
        nonlocal calls
        calls += 1
        return orig_compress(data, compresslevel=compresslevel, mtime=mtime)

    monkeypatch.setattr(security_mod.gzip, "compress", _spy)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        r1 = client.get("/static/style.css", headers={"Accept-Encoding": "gzip"})
        r2 = client.get("/static/style.css", headers={"Accept-Encoding": "gzip"})
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.headers.get("content-encoding") == "gzip"
        assert r2.headers.get("content-encoding") == "gzip"
        assert r1.content == r2.content
        assert calls == 1

    # Changing content invalidates key; LRU bound evicts oldest compressed entry
    payload = [b"alpha-asset-" * 200]

    async def _asgi_app(scope, receive, send):
        del scope, receive
        body = payload[0]
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/css"), (b"content-length", str(len(body)).encode())],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})

    wrapped = StaticGzipMiddleware(_asgi_app, max_cache_bytes=120, max_entry_bytes=120)

    async def _fetch_once() -> bytes:
        sent: list[dict] = []

        async def _recv():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(msg):
            sent.append(msg)

        await wrapped(
            {
                "type": "http",
                "method": "GET",
                "path": "/static/dyn.css",
                "headers": [(b"accept-encoding", b"gzip")],
            },
            _recv,
            _send,
        )
        return sent[-1]["body"]

    calls = 0
    b1 = asyncio.run(_fetch_once())
    b2 = asyncio.run(_fetch_once())
    assert b1 == b2 and calls == 1
    wrapped._max_cache_bytes = len(b1)
    payload[0] = b"beta-asset-" * 200
    b3 = asyncio.run(_fetch_once())
    assert b3 != b1 and calls == 2
    assert wrapped._cache_bytes <= len(b1) and len(wrapped._cache) == 1
    # Evicted alpha entry must re-compress on fetch
    payload[0] = b"alpha-asset-" * 200
    b4 = asyncio.run(_fetch_once())
    assert b4 == b1 and calls == 3


def test_activity_heatmap_scope_and_archived_parity(tmp_path: Path) -> None:
    app, sec, _data_dir, ws_dir = _make_app(tmp_path)
    store = app.state.store
    ctx = app.state.ctx
    headers = {"Authorization": f"Bearer {sec.auth_token}", "Origin": "http://127.0.0.1:8765", "X-OSD": "1"}
    now_ms = int(time.time() * 1000)
    ws1, ws2, ws3 = ws_dir / "p1", ws_dir / "p2", ws_dir / "p3"
    for d in (ws1, ws2, ws3):
        d.mkdir(parents=True, exist_ok=True)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        p1 = client.post("/v2/projects", headers=headers, json={"name": "Alpha", "root_path": str(ws1)}).json()["id"]
        p2 = client.post("/v2/projects", headers=headers, json={"name": "Beta", "root_path": str(ws2)}).json()["id"]
        p3 = client.post("/v2/projects", headers=headers, json={"name": "ArchivedProj", "root_path": str(ws3)}).json()["id"]
        s1 = client.post(f"/v2/projects/{p1}/sessions", headers=headers, json={"title": "S1"}).json()["id"]
        s2 = client.post(f"/v2/projects/{p2}/sessions", headers=headers, json={"title": "S2"}).json()["id"]
        s3 = client.post(f"/v2/projects/{p3}/sessions", headers=headers, json={"title": "S3"}).json()["id"]

        persist_project_artifact(ctx, project_id=p1, rel_path="a.csv", raw=b"x\n1\n", kind="table", title="A", mime="text/csv", session_id=s1)
        with store.tx() as conn:
            conn.execute("UPDATE project SET archived_at = ? WHERE id = ?", (now_ms, p3))
            conn.execute(
                "INSERT INTO item (session_id, seq, ts, actor, kind, text, data) "
                "VALUES (?, (SELECT last_seq + 1 FROM session WHERE id = ?), ?, 'user', 'user_msg', 'hi', ?)",
                (s1, s1, now_ms, json.dumps({"kind": "user_msg"})),
            )
            conn.execute(
                "INSERT INTO item (session_id, seq, ts, actor, kind, text, data) "
                "VALUES (?, (SELECT last_seq + 1 FROM session WHERE id = ?), ?, 'assistant', 'tool_call', 'run', ?)",
                (s2, s2, now_ms, json.dumps({"kind": "tool_call"})),
            )
            conn.execute(
                "INSERT INTO item (session_id, seq, ts, actor, kind, text, data) "
                "VALUES (?, (SELECT last_seq + 1 FROM session WHERE id = ?), ?, 'assistant', 'assistant_msg', 'old', ?)",
                (s3, s3, now_ms, json.dumps({"kind": "assistant_msg"})),
            )

        all_res = _heatmap_payload(store, scope_pid=None, weeks=12)
        p1_res = _heatmap_payload(store, scope_pid=p1, weeks=12)

        assert all_res["summary"]["total_messages"] == 2
        assert all_res["summary"]["total_actions"] == 1
        assert all_res["summary"]["total_artifacts"] == 1
        assert all_res["summary"]["total_count"] == 4
        assert {p["project_id"] for p in all_res["top_projects"]} == {p1, p2}

        assert p1_res["summary"]["total_messages"] == 1
        assert p1_res["summary"]["total_actions"] == 0
        assert p1_res["summary"]["total_artifacts"] == 1
        assert p1_res["summary"]["total_count"] == 2
        assert {p["project_id"] for p in p1_res["top_projects"]} == {p1, p2}


def test_approvals_active_filter(tmp_path: Path) -> None:
    app, sec, _data_dir, ws_dir = _make_app(tmp_path)
    store = app.state.store
    headers = {"Authorization": f"Bearer {sec.auth_token}", "Origin": "http://127.0.0.1:8765", "X-OSD": "1"}
    now_ms = int(time.time() * 1000)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.post("/v2/projects", headers=headers, json={"name": "P", "root_path": str(ws_dir)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=headers, json={"title": "S"}).json()["id"]
        rows = [
            ("ap_pend", "pending", "once"),
            ("ap_grant", "approved", "session"),
            ("ap_once", "approved", "once"),
            ("ap_denied", "denied", "once"),
            ("ap_exp", "expired", "project"),
        ]
        with store.tx() as conn:
            for idx, (aid, status, scope) in enumerate(rows):
                decided_at = None if status == "pending" else now_ms
                row_sid = None if scope == "project" else sid
                conn.execute(
                    "INSERT INTO approval (id, project_id, session_id, trigger, rule, summary, action, action_sha256, status, scope, created_at, decided_at) "
                    "VALUES (?, ?, ?, 'tool', 'r', 's', '{}', ?, ?, ?, ?, ?)",
                    (aid, pid, row_sid, f"{idx:064x}", status, scope, now_ms, decided_at),
                )
        all_ids = [r["id"] for r in client.get("/v2/approvals", headers=headers).json()["items"]]
        assert set(all_ids) == {r[0] for r in rows}
        active_ids = [r["id"] for r in client.get("/v2/approvals?active=1", headers=headers).json()["items"]]
        assert set(active_ids) == {"ap_pend", "ap_grant"}
        active_false_ids = [r["id"] for r in client.get("/v2/approvals?active=0", headers=headers).json()["items"]]
        assert set(active_false_ids) == {r[0] for r in rows}
        assert client.get("/v2/approvals?active=1&status=denied", headers=headers).json()["items"] == []
        approved_active = [r["id"] for r in client.get("/v2/approvals?active=true&status=approved", headers=headers).json()["items"]]
        assert approved_active == ["ap_grant"]


def test_get_blob_route_single_query_and_integrity(tmp_path: Path) -> None:
    import pytest

    from openscidesk.store import BlobIntegrityError

    app, sec, _data_dir, _ws_dir = _make_app(tmp_path)
    store = app.state.store
    headers = {"Authorization": f"Bearer {sec.auth_token}", "Origin": "http://127.0.0.1:8765"}
    payload = b"inline-blob-check-" * 100
    sha = store.put_blob(payload)

    blob_sqls: list[str] = []

    def _trace(sql: str) -> None:
        if "FROM blob" in sql:
            blob_sqls.append(sql)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        store.conn.set_trace_callback(_trace)
        try:
            r200 = client.get(f"/v2/blobs/{sha}", headers=headers)
            assert r200.status_code == 200 and r200.content == payload
            assert len(blob_sqls) == 1 and "SELECT size, inline" in blob_sqls[0]

            blob_sqls.clear()
            r304 = client.get(f"/v2/blobs/{sha}", headers={**headers, "If-None-Match": f'"{sha}"'})
            assert r304.status_code == 304
            assert len(blob_sqls) == 1 and "inline IS NULL AS on_disk" in blob_sqls[0]
        finally:
            store.conn.set_trace_callback(None)

        # Corrupt inline blob still raises BlobIntegrityError on 200 path
        with store.tx() as conn:
            conn.execute("UPDATE blob SET inline = ? WHERE sha256 = ?", (b"corrupted!" * 180, sha))
        with pytest.raises(BlobIntegrityError):
            client.get(f"/v2/blobs/{sha}", headers=headers)


def test_create_run_single_tx_inline_and_disk_outside_tx(tmp_path: Path) -> None:
    import hashlib

    import pytest

    from openscidesk.store import DbError

    app, sec, _data_dir, ws_dir = _make_app(tmp_path)
    store = app.state.store
    headers = {"Authorization": f"Bearer {sec.auth_token}", "Origin": "http://127.0.0.1:8765", "X-OSD": "1"}
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.post("/v2/projects", headers=headers, json={"name": "P", "root_path": str(ws_dir)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=headers, json={"title": "S"}).json()["id"]

        begins = 0

        def _trace(sql: str) -> None:
            nonlocal begins
            if sql.strip().upper().startswith("BEGIN"):
                begins += 1

        store.conn.set_trace_callback(_trace)
        try:
            inline_code = b"print('single-tx')\n"
            store.create_run("r_inline", project_id=pid, session_id=sid, title="Inline", lang="python", code=inline_code)
            assert begins == 1

            begins = 0
            big_code = b"x = 1\n" * (store.inline_limit // 5)
            assert len(big_code) > store.inline_limit
            store.create_run("r_disk", project_id=pid, session_id=sid, title="Disk", lang="python", code=big_code)
            assert begins == 2
        finally:
            store.conn.set_trace_callback(None)

        # Rollback atomicity: failed INSERT INTO run must roll back its inline blob row
        bad_code = b"print('rollback-orphan-check')\n"
        bad_sha = hashlib.sha256(bad_code).hexdigest()
        with pytest.raises(DbError):
            store.create_run("r_fail", project_id="nonexistent-pid", session_id=sid, title="Fail", lang="python", code=bad_code)
        assert store.fetchone("SELECT 1 FROM blob WHERE sha256 = ?", (bad_sha,)) is None


def test_store_find_ss_sharp_single_scan_and_tenant_isolation(tmp_path: Path) -> None:
    app, sec, _data_dir, ws_dir = _make_app(tmp_path)
    store = app.state.store
    headers = {"Authorization": f"Bearer {sec.auth_token}", "Origin": "http://127.0.0.1:8765", "X-OSD": "1"}
    ws1, ws2 = ws_dir / "s1", ws_dir / "s2"
    ws1.mkdir()
    ws2.mkdir()
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        p1 = client.post("/v2/projects", headers=headers, json={"name": "P1", "root_path": str(ws1)}).json()["id"]
        p2 = client.post("/v2/projects", headers=headers, json={"name": "P2", "root_path": str(ws2)}).json()["id"]
        s1 = client.post(f"/v2/projects/{p1}/sessions", headers=headers, json={"title": "S1"}).json()["id"]
        s2 = client.post(f"/v2/projects/{p2}/sessions", headers=headers, json={"title": "S2"}).json()["id"]

        store.append_item(s1, actor="user", kind="user_msg", data={"kind": "user_msg"}, text="GROẞE STRAẞE")
        store.append_item(s1, actor="user", kind="user_msg", data={"kind": "user_msg"}, text="Gross-Straße")
        store.append_item(s2, actor="user", kind="user_msg", data={"kind": "user_msg"}, text="GROẞE secret")

        sqls: list[str] = []
        store.conn.set_trace_callback(lambda sql: sqls.append(sql) if "FROM item" in sql or "FROM search" in sql else None)
        try:
            hits = store.search("strasse", project_id=p1)
            assert {r["text"] for r in hits} == {"GROẞE STRAẞE", "Gross-Straße"}
            assert len(sqls) == 2

            sqls.clear()
            hits_2 = store.search("ss", project_id=p1)
            assert {r["text"] for r in hits_2} == {"GROẞE STRAẞE", "Gross-Straße"}
            assert len(sqls) == 2

            hits_cross = store.search("grosse", project_id=p1)
            assert {r["text"] for r in hits_cross} == {"GROẞE STRAẞE"}
        finally:
            store.conn.set_trace_callback(None)


def test_list_project_artifacts_sql_pagination_guards(tmp_path: Path) -> None:
    app, sec, _data_dir, ws_dir = _make_app(tmp_path)
    ctx = app.state.ctx
    headers = {"Authorization": f"Bearer {sec.auth_token}", "Origin": "http://127.0.0.1:8765", "X-OSD": "1"}
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.post("/v2/projects", headers=headers, json={"name": "P", "root_path": str(ws_dir)}).json()["id"]
        for i in range(5):
            persist_project_artifact(
                ctx, project_id=pid, rel_path=f"f_{i}.csv", raw=f"v\n{i}\n".encode(), kind="table", title=f"F{i}", mime="text/csv"
            )

        # Unfiltered: NO has_more key (keeps client fallback contract exact)
        r_all = client.get(f"/v2/projects/{pid}/artifacts", headers=headers).json()
        assert len(r_all["items"]) == 5 and r_all["next"] is None and "has_more" not in r_all

        # Paginated: limit=3 returns has_more=True + next="3", page 2 returns 2 items + has_more=False
        p1 = client.get(f"/v2/projects/{pid}/artifacts?limit=3", headers=headers).json()
        assert len(p1["items"]) == 3 and p1["has_more"] is True and p1["next"] == "3"
        p2 = client.get(f"/v2/projects/{pid}/artifacts?limit=3&cursor=3", headers=headers).json()
        assert len(p2["items"]) == 2 and p2["has_more"] is False and p2["next"] is None
        assert {x["path"] for x in p1["items"]}.isdisjoint({x["path"] for x in p2["items"]})

        # Client-filtered call (q/content_type/origin): omits has_more so frontend filters client-side
        r_filt = client.get(f"/v2/projects/{pid}/artifacts?limit=3&q=f_1", headers=headers).json()
        assert len(r_filt["items"]) == 5 and "has_more" not in r_filt

        # Invalid cursor -> 400 invalid_cursor (required by files-index.ts recovery)
        for bad in ("abc", "-1"):
            resp = client.get(f"/v2/projects/{pid}/artifacts?limit=3&cursor={bad}", headers=headers)
            assert resp.status_code == 400 and resp.json()["error"]["code"] == "invalid_cursor"


def test_list_session_runs_opt_in_include_and_degradation(tmp_path: Path) -> None:
    app, sec, _data_dir, ws_dir = _make_app(tmp_path)
    store = app.state.store
    headers = {"Authorization": f"Bearer {sec.auth_token}", "Origin": "http://127.0.0.1:8765", "X-OSD": "1"}
    now_ms = int(time.time() * 1000)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.post("/v2/projects", headers=headers, json={"name": "P", "root_path": str(ws_dir)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=headers, json={"title": "S"}).json()["id"]
        store.create_run("r1", project_id=pid, session_id=sid, title="R1", lang="python", code=b"print(1)\n")
        store.create_run("r2", project_id=pid, session_id=sid, title="R2", lang="python", code=b"print(2)\n")
        out_sha = store.put_blob(b"ok-output\n")
        env_sha = store.put_blob(b"{}")
        bad_code_sha = store.put_blob(b"corrupt-me\n")
        with store.tx() as conn:
            conn.execute(
                "UPDATE run SET env_sha256 = ?, output_sha256 = ?, status = 'ok', result_digest = 'd1', ended_at = ? WHERE id = 'r1'",
                (env_sha, out_sha, now_ms),
            )
            conn.execute("UPDATE run SET code_sha256 = ? WHERE id = 'r2'", (bad_code_sha,))
            conn.execute("UPDATE blob SET inline = ? WHERE sha256 = ?", (b"tampered!!!", bad_code_sha))

        # Bare GET stays compact (no code/output)
        bare = client.get(f"/v2/sessions/{sid}/runs", headers=headers).json()["items"]
        assert len(bare) == 2 and all("code" not in r and "output" not in r for r in bare)

        # Opt-in ?include=code,output issues 1 FROM blob query and degrades ONLY corrupt run
        blob_q = 0
        store.conn.set_trace_callback(lambda sql: None)

        def _trace(sql: str) -> None:
            nonlocal blob_q
            if "FROM blob" in sql:
                blob_q += 1

        store.conn.set_trace_callback(_trace)
        try:
            full = client.get(f"/v2/sessions/{sid}/runs?include=code,output", headers=headers).json()["items"]
        finally:
            store.conn.set_trace_callback(None)
        assert blob_q == 1
        by_id = {r["id"]: r for r in full}
        assert by_id["r1"]["code"] == "print(1)\n" and by_id["r1"]["output"] == "ok-output\n"
        assert "code" not in by_id["r2"] and by_id["r2"]["output"] == ""


def test_verify_citation_pmid_single_efetch_and_guards(tmp_path: Path) -> None:
    from urllib.parse import parse_qs, urlsplit

    import pytest

    from openscidesk.connectors import ConnectorError, ConnectorHTTPError, HTTPResponse
    from openscidesk.connectors.pubmed_pmc import _EUTILS
    from openscidesk.connectors.unified_search import UnifiedScienceConnector

    calls: list[str] = []
    mode = ["ok"]

    def _transport(url: str, *, method: str = "GET", headers=None, body=None, timeout: float = 10.0) -> HTTPResponse:
        del method, headers, body, timeout
        calls.append(url)
        assert url.startswith(f"{_EUTILS}/efetch.fcgi?")
        if mode[0] == "empty":
            return HTTPResponse(status=200, text="<PubmedArticleSet/>")
        if mode[0] == "error_xml":
            return HTTPResponse(status=200, text="<eFetchResult><ERROR>busy</ERROR></eFetchResult>")
        if mode[0] == "http_400":
            return HTTPResponse(status=400, text="bad id")
        raw_id = parse_qs(urlsplit(url).query).get("id", ["12345"])[0].lstrip("0") or "12345"
        xml = (
            "<PubmedArticleSet><PubmedArticle><MedlineCitation>"
            f"<PMID Version='1'>{raw_id}</PMID>"
            "<Article><ArticleTitle>Test Paper</ArticleTitle>"
            "<Journal><Title>Nature Test</Title>"
            "<JournalIssue><PubDate><Year>2025</Year></PubDate></JournalIssue></Journal>"
            "</Article></MedlineCitation></PubmedArticle></PubmedArticleSet>"
        )
        return HTTPResponse(status=200, text=xml)

    conn = UnifiedScienceConnector(transport=_transport, cache=ConnectorResultCache(tmp_path / "cc.db"))

    # Invalid inputs issue 0 HTTP requests
    for bad in ("PMID: 12345", "0", "0000", "²", "١٢٣", "123 45"):
        res = conn.verify_citation("pmid", bad)
        assert res["exists"] is False and res.get("error") == "invalid_pmid"
    assert calls == []

    # Leading zeros + whitespace normalize to canonical "12345" via 1 efetch call (0 esearch)
    res_ok = conn.verify_citation("pmid", " 0012345 ")
    assert res_ok["exists"] is True and res_ok["verified"] is True and res_ok["pmid"] == "12345"
    assert len(calls) == 1
    res_cached = conn.verify_citation("pmid", "12345")
    assert res_cached.get("cached") is True and len(calls) == 1

    # Nonexistent PMID -> exists=False
    mode[0] = "empty"
    res_empty = conn.verify_citation("pmid", "99999999")
    assert res_empty["exists"] is False and res_empty["verified"] is False

    # <ERROR> XML raises ConnectorError and is NOT negatively cached
    mode[0] = "error_xml"
    with pytest.raises(ConnectorError):
        conn.verify_citation("pmid", "55555")
    mode[0] = "ok"
    assert conn.verify_citation("pmid", "55555")["exists"] is True

    # HTTP 400 raises ConnectorHTTPError and is NOT cached
    mode[0] = "http_400"
    with pytest.raises(ConnectorHTTPError):
        conn.verify_citation("pmid", "66666")


def test_verify_citation_doi_normalized_cache_key(tmp_path: Path) -> None:
    from openscidesk.connectors import HTTPResponse
    from openscidesk.connectors.unified_search import UnifiedScienceConnector

    calls: list[str] = []

    def _transport(url: str, *, method: str = "GET", headers=None, body=None, timeout: float = 10.0) -> HTTPResponse:
        del method, headers, body, timeout
        calls.append(url)
        return HTTPResponse(
            status=200,
            text=json.dumps(
                {
                    "message": {
                        "DOI": "10.1038/nature12373",
                        "title": ["Test DOI"],
                        "container-title": ["Nature"],
                        "issued": {"date-parts": [[2013]]},
                    }
                }
            ),
        )

    conn = UnifiedScienceConnector(transport=_transport, cache=ConnectorResultCache(tmp_path / "doi.db"))
    r1 = conn.verify_citation("doi", "https://doi.org/10.1038/NATURE12373.")
    assert r1["exists"] is True and len(calls) == 1
    r2 = conn.verify_citation("doi", "doi:10.1038/nature12373")
    assert r2["cached"] is True and r2["value"] == "doi:10.1038/nature12373" and len(calls) == 1
    r3 = conn.verify_citation("doi", "10.1038/nature12373")
    assert r3["cached"] is True and r3["value"] == "10.1038/nature12373" and len(calls) == 1


def test_export_redaction_reuses_preflight_hits_and_guards(monkeypatch) -> None:
    import pytest

    from openscidesk.export import bundle as bundle_mod
    from openscidesk.export import redact as redact_mod
    from openscidesk.export.repro import ArtifactRec, ExportData, ReportedVal, RunRec

    # 1) apply_hits rejects wrong-file / overlapping / out-of-bounds hits
    h_bad_file = redact_mod.Hit(
        file="other", offset=0, length=4, replace_offset=0, replace_length=4,
        rule="r", action="block", value_sha256="0" * 64, preview="x",
    )
    with pytest.raises(ValueError, match="file mismatch"):
        redact_mod.apply_hits("abcd", [h_bad_file], file="target")
    h1 = redact_mod.Hit(
        file="f", offset=0, length=3, replace_offset=0, replace_length=3,
        rule="r", action="block", value_sha256="0" * 64, preview="x",
    )
    h2 = redact_mod.Hit(
        file="f", offset=2, length=3, replace_offset=2, replace_length=3,
        rule="r", action="block", value_sha256="0" * 64, preview="x",
    )
    with pytest.raises(ValueError, match="overlapping"):
        redact_mod.apply_hits("abcdef", [h1, h2], file="f")

    # 2) Single scan_text pass per unique payload on build_bundle (incl. artifacts, env_lock, work/*)
    #    plus colliding env_sha256 safety and Latin-1 encoding preservation
    env_a = '{"env":"clean-a"}'
    env_b = '{"env":"secret sk-ant-api03-' + ("B" * 40) + '"}'
    shared_sha = "e" * 64
    r1 = RunRec(
        id="r1", project_id="p1", ledger_no=1, title="R1", lang="python", target="local",
        status="ok", kernel_id="k1", kernel_epoch=0, code_sha256="1" * 64,
        env_sha256=shared_sha, output_sha256="2" * 64, result_digest="d1",
        created_at=1000, ended_at=1001, code="x = 1\n", output="ok\n", env_lock=env_a,
        inputs=(), reported=(ReportedVal("v", "1.5", 1.5, "", None),),
    )
    r2 = RunRec(
        id="r2", project_id="p1", ledger_no=2, title="R2", lang="python", target="local",
        status="ok", kernel_id="k1", kernel_epoch=0, code_sha256="3" * 64,
        env_sha256=shared_sha, output_sha256="4" * 64, result_digest="d2",
        created_at=1002, ended_at=1003, code="y = 2\n", output="ok2\n", env_lock=env_b,
        inputs=(), reported=(),
    )
    latin_bytes = ("café sk-ant-api03-" + ("C" * 40) + "\n").encode("latin-1")
    art = ArtifactRec(
        id="a1", version_id="v1", path="notes.txt", kind="note", title="Note",
        mime="text/plain", sha256="5" * 64, size=len(latin_bytes), data=latin_bytes,
        run_id="r1", meta={},
    )
    data = ExportData(
        project_id="p1", project_name="Proj", title="Title",
        runs=(r1, r2), artifacts=(art,), body_markdown="clean body",
    )
    inputs = {"input.csv": b"col\nval\n"}

    scan_calls: list[str] = []
    orig_scan = redact_mod.scan_text

    def _spy_scan(text: str, *, file: str = "<text>"):
        scan_calls.append(file)
        return orig_scan(text, file=file)

    monkeypatch.setattr(redact_mod, "scan_text", _spy_scan)
    monkeypatch.setattr(bundle_mod, "redact_text", lambda t, *, file="<text>", keep=(): redact_mod.apply_hits(t, _spy_scan(t, file=file), file=file, keep=keep))

    res = bundle_mod.build_bundle(data, include_inputs=True, inputs=inputs)
    assert res.size > 0
    # Artifacts and work/* scanned exactly ONCE (no duplicate scan after preflight)
    assert scan_calls.count("artifacts/notes.txt") == 1
    assert scan_calls.count("work/input.csv") == 1
    # Colliding env_sha256 with distinct env_lock still redacts the secret run
    clean_d, _, _ = bundle_mod.redact_export_data(data)
    assert "sk-ant-api03-" not in (clean_d.runs[1].env_lock or "")
    assert "café".encode("latin-1") in clean_d.artifacts[0].data
    assert b"sk-ant-api03-" not in clean_d.artifacts[0].data
