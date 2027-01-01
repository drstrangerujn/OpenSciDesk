"""Regression tests for OpenSciDesk v1.0 O21 Wire-Contract Hardening."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any

import msgspec
import pytest
from starlette.testclient import TestClient

from openscidesk import v1_app
from openscidesk.api.app import create_app
from openscidesk.api.context import WsHub
from openscidesk.api.http_util import validate_rel_path
from openscidesk.api.security import ApiHttpError, SecurityConfig
from openscidesk.api.ws import (
    SERVER_FRAME_DECODER,
    CaughtUp,
    Cursor,
    Error,
    Event,
    Hello,
    Live,
    State,
    Sub,
    Welcome,
)
from openscidesk.api.ws_pump import LIVE_MAX_BYTES, MAX_LIVE_BUFFERS, WsPump, u16_len
from openscidesk.control.events import AssistantMsg, TurnEnd
from openscidesk.control.ledger import append_item, now_ms, read_items
from openscidesk.runtime.ports import LlmEvent, LlmRequest
from openscidesk.store import StoreDB

BASE_URL = "http://127.0.0.1:8765"
WS_URL = "ws://127.0.0.1:8765/v2/ws"
ORIGIN = BASE_URL
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _sec() -> SecurityConfig:
    return SecurityConfig(
        auth_token="test-o21-wire-token-0123456789abcdef",
        launch_token="test-o21-launch-token-0123456789abcdef",
        server_port=8765,
    )


def _hdr(sec: SecurityConfig, *, mutate: bool = False) -> dict[str, str]:
    h = {"Authorization": f"Bearer {sec.auth_token}", "Origin": ORIGIN}
    if mutate:
        h["X-OSD"] = "1"
    return h


class _QuickLlm:
    is_local = True

    async def stream(self, req: LlmRequest):
        yield LlmEvent(kind="text", text="Done.")
        yield LlmEvent(kind="end", usage=(10, 5, 0), stop="end")

    async def json(
        self, req: LlmRequest, schema: dict[str, Any]
    ) -> tuple[bytes, LlmEvent]:
        return b"{}", LlmEvent(kind="end", usage=(10, 5, 0), stop="end")

    def count(self, req: LlmRequest) -> int:
        return 10


class _FakeWs:
    def __init__(self, incoming: list[str] | None = None) -> None:
        self.inbox: asyncio.Queue[str] = asyncio.Queue()
        for raw in incoming or ():
            self.inbox.put_nowait(raw)
        self.sent: list[str] = []
        self.closed_with: tuple[int, str] | None = None

    async def send_text(self, data: str) -> None:
        self.sent.append(data)

    async def receive_text(self) -> str:
        return await self.inbox.get()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed_with = (code, reason)

    def decoded(self) -> list[Any]:
        return [SERVER_FRAME_DECODER.decode(r) for r in self.sent]


# ---------------------------------------------------------------------------
# 1. ProjectCreate.root_path & ProjectPatch.root_path
# ---------------------------------------------------------------------------


def test_o21_project_create_and_patch_root_path(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    real_dir = tmp_path / "repaired_dir"
    not_a_dir = tmp_path / "plain_file.txt"
    ws.mkdir()
    real_dir.mkdir()
    not_a_dir.write_text("file", encoding="utf-8")

    sec = _sec()
    app = v1_app.build_v1_app(data_dir=tmp_path / "dd", workspace=ws, security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)

        # ProjectCreate rejects empty, whitespace, and relative paths with 422.
        for bad_root in ("", "   ", "relative/path", ".", "./sub"):
            r_bad = client.post(
                "/v2/projects",
                headers=hdr_w,
                json={"name": "BadRoot", "root_path": bad_root},
            )
            assert r_bad.status_code == 422, (bad_root, r_bad.text)
            assert r_bad.json()["error"]["code"] == "validation_error"

        # ProjectCreate allows v063:// synthetic URI and non-existent absolute path.
        r_v063 = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "Legacy", "root_path": "v063://project/p_legacy"},
        )
        assert r_v063.status_code == 201, r_v063.text
        pid = r_v063.json()["id"]

        r_future = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "FutureAbs", "root_path": str(tmp_path / "not_created_yet")},
        )
        assert r_future.status_code == 201, r_future.text

        # ProjectPatch rejects synthetic URI, empty, relative, nonexistent, and non-dir with 422.
        for bad_patch in (
            "",
            "   ",
            "v063://project/still_bad",
            "rel/path",
            str(tmp_path / "missing_dir"),
            str(not_a_dir),
        ):
            r_pbad = client.patch(
                f"/v2/projects/{pid}",
                headers=hdr_w,
                json={"root_path": bad_patch},
            )
            assert r_pbad.status_code == 422, (bad_patch, r_pbad.text)
            assert r_pbad.json()["error"]["code"] == "validation_error"

        # Create a session under the project to test active turn / kernel / cell guards.
        sid = client.post(
            f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S1"}
        ).json()["id"]

        # Active running turn blocks PATCH root_path with 409 turn_active.
        stamp = now_ms()
        with app.state.store.tx() as db:
            db.execute(
                """INSERT INTO turn
                   (id, session_id, ordinal, origin, status, model, started_at)
                   VALUES ('t_block', ?, 1, 'user', 'running', 'test-model', ?)""",
                (sid, stamp),
            )
        r_turn_block = client.patch(
            f"/v2/projects/{pid}",
            headers=hdr_w,
            json={"root_path": str(real_dir)},
        )
        assert r_turn_block.status_code == 409
        assert r_turn_block.json()["error"]["code"] == "turn_active"

        # Mark turn done; active kernel still blocks PATCH root_path with 409 turn_active.
        with app.state.store.tx() as db:
            db.execute(
                "UPDATE turn SET status = 'done', ended_at = ? WHERE id = 't_block'",
                (stamp + 10,),
            )
        ctx = app.state.ctx
        ctx.active_kernels.add(f"k_{sid}_python")
        try:
            r_kern_block = client.patch(
                f"/v2/projects/{pid}",
                headers=hdr_w,
                json={"root_path": str(real_dir)},
            )
            assert r_kern_block.status_code == 409
            assert r_kern_block.json()["error"]["code"] == "turn_active"
        finally:
            ctx.active_kernels.discard(f"k_{sid}_python")

        # Active cell session also blocks PATCH root_path with 409 turn_active.
        ctx.active_cell_sessions.add(sid)
        try:
            r_cell_block = client.patch(
                f"/v2/projects/{pid}",
                headers=hdr_w,
                json={"root_path": str(real_dir)},
            )
            assert r_cell_block.status_code == 409
            assert r_cell_block.json()["error"]["code"] == "turn_active"
        finally:
            ctx.active_cell_sessions.discard(sid)

        # Once idle, PATCH repairs v063:// project to resolved local directory.
        r_ok = client.patch(
            f"/v2/projects/{pid}",
            headers=hdr_w,
            json={"root_path": str(real_dir)},
        )
        assert r_ok.status_code == 200, r_ok.text
        assert r_ok.json()["root_path"] == str(real_dir.resolve())

        # File listing now works on the repaired project.
        r_files = client.get(f"/v2/projects/{pid}/files", headers=hdr_r)
        assert r_files.status_code == 200


# ---------------------------------------------------------------------------
# 2. Live.off UTF-16, lone surrogates, truncation jumps, WsHub LRU persistence,
#    AssistantMsg live reset, and WS session_info (not_found, cursor_ahead, State)
# ---------------------------------------------------------------------------


def test_o21_live_utf16_surrogates_truncation_and_wshub_lru_offset(
    tmp_path: Path,
) -> None:
    assert u16_len("a😀") == 3
    assert u16_len("hello") == 5
    assert u16_len("\ud800") == 1

    store = StoreDB(tmp_path / "live.db")
    stamp = now_ms()
    with store.tx() as db:
        db.execute(
            "INSERT INTO project (id, name, root_path, created_at) VALUES ('p1', 'P', ?, ?)",
            (str(tmp_path), stamp),
        )
        db.execute(
            """INSERT INTO session (id, project_id, kind, origin, readonly, title, created_at, updated_at)
               VALUES ('s1', 'p1', 'chat', 'v1', 0, 'S1', ?, ?)""",
            (stamp, stamp),
        )

    async def _run() -> None:
        # 2a. UTF-16 offsets with emoji and lone surrogates (no UnicodeEncodeError).
        ws = _FakeWs()
        pump = WsPump(ws, boot_id="b1", db=store.conn)
        pump.subscribe("s1", 0)
        await pump.flush_once()
        ws.sent.clear()

        pump.push_live("s1", "st_emoji", "a😀")
        await pump.flush_once()
        pump.push_live("s1", "st_emoji", "X\ud800Y")
        await pump.flush_once()
        pump.push_live("s1", "st_emoji", "Z")
        await pump.flush_once()

        lives = [f for f in ws.decoded() if isinstance(f, Live)]
        assert len(lives) == 3
        assert lives[0].off == 0 and lives[0].text == "a😀"
        assert lives[1].off == 3 and lives[1].text == "X?Y"
        assert lives[2].off == 6 and lives[2].text == "Z"

        # 2b. Truncation jump preserves exact UTF-16 offset for emoji chunks.
        ws.sent.clear()
        chunk_emoji = "😀" * 10_000  # 40,000 UTF-8 bytes, 20,000 UTF-16 units
        pump.push_live("s1", "st_trunc", chunk_emoji)
        pump.push_live("s1", "st_trunc", chunk_emoji)  # total 80,000 bytes, 40,000 units
        await pump.flush_once()
        pump.push_live("s1", "st_trunc", "AFTER")
        await pump.flush_once()

        t_lives = [
            f for f in ws.decoded() if isinstance(f, Live) and f.stream == "st_trunc"
        ]
        assert len(t_lives) == 2
        assert t_lives[0].off == 0
        assert len(t_lives[0].text.encode("utf-8")) <= LIVE_MAX_BYTES
        assert t_lives[1].off == 40_000
        assert t_lives[1].text == "AFTER"

        # 2c. WsHub preserves per-stream UTF-16 offset across WsPump LRU eviction.
        ws_hub = WsHub()
        ws2 = _FakeWs()
        pump2 = WsPump(ws2, boot_id="b1", db=store.conn)
        ws_hub.register(pump2)
        pump2.subscribe("s1", 0)
        await pump2.flush_once()
        ws2.sent.clear()

        ws_hub.push_live("s1", "target_stream", "a😀")
        await pump2.flush_once()
        ws2.sent.clear()

        # Flood > MAX_LIVE_BUFFERS other streams to force LRU eviction of target_stream.
        for i in range(MAX_LIVE_BUFFERS + 15):
            ws_hub.push_live("s1", f"noise_{i}", "n")
        assert ("s1", "target_stream") not in pump2._live

        ws_hub.push_live("s1", "target_stream", "NEXT")
        await pump2.flush_once()
        resumed = [
            f
            for f in ws2.decoded()
            if isinstance(f, Live) and f.stream == "target_stream"
        ]
        assert len(resumed) == 1
        assert resumed[0].off == 3
        assert resumed[0].text == "NEXT"

        ws_hub.finish_live("s1", "target_stream")
        assert ("s1", "target_stream") not in ws_hub._live_offsets

    asyncio.run(_run())
    store.close()


def test_o21_no_duplicate_live_after_assistant_msg_but_allows_later_step(
    tmp_path: Path,
) -> None:
    store = StoreDB(tmp_path / "live_reset.db")
    stamp = now_ms()
    with store.tx() as db:
        db.execute(
            "INSERT INTO project (id, name, root_path, created_at) VALUES ('p1', 'P', ?, ?)",
            (str(tmp_path), stamp),
        )
        db.execute(
            """INSERT INTO session (id, project_id, kind, origin, readonly, title, created_at, updated_at)
               VALUES ('s1', 'p1', 'chat', 'v1', 0, 'S1', ?, ?)""",
            (stamp, stamp),
        )
        db.execute(
            """INSERT INTO turn (id, session_id, ordinal, origin, status, model, started_at)
               VALUES ('t1', 's1', 1, 'user', 'running', 'm', ?)""",
            (stamp,),
        )

    async def _run() -> None:
        ws = _FakeWs()
        pump = WsPump(ws, boot_id="b1", db=store.conn)
        pump.subscribe("s1", 0)
        await pump.flush_once()
        ws.sent.clear()

        # Stream pre-tool text, then commit AssistantMsg before flush_once drains live.
        pump.push_live("s1", "t1", "Pre-tool commentary")
        append_item(
            store.conn,
            "s1",
            "assistant",
            AssistantMsg(partial=False),
            turn_id="t1",
            text="Pre-tool commentary",
        )
        pump.notify("s1")
        await pump.flush_once()

        frames1 = ws.decoded()
        assert any(
            isinstance(f, Event) and isinstance(f.item.data, AssistantMsg)
            for f in frames1
        )
        # Buffered pre-tool live text must NOT be emitted redundantly after AssistantMsg.
        assert not any(isinstance(f, Live) for f in frames1)

        # Subsequent streaming in the SAME turn (after tool execution) MUST still deliver.
        ws.sent.clear()
        pump.push_live("s1", "t1", "Post-tool final answer")
        await pump.flush_once()
        frames2 = ws.decoded()
        lives2 = [f for f in frames2 if isinstance(f, Live)]
        assert len(lives2) == 1 and lives2[0].text == "Post-tool final answer"

        # TurnEnd finishes the stream permanently.
        ws.sent.clear()
        append_item(
            store.conn,
            "s1",
            "system",
            TurnEnd(status="done"),
            turn_id="t1",
        )
        pump.notify("s1")
        await pump.flush_once()
        ws.sent.clear()
        pump.push_live("s1", "t1", "Must be dropped after TurnEnd")
        await pump.flush_once()
        assert not any(isinstance(f, Live) for f in ws.decoded())

    asyncio.run(_run())
    store.close()


def test_o21_ws_session_info_not_found_cursor_ahead_and_initial_state(
    tmp_path: Path,
) -> None:
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    sec = _sec()
    store = StoreDB(tmp_path / "ws_info.db")
    app = create_app(store, security=sec, llm=_QuickLlm())

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_w = _hdr(sec, mutate=True)
        pid = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "WsProj", "root_path": str(ws_dir)},
        ).json()["id"]
        sid = client.post(
            f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "Main"}
        ).json()["id"]

        # Seed active turn, open auto_run, pending approval, and busy kernel.
        stamp = now_ms()
        with store.tx() as db:
            db.execute(
                """INSERT INTO auto_run
                   (id, session_id, goal, done_when, state, reason, max_steps, max_tokens,
                    max_active_ms, heartbeat_at, created_at)
                   VALUES ('ar_1', ?, 'g', 'd', 'paused', 'user_paused', 5, 10000, 60000, ?, ?)""",
                (sid, stamp, stamp),
            )
            db.execute(
                """INSERT INTO turn
                   (id, session_id, ordinal, origin, status, model, started_at)
                   VALUES ('t_live1', ?, 1, 'user', 'running', 'm', ?)""",
                (sid, stamp),
            )
            db.execute(
                """INSERT INTO approval
                   (id, project_id, session_id, turn_id, trigger, rule, summary,
                    action, action_sha256, status, scope, created_at)
                   VALUES ('ap_1', ?, ?, 't_live1', 'tool', 'tool:x', 'Allow?', '{}', ?, 'pending', 'once', ?)""",
                (pid, sid, "a" * 64, stamp),
            )
            append_item(db, sid, "assistant", AssistantMsg(), turn_id="t_live1", text="hi")
        app.state.ctx.active_kernels.add(f"k_{sid}_python")

        ws_headers = {
            "Origin": ORIGIN,
            "Authorization": f"Bearer {sec.auth_token}",
        }
        try:
            with client.websocket_connect(WS_URL, headers=ws_headers) as ws:
                # 1) Hello with unknown session -> not_found error, not subscribed.
                ws.send_text(
                    msgspec.json.encode(
                        Hello(proto=2, subs=[Cursor("s_does_not_exist", 0)])
                    ).decode("utf-8")
                )
                welcome = SERVER_FRAME_DECODER.decode(ws.receive_text())
                assert isinstance(welcome, Welcome)
                err_nf = SERVER_FRAME_DECODER.decode(ws.receive_text())
                assert isinstance(err_nf, Error)
                assert err_nf.code == "not_found"
                assert err_nf.session_id == "s_does_not_exist"

                # 2) Sub with cursor ahead of last_seq (last_seq == 1) -> cursor_ahead error.
                ws.send_text(
                    msgspec.json.encode(Sub(session_id=sid, after=50)).decode("utf-8")
                )
                err_ca = SERVER_FRAME_DECODER.decode(ws.receive_text())
                assert isinstance(err_ca, Error)
                assert err_ca.code == "cursor_ahead"
                assert err_ca.session_id == sid

                # 3) Valid Sub(after=0) -> Event + CaughtUp + initial State!
                ws.send_text(
                    msgspec.json.encode(Sub(session_id=sid, after=0)).decode("utf-8")
                )
                seen: list[Any] = []
                for _ in range(5):
                    frame = SERVER_FRAME_DECODER.decode(ws.receive_text())
                    seen.append(frame)
                    if isinstance(frame, State):
                        break
                assert any(isinstance(f, Event) and f.seq == 1 for f in seen)
                assert any(isinstance(f, CaughtUp) and f.seq == 1 for f in seen)
                states = [f for f in seen if isinstance(f, State)]
                assert len(states) == 1
                st = states[0]
                assert st.session_id == sid
                assert st.turn == "t_live1"
                assert st.auto == "paused"
                assert st.kernel == "busy"
                assert st.pending == 1
        finally:
            app.state.ctx.active_kernels.discard(f"k_{sid}_python")

    store.close()


# ---------------------------------------------------------------------------
# 3. validate_rel_path no longer trims trailing whitespace
# ---------------------------------------------------------------------------


def test_o21_validate_rel_path_does_not_trim_trailing_space(tmp_path: Path) -> None:
    assert validate_rel_path("a.txt ") == "a.txt "
    for bad in ("", "   ", "/abs.txt", "a/../b", "a\\b", "a\x00b", "c:d"):
        with pytest.raises(ApiHttpError) as ei:
            validate_rel_path(bad)
        assert ei.value.status_code == 400

    ws_dir = tmp_path / "ws_files"
    ws_dir.mkdir()
    orig = ws_dir / "a.txt"
    orig.write_bytes(b"original-content")

    sec = _sec()
    app = v1_app.build_v1_app(data_dir=tmp_path / "dd", workspace=ws_dir, security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        pid = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "FileProj", "root_path": str(ws_dir)},
        ).json()["id"]

        r_exact = client.get(
            f"/v2/projects/{pid}/file", params={"path": "a.txt"}, headers=hdr_r
        )
        assert r_exact.status_code == 200
        etag = r_exact.headers["etag"]

        # GET with trailing space must NOT return a.txt.
        r_get_sp = client.get(
            f"/v2/projects/{pid}/file", params={"path": "a.txt "}, headers=hdr_r
        )
        assert r_get_sp.status_code == 404

        # DELETE with trailing space must NOT delete a.txt (even with a.txt's ETag!).
        r_del_sp = client.delete(
            f"/v2/projects/{pid}/file",
            params={"path": "a.txt "},
            headers={**hdr_w, "If-Match": etag},
        )
        assert r_del_sp.status_code == 404
        assert orig.read_bytes() == b"original-content"

        # PUT with trailing space must NOT overwrite a.txt.
        r_put_sp = client.put(
            f"/v2/projects/{pid}/file",
            params={"path": "a.txt "},
            headers=hdr_w,
            content=b"space-file",
        )
        assert r_put_sp.status_code == 200
        assert orig.read_bytes() == b"original-content"
        assert (ws_dir / "a.txt ").read_bytes() == b"space-file"


# ---------------------------------------------------------------------------
# 4. Artifacts mime validation, cross-project session guard, Blob Cache-Control + 304
# ---------------------------------------------------------------------------


def test_o21_artifacts_mime_cross_project_session_and_blob_304(tmp_path: Path) -> None:
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()

    sec = _sec()
    app = v1_app.build_v1_app(data_dir=tmp_path / "dd", workspace=ws1, security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        p1 = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "P1", "root_path": str(ws1)},
        ).json()["id"]
        p2 = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "P2", "root_path": str(ws2)},
        ).json()["id"]
        s2 = client.post(
            f"/v2/projects/{p2}/sessions", headers=hdr_w, json={"title": "P2Chat"}
        ).json()["id"]

        # Reject invalid MIMEs (CR/LF injection, non-ASCII, malformed) with 422.
        for bad_mime in (
            "image/png\r\nX-Injected: yes",
            "image/png\n",
            "text/pl\u00e4in",
            "not-a-mime",
            "image/",
            "",
        ):
            r_bm = client.post(
                f"/v2/projects/{p1}/artifacts",
                headers=hdr_w,
                json={
                    "path": "bad.bin",
                    "mime": bad_mime,
                    "content_text": "hello",
                },
            )
            assert r_bm.status_code == 422, (bad_mime, r_bm.text)
            assert r_bm.json()["error"]["code"] == "validation_error"

        # Reject cross-project session_id and missing session_id with 422.
        for bad_sid in (s2, "s_nonexistent"):
            r_xs = client.post(
                f"/v2/projects/{p1}/artifacts",
                headers=hdr_w,
                json={
                    "path": "cross.txt",
                    "mime": "text/plain",
                    "content_text": "secret",
                    "session_id": bad_sid,
                },
            )
            assert r_xs.status_code == 422, (bad_sid, r_xs.text)
            assert r_xs.json()["error"]["code"] == "validation_error"
        # Confirm p2's session received zero items.
        assert read_items(app.state.store.conn, s2, after=0, limit=50) == []

        # Create valid artifact with parameterized MIME and verify blob Cache-Control & 304.
        r_ok = client.post(
            f"/v2/projects/{p1}/artifacts",
            headers=hdr_w,
            json={
                "path": "fig.png",
                "kind": "figure",
                "mime": 'image/png; charset="utf-8"',
                "content_b64": base64.b64encode(_TINY_PNG).decode("ascii"),
            },
        )
        assert r_ok.status_code == 201, r_ok.text
        sha = r_ok.json()["version"]["sha256"]

        r_blob = client.get(f"/v2/blobs/{sha}", headers=hdr_r)
        assert r_blob.status_code == 200
        assert r_blob.content == _TINY_PNG
        assert r_blob.headers["cache-control"] == "private, no-cache"
        assert r_blob.headers["etag"] == f'"{sha}"'

        # If-None-Match matching variants all return 304 with empty body + private, no-cache.
        for inm in (
            f'"{sha}"',
            f'W/"{sha}"',
            "*",
            f'"other", W/"{sha}"',
        ):
            r_304 = client.get(
                f"/v2/blobs/{sha}",
                headers={**hdr_r, "If-None-Match": inm},
            )
            assert r_304.status_code == 304, (inm, r_304.status_code)
            assert r_304.content == b""
            assert r_304.headers["etag"] == f'"{sha}"'
            assert r_304.headers["cache-control"] == "private, no-cache"

        # Non-matching If-None-Match returns 200 with content.
        r_miss = client.get(
            f"/v2/blobs/{sha}",
            headers={**hdr_r, "If-None-Match": '"0000"'},
        )
        assert r_miss.status_code == 200
        assert r_miss.content == _TINY_PNG

        # Missing blob with If-None-Match: * still returns 404.
        r_404 = client.get(
            f"/v2/blobs/{'0' * 64}",
            headers={**hdr_r, "If-None-Match": "*"},
        )
        assert r_404.status_code == 404


# ---------------------------------------------------------------------------
# 5. create_turn idempotency after attachment edit/delete, cancel_turn orphan TurnEnd,
#    and patch_settings rejecting auto_model:*
# ---------------------------------------------------------------------------


def test_o21_turn_idempotency_orphan_cancel_and_auto_model_settings(
    tmp_path: Path,
) -> None:
    ws_dir = tmp_path / "ws_turns"
    ws_dir.mkdir()
    att_file = ws_dir / "cohort.csv"
    att_file.write_text("id,val\n1,10\n", encoding="utf-8")

    sec = _sec()
    store = StoreDB(tmp_path / "turns.db")
    app = create_app(store, security=sec, llm=_QuickLlm(), default_model="local-test")

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        pid = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "TurnsP", "root_path": str(ws_dir)},
        ).json()["id"]
        sid = client.post(
            f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "Chat"}
        ).json()["id"]

        # 5a. Initial turn with attachment + Idempotency-Key -> 202.
        req_body = {"text": "Analyze cohort", "attachments": ["cohort.csv"]}
        r1 = client.post(
            f"/v2/sessions/{sid}/turns",
            headers={**hdr_w, "Idempotency-Key": "idem-att-o21"},
            json=req_body,
        )
        assert r1.status_code == 202, r1.text
        turn_id = r1.json()["id"]

        # Edit attachment file -> in-memory idempotent replay still returns 200!
        att_file.write_text("id,val\n1,999\n2,888\n", encoding="utf-8")
        r_edit = client.post(
            f"/v2/sessions/{sid}/turns",
            headers={**hdr_w, "Idempotency-Key": "idem-att-o21"},
            json=req_body,
        )
        assert r_edit.status_code == 200, r_edit.text
        assert r_edit.json()["id"] == turn_id

        # Delete attachment file -> in-memory idempotent replay still returns 200!
        att_file.unlink()
        r_del = client.post(
            f"/v2/sessions/{sid}/turns",
            headers={**hdr_w, "Idempotency-Key": "idem-att-o21"},
            json=req_body,
        )
        assert r_del.status_code == 200, r_del.text
        assert r_del.json()["id"] == turn_id

        # Simulate restart (clear in-memory idempotency_hashes) with attachment still deleted -> 200!
        app.state.ctx.idempotency_hashes.clear()
        r_restart = client.post(
            f"/v2/sessions/{sid}/turns",
            headers={**hdr_w, "Idempotency-Key": "idem-att-o21"},
            json=req_body,
        )
        assert r_restart.status_code == 200, r_restart.text
        assert r_restart.json()["id"] == turn_id

        # After restart, mismatched text / attachments / model -> 409 idempotency_conflict!
        for bad_body in (
            {"text": "Different prompt", "attachments": ["cohort.csv"]},
            {"text": "Analyze cohort", "attachments": ["other.csv"]},
            {"text": "Analyze cohort", "attachments": []},
            {"text": "Analyze cohort", "attachments": ["cohort.csv"], "model": "other-m"},
        ):
            r_conf = client.post(
                f"/v2/sessions/{sid}/turns",
                headers={**hdr_w, "Idempotency-Key": "idem-att-o21"},
                json=bad_body,
            )
            assert r_conf.status_code == 409, (bad_body, r_conf.text)
            assert r_conf.json()["error"]["code"] == "idempotency_conflict"

        # 5b. Orphaned DB running turn cancelled -> updates row AND appends TurnEnd(cancelled).
        sid2 = client.post(
            f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "Orphan"}
        ).json()["id"]
        stamp = now_ms()
        with store.tx() as db:
            db.execute(
                """INSERT INTO turn
                   (id, session_id, ordinal, origin, status, model, started_at)
                   VALUES ('t_orphan_1', ?, 1, 'user', 'running', 'local-test', ?)""",
                (sid2, stamp),
            )
        r_cancel = client.post("/v2/turns/t_orphan_1/cancel", headers=hdr_w)
        assert r_cancel.status_code == 200, r_cancel.text
        assert r_cancel.json()["status"] == "cancelled"
        assert r_cancel.json()["stop_reason"] == "user_cancelled"
        assert r_cancel.json()["ended_at"] is not None

        items = read_items(store.conn, sid2, after=0, limit=50)
        turn_ends = [
            it
            for it in items
            if it.turn_id == "t_orphan_1" and isinstance(it.data, TurnEnd)
        ]
        assert len(turn_ends) == 1
        assert turn_ends[0].actor == "system"
        assert turn_ends[0].data.status == "cancelled"
        assert turn_ends[0].data.stop_reason == "user_cancelled"

        # Second cancel is idempotent and does NOT emit a duplicate TurnEnd.
        r_cancel2 = client.post("/v2/turns/t_orphan_1/cancel", headers=hdr_w)
        assert r_cancel2.status_code == 200
        items2 = read_items(store.conn, sid2, after=0, limit=50)
        assert (
            len(
                [
                    it
                    for it in items2
                    if it.turn_id == "t_orphan_1" and isinstance(it.data, TurnEnd)
                ]
            )
            == 1
        )

        # 5c. PATCH /v2/settings rejects reserved auto_model:* keys with 422 (atomically).
        r_set_bad = client.patch(
            "/v2/settings",
            headers=hdr_w,
            json={"auto_model:ar_123": "gpt-5", "ui_theme": "dark"},
        )
        assert r_set_bad.status_code == 422, r_set_bad.text
        assert r_set_bad.json()["error"]["code"] == "validation_error"
        assert "auto_model:" in r_set_bad.json()["error"]["message"]
        # Confirm neither key was persisted.
        r_get_set = client.get("/v2/settings", headers=hdr_r)
        assert "ui_theme" not in r_get_set.json()["settings"]
        assert (
            store.fetchone("SELECT key FROM setting WHERE key = 'auto_model:ar_123'")
            is None
        )

    store.close()
