"""Tests for OpenSciDesk v1.0 W0+W1A Server Foundations (O20a P2/P3 + O20b G1-G7, G9, G10 + W0)."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route
from starlette.testclient import TestClient

import openscidesk
import openscidesk.v1_app as v1_app
from openscidesk.api.app import create_app, remove_server_json, run_server, write_server_json
from openscidesk.api.cell_exec import _RunCellHost, execute_cell_run
from openscidesk.api.security import DEFAULT_ALLOWED_HOSTS, SecurityConfig
from openscidesk.control.events import Note
from openscidesk.control.ledger import read_items
from openscidesk.control.turns import RestrictedProjectError, TurnBudget, TurnLoop, TurnRequest
from openscidesk.runtime.llm.client import MultiProviderLlm, ProviderConfig
from openscidesk.runtime.ports import (
    CellEvent,
    CellHost,
    CredentialStoreError,
    LlmEvent,
    LlmRequest,
    Price,
    SandboxSpec,
    VarInfo,
)
from openscidesk.store import DataDirLock, StoreDB

ROOT = Path(__file__).resolve().parents[1]
BASE_URL = "http://127.0.0.1:8765"
ORIGIN = "http://127.0.0.1:8765"


def _sec() -> SecurityConfig:
    return SecurityConfig(auth_token="w1a-bearer-tok", launch_token="w1a-launch-tok")


def _hdr(sec: SecurityConfig, *, mutate: bool = False) -> dict[str, str]:
    h = {"Authorization": f"Bearer {sec.auth_token}", "Origin": ORIGIN}
    if mutate:
        h["X-OSD"] = "1"
    return h


def _seed_project_session(
    store: StoreDB, ws: Path, *, data_class: str = "normal"
) -> tuple[str, str]:
    with store.tx() as db:
        db.execute(
            "INSERT INTO project (id, name, root_path, data_class, created_at) VALUES (?, ?, ?, ?, 1000)",
            ("p_1", "Proj", str(ws), data_class),
        )
        db.execute(
            "INSERT INTO session (id, project_id, kind, origin, readonly, title, last_seq, created_at, updated_at) "
            "VALUES (?, ?, 'chat', 'v1', 0, 'Chat', 0, 1000, 1000)",
            ("s_1", "p_1"),
        )
    return "p_1", "s_1"


# ---------------------------------------------------------------------------
# Task 1 — O20a P2-1: Mid-retry restricted project flip propagates immediately
# ---------------------------------------------------------------------------


class _HttpStatusErr(RuntimeError):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.headers = {}
        self.body = b"rate limited"


class _Retry429Transport:
    def __init__(self, on_first_attempt: Any = None) -> None:
        self.calls = 0
        self._on_first = on_first_attempt

    def stream_bytes(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes,
        timeout_s: float,
    ) -> AsyncIterator[bytes]:
        self.calls += 1
        if self.calls == 1:
            if callable(self._on_first):
                self._on_first()
            raise _HttpStatusErr(429)

        async def _gen() -> AsyncIterator[bytes]:
            yield b'data: {"choices":[{"delta":{"content":"should-not-happen"}}]}\n\n'
            yield b"data: [DONE]\n\n"

        return _gen()


def test_o20a_p2_mid_retry_restricted_flip_aborts_immediately_without_retry(
    tmp_path: Path,
) -> None:
    store = StoreDB(tmp_path / "db.sqlite")
    ws = tmp_path / "ws"
    ws.mkdir()
    pid, sid = _seed_project_session(store, ws, data_class="normal")

    def _flip_restricted() -> None:
        with store.tx() as db:
            db.execute("UPDATE project SET data_class = 'restricted' WHERE id = ?", (pid,))

    transport = _Retry429Transport(on_first_attempt=_flip_restricted)

    async def _no_sleep(_s: float) -> None:
        return None

    llm = MultiProviderLlm(
        transport,
        {
            "cloud": ProviderConfig(
                name="cloud",
                kind="openai_chat",
                base_url="https://api.example.com",
                api_key="tok-cloud",
                models=("cloud-model",),
            )
        },
        default_provider="cloud",
        max_retries=2,
        sleep=_no_sleep,
    )

    loop = TurnLoop(
        store.conn,
        llm,
        default_model="cloud/cloud-model",
        provider="cloud",
    )

    # 1. Direct run_turn: attempt 0 hits 429 & flips project restricted; retry before_attempt blocks!
    outcome = asyncio.run(
        loop.run_turn(
            TurnRequest(session_id=sid, prompt="hello", origin="user"),
            TurnBudget(),
        )
    )
    assert transport.calls == 1, "Retry must NOT open transport after project flipped to restricted"
    assert outcome.status == "failed"
    assert outcome.stop_reason == "restricted_project"

    # 2. Direct MultiProviderLlm.stream: before_attempt exception propagates unwrapped (not LlmClientError)
    transport2 = _Retry429Transport()
    llm2 = MultiProviderLlm(
        transport2,
        {
            "cloud": ProviderConfig(
                name="cloud",
                kind="openai_chat",
                base_url="https://api.example.com",
                api_key="tok-cloud",
            )
        },
        default_provider="cloud",
        max_retries=2,
        sleep=_no_sleep,
    )
    attempts_seen = 0

    def _guard() -> None:
        nonlocal attempts_seen
        attempts_seen += 1
        if attempts_seen >= 2:
            raise RestrictedProjectError("flipped restricted mid-retry")

    async def _consume() -> None:
        req = LlmRequest(
            model="cloud/cloud-model",
            system="",
            messages=[{"role": "user", "content": "hi"}],
            max_output_tokens=64,
            before_attempt=_guard,
        )
        async for _ in llm2.stream(req):
            pass

    with pytest.raises(RestrictedProjectError, match="flipped restricted mid-retry"):
        asyncio.run(_consume())
    assert transport2.calls == 1
    assert attempts_seen == 2

    # 3. cell_host_call(method="llm") also wires before_attempt on retry
    with store.tx() as db:
        db.execute("UPDATE project SET data_class = 'normal' WHERE id = ?", (pid,))
    transport3 = _Retry429Transport(on_first_attempt=_flip_restricted)
    llm3 = MultiProviderLlm(
        transport3,
        {
            "cloud": ProviderConfig(
                name="cloud",
                kind="openai_chat",
                base_url="https://api.example.com",
                api_key="tok-cloud",
            )
        },
        default_provider="cloud",
        max_retries=2,
        sleep=_no_sleep,
    )
    loop3 = TurnLoop(store.conn, llm3, default_model="cloud/cloud-model")
    with pytest.raises(RestrictedProjectError):
        asyncio.run(
            loop3.cell_host_call(
                session_id=sid,
                project_id=pid,
                turn_id=None,
                budget=TurnBudget(),
                method="llm",
                args={"prompt": "cell call"},
            )
        )
    assert transport3.calls == 1
    store.close()


# ---------------------------------------------------------------------------
# Task 1 — O20a P2-2: osd.llm inherits active turn model
# ---------------------------------------------------------------------------


class _RecordingLlmPort:
    def __init__(self) -> None:
        self.models_seen: list[str] = []

    async def stream(self, req: LlmRequest) -> AsyncIterator[LlmEvent]:
        self.models_seen.append(req.model)
        if req.before_attempt is not None:
            req.before_attempt()
        yield LlmEvent(kind="text", text=f"reply:{req.model}")
        yield LlmEvent(kind="end", usage=(10, 5, 0), stop="end")

    async def json(
        self, req: LlmRequest, schema: Mapping[str, Any]
    ) -> tuple[bytes, LlmEvent]:
        self.models_seen.append(req.model)
        return b"{}", LlmEvent(kind="end", usage=(10, 5, 0), stop="end")

    def count(self, req: LlmRequest) -> int:
        return 10

    def price(self, model: str) -> Price | None:
        return Price(1_000_000, 2_000_000, 100_000)

    async def models(self, provider: str) -> list[str]:
        return ["cloud-default", "local-llama"]


class _CellLlmKernel:
    """Stub kernel that invokes host.call(run_id, 'llm', ...) without explicit model."""

    def __init__(self, explicit_model: str | None = None) -> None:
        self.explicit_model = explicit_model
        self.last_reply: Any = None
        self.interrupted: list[str] = []

    async def start(self, kernel_id: str, lang: Any, env: str, sandbox: SandboxSpec) -> None:
        return None

    async def execute(
        self,
        kernel_id: str,
        run_id: str,
        code: str,
        timeout_s: float,
        host: CellHost,
    ) -> AsyncIterator[CellEvent]:
        args: dict[str, Any] = {"prompt": "summarize"}
        if self.explicit_model is not None:
            args["model"] = self.explicit_model
        self.last_reply = await host.call(run_id, "llm", args)
        yield CellEvent(kind="stdout", text=str(self.last_reply))
        yield CellEvent(kind="done", status="ok", ms=1)

    async def interrupt(self, kernel_id: str) -> None:
        self.interrupted.append(kernel_id)

    async def variables(self, kernel_id: str, limit: int = 200) -> list[VarInfo]:
        return []

    async def env_lock(self, kernel_id: str) -> bytes:
        return b'{"v":1,"lang":"python","packages":[]}'

    async def stop(self, kernel_id: str) -> None:
        return None


def test_o20a_p2_osd_llm_inherits_turn_model_on_restricted_project(tmp_path: Path) -> None:
    store = StoreDB(tmp_path / "db.sqlite")
    ws = tmp_path / "ws"
    ws.mkdir()
    pid, sid = _seed_project_session(store, ws, data_class="restricted")
    rec_llm = _RecordingLlmPort()
    cell_kernel = _CellLlmKernel()

    def _is_local(m: str | None) -> bool:
        return bool(m and m.startswith("local/"))

    app = create_app(
        store,
        security=_sec(),
        llm=rec_llm,
        kernel=cell_kernel,
        default_model="cloud/default-m",
        is_model_configured=lambda m: True,
        is_model_local=_is_local,
    )
    ctx = app.state.ctx

    # 1. Directly execute a cell run with turn_model="local/llama" on restricted project
    res = asyncio.run(
        execute_cell_run(
            ctx,
            session_id=sid,
            project_id=pid,
            project_root=str(ws),
            lang="python",
            code="osd.llm('summarize')",
            turn_model="local/llama",
        )
    )
    assert res["status"] == "ok", res
    assert cell_kernel.last_reply == "reply:local/llama"
    assert rec_llm.models_seen == ["local/llama"]

    # 2. Explicit non-local model override inside restricted project is still blocked
    host = _RunCellHost(
        ctx,
        project_id=pid,
        project_root=str(ws),
        session_id=sid,
        turn_model="local/llama",
    )
    with pytest.raises(PermissionError, match="restricted_project"):
        asyncio.run(host.call("r_test", "llm", {"prompt": "hi", "model": "cloud/default-m"}))

    # 3. Full ToolRegistry.execute("run_python") inherits ContextTurnLoop's turn model
    rec_llm.models_seen.clear()

    class _ToolCallingLlm(_RecordingLlmPort):
        def __init__(self) -> None:
            super().__init__()
            self._round = 0

        async def stream(self, req: LlmRequest) -> AsyncIterator[LlmEvent]:
            self.models_seen.append(req.model)
            if req.before_attempt is not None:
                req.before_attempt()
            self._round += 1
            if self._round == 1:
                yield LlmEvent(
                    kind="tool_call",
                    tool={"id": "c1", "name": "run_python", "args": {"code": "osd.llm('hi')"}},
                )
                yield LlmEvent(kind="end", usage=(10, 5, 0), stop="tool_use")
            else:
                yield LlmEvent(kind="text", text=f"done:{req.model}")
                yield LlmEvent(kind="end", usage=(10, 5, 0), stop="end")

    tool_llm = _ToolCallingLlm()
    app2 = create_app(
        store,
        security=_sec(),
        llm=tool_llm,
        kernel=_CellLlmKernel(),
        default_model="cloud/default-m",
        is_model_configured=lambda m: True,
        is_model_local=_is_local,
    )
    # Auto-approve tool calls via standing session grant
    aid, sha = app2.state.ctx.approvals.request(
        project_id=pid,
        session_id=sid,
        turn_id=None,
        trigger="tool",
        rule="tool:run_python",
        summary="allow python",
        action={"tool": "run_python"},
    )
    app2.state.ctx.approvals.decide(
        aid, decision="approved", action_sha256=sha, scope="session"
    )
    out = asyncio.run(
        app2.state.ctx.turn_loop.run_turn(
            TurnRequest(
                session_id=sid,
                prompt="run cell",
                origin="user",
                model="local/llama",
            ),
            TurnBudget(),
        )
    )
    assert out.status == "done", out
    # Round 1 turn call, osd.llm inside cell, round 2 turn call — all used local/llama!
    assert tool_llm.models_seen == ["local/llama", "local/llama", "local/llama"]
    store.close()


# ---------------------------------------------------------------------------
# Task 1 — O20a P3: CredentialStoreError hint surfaced in turn stop_reason
# ---------------------------------------------------------------------------


def test_o20a_p3_credential_store_error_hint_surfaced(tmp_path: Path) -> None:
    store = StoreDB(tmp_path / "db.sqlite")
    ws = tmp_path / "ws"
    ws.mkdir()
    _pid, sid = _seed_project_session(store, ws)

    class _BadCredLlm:
        async def stream(self, req: LlmRequest) -> AsyncIterator[LlmEvent]:
            raise CredentialStoreError("credentials.json has unsafe permissions 0644 (expected 0600)")
            yield  # pragma: no cover

        async def json(self, req: LlmRequest, schema: Mapping[str, Any]) -> tuple[bytes, LlmEvent]:
            raise CredentialStoreError("bad perms 0644")

        def count(self, req: LlmRequest) -> int:
            return 10

        def price(self, model: str) -> Price | None:
            return None

        async def models(self, provider: str) -> list[str]:
            return []

    loop = TurnLoop(store.conn, _BadCredLlm(), default_model="m")
    outcome = asyncio.run(
        loop.run_turn(
            TurnRequest(session_id=sid, prompt="hi", origin="user"),
            TurnBudget(),
        )
    )
    assert outcome.status == "failed"
    assert outcome.stop_reason is not None
    assert outcome.stop_reason.startswith("credential_store_error:")
    assert "0644" in outcome.stop_reason
    assert "chmod 600" in outcome.stop_reason
    assert "internal_error" not in outcome.stop_reason
    assert any("credential_store_error:" in e for e in outcome.errors)

    trow = store.fetchone("SELECT stop_reason FROM turn WHERE id = ?", (outcome.turn_id,))
    assert trow is not None and trow["stop_reason"] == outcome.stop_reason
    items = read_items(store.conn, sid)
    assert any(isinstance(it.data, Note) and it.data.code == "credential_store_error" for it in items)
    store.close()


# ---------------------------------------------------------------------------
# Task 3 — G1: Public asset bypass + mount_frontend SPA serving
# ---------------------------------------------------------------------------


def test_g1_public_asset_gate_and_mount_frontend(tmp_path: Path) -> None:
    sec = _sec()
    for method, path in (
        ("GET", "/"),
        ("HEAD", "/"),
        ("GET", "/index.html"),
        ("GET", "/favicon.ico"),
        ("GET", "/assets/main.js"),
        ("HEAD", "/assets/style.css"),
        ("GET", "/projects/p_123"),
        ("GET", "/projects/p_123/sessions/s_456"),
    ):
        assert sec.is_public_asset(method, path) is True, (method, path)

    for method, path in (
        ("POST", "/"),
        ("POST", "/assets/main.js"),
        ("DELETE", "/projects/p_123"),
        ("GET", "/v2/projects"),
        ("GET", "/v2/projects/p_123"),
        ("GET", "/osd/status"),
        ("GET", "/projects/../v2/projects"),
    ):
        assert sec.is_public_asset(method, path) is False, (method, path)

    webui = tmp_path / "webui"
    (webui / "assets").mkdir(parents=True)
    (webui / "index.html").write_text("<html><body>OSD_SPA</body></html>", encoding="utf-8")
    (webui / "favicon.ico").write_bytes(b"\x00\x00\x01\x00")
    (webui / "assets" / "app.js").write_text("console.log('osd');", encoding="utf-8")

    app = v1_app.build_v1_app(
        data_dir=tmp_path / "data",
        workspace=tmp_path / "ws",
        security=sec,
        webui_dir=webui,
    )
    with TestClient(app, base_url=BASE_URL) as client:
        # Unauthenticated public assets & SPA routes return 200
        assert "OSD_SPA" in client.get("/").text
        assert client.head("/").status_code == 200
        assert "OSD_SPA" in client.get("/index.html").text
        assert client.get("/favicon.ico").status_code == 200
        assert "console.log('osd')" in client.get("/assets/app.js").text
        assert "OSD_SPA" in client.get("/projects/p_abc/s_1").text

        # Host & Origin checks still enforced on public assets!
        assert client.get("/", headers={"Host": "evil.example.com:8765"}).status_code == 403
        assert client.get("/", headers={"Origin": "http://evil.example.com"}).status_code == 403

        # /v2/* and /osd/* NEVER bypass auth and NEVER return index.html
        assert client.get("/v2/projects").status_code == 401
        assert client.get("/osd/anything").status_code == 401
        r404_v2 = client.get("/v2/does-not-exist", headers=_hdr(sec))
        assert r404_v2.status_code == 404
        assert "OSD_SPA" not in r404_v2.text
        r404_osd = client.get("/osd/does-not-exist", headers=_hdr(sec))
        assert r404_osd.status_code == 404
        assert "OSD_SPA" not in r404_osd.text


# ---------------------------------------------------------------------------
# Task 3 — G2: POST /v2/auth/launch-token requires Bearer (rejects cookie-only)
# ---------------------------------------------------------------------------


def test_g2_mint_launch_token_requires_bearer_and_mints_usable_token(tmp_path: Path) -> None:
    sec = _sec()
    app = create_app(tmp_path / "db.sqlite", security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        # Exchange initial launch token to obtain session cookie
        r_auth = client.post(
            "/v2/auth/session",
            headers={"Origin": ORIGIN, "X-OSD": "1"},
            json={"token": "w1a-launch-tok"},
        )
        assert r_auth.status_code == 200

        # Cookie-only caller MUST be rejected with 403 bearer_required
        r_cookie = client.post(
            "/v2/auth/launch-token",
            headers={"Origin": ORIGIN, "X-OSD": "1"},
        )
        assert r_cookie.status_code == 403
        assert r_cookie.json()["error"]["code"] == "bearer_required"

        # Bearer caller succeeds and mints a fresh one-time launch token
        r_mint = client.post(
            "/v2/auth/launch-token",
            headers=_hdr(sec, mutate=True),
        )
        assert r_mint.status_code == 200, r_mint.text
        body = r_mint.json()
        tok = body["token"]
        assert tok and tok != "w1a-launch-tok"
        assert body["url"] == f"http://127.0.0.1:8765/#token={tok}"

        # Fresh token can be exchanged once, and second exchange fails
        r_ex1 = client.post(
            "/v2/auth/session",
            headers={"Origin": ORIGIN, "X-OSD": "1"},
            json={"token": tok},
        )
        assert r_ex1.status_code == 200
        r_ex2 = client.post(
            "/v2/auth/session",
            headers={"Origin": ORIGIN, "X-OSD": "1"},
            json={"token": tok},
        )
        assert r_ex2.status_code == 401


# ---------------------------------------------------------------------------
# Task 3 — G3: Real __version__ and health() fields (app + nonce)
# ---------------------------------------------------------------------------


def test_g3_health_reports_app_nonce_and_package_version(tmp_path: Path) -> None:
    sec = _sec()
    app = v1_app.build_v1_app(
        data_dir=tmp_path / "data",
        workspace=tmp_path / "ws",
        security=sec,
    )
    with TestClient(app, base_url=BASE_URL) as client:
        r = client.get("/v2/health")
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "ok"
        assert data["app"] == "openscidesk"
        assert data["version"] == openscidesk.__version__
        assert data["nonce"] == data["boot_id"]
        assert data["schema"] == 1
        assert "isolation" in data


# ---------------------------------------------------------------------------
# Task 3 — G4: _start_lifeline stdin EOF watcher
# ---------------------------------------------------------------------------


def test_g4_lifeline_fires_on_eof_and_skips_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENSCIDESK_LIFELINE", raising=False)
    assert v1_app._start_lifeline() is None

    r_fd, w_fd = os.pipe()
    r_stream = os.fdopen(r_fd, "rb", buffering=0)
    fired = threading.Event()
    try:
        thread = v1_app._start_lifeline(stream=r_stream, on_eof=fired.set)
        assert thread is not None and thread.daemon
        os.write(w_fd, b"a")
        assert not fired.wait(timeout=0.05)
        os.close(w_fd)
        w_fd = -1
        assert fired.wait(timeout=2.0), "Lifeline did not fire after stream EOF"
        thread.join(timeout=2.0)
    finally:
        if w_fd >= 0:
            os.close(w_fd)
        r_stream.close()


# ---------------------------------------------------------------------------
# Task 3 — G5: InstanceLockedError JSON on stderr + atomic 0600 server.json
# ---------------------------------------------------------------------------


def test_g5_instance_locked_stderr_and_atomic_server_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Holding DataDirLock causes v1_app.main to print OSD_STARTUP_ERROR and exit 1
    locked_dir = tmp_path / "locked_data"
    ws = tmp_path / "ws"
    ws.mkdir()
    lock = DataDirLock(locked_dir)
    lock.acquire()
    try:
        rc = v1_app.main(["--data-dir", str(locked_dir), "--workspace", str(ws)])
        assert rc == 1
        err_out = capsys.readouterr().err
        assert 'OSD_STARTUP_ERROR {"code":"data_dir_locked"}' in err_out
    finally:
        lock.release()

    # 2. Direct write_server_json / remove_server_json atomic 0600 checks
    dd = tmp_path / "srv_data"
    p = write_server_json(
        dd,
        pid=12345,
        port=8765,
        boot_id="boot_xyz",
        version=openscidesk.__version__,
        bearer="tok-abc",
    )
    assert p == (dd / "run" / "server.json").resolve()
    assert p.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    parsed = json.loads(p.read_text(encoding="utf-8"))
    assert parsed == {
        "pid": 12345,
        "port": 8765,
        "boot_id": "boot_xyz",
        "version": openscidesk.__version__,
        "bearer": "tok-abc",
    }
    remove_server_json(dd)
    assert not p.exists()

    # 3. run_server writes server.json before uvicorn.run and cleans it up in finally
    dd2 = tmp_path / "run_srv_data"
    sec = _sec()
    app = v1_app.build_v1_app(data_dir=dd2, workspace=ws, security=sec)
    observed: dict[str, Any] = {}

    def _fake_uvicorn_run(
        asgi_app: Any, *, host: str, port: int, log_level: str, **_kwargs: Any
    ) -> None:
        sf = dd2 / "run" / "server.json"
        observed["exists"] = sf.is_file()
        observed["mode"] = stat.S_IMODE(sf.stat().st_mode) if os.name == "posix" else 0o600
        observed["data"] = json.loads(sf.read_text(encoding="utf-8"))

    import uvicorn

    monkeypatch.setattr(uvicorn, "run", _fake_uvicorn_run)
    run_server(app, host="127.0.0.1", port=8899, emit_token=False)
    assert observed["exists"] is True
    assert observed["mode"] == 0o600
    assert observed["data"]["port"] == 8899
    assert observed["data"]["bearer"] == sec.auth_token
    assert observed["data"]["version"] == openscidesk.__version__
    assert observed["data"]["boot_id"] == app.state.ctx.boot_id
    assert not (dd2 / "run" / "server.json").exists()


# ---------------------------------------------------------------------------
# Task 3 — G6: GET /v2/sessions global listing, filters, and cursor pagination
# ---------------------------------------------------------------------------


def test_g6_list_all_sessions_pagination_and_filters(tmp_path: Path) -> None:
    sec = _sec()
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    app = create_app(tmp_path / "db.sqlite", security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r = _hdr(sec)
        hdr_w = _hdr(sec, mutate=True)
        p1 = client.post("/v2/projects", headers=hdr_w, json={"name": "P1", "root_path": str(ws1)}).json()["id"]
        p2 = client.post("/v2/projects", headers=hdr_w, json={"name": "P2", "root_path": str(ws2)}).json()["id"]

        s1 = client.post(f"/v2/projects/{p1}/sessions", headers=hdr_w, json={"title": "S1"}).json()["id"]
        s2 = client.post(f"/v2/projects/{p2}/sessions", headers=hdr_w, json={"title": "S2"}).json()["id"]
        s3 = client.post(f"/v2/projects/{p1}/sessions", headers=hdr_w, json={"title": "S3"}).json()["id"]
        s_sub = client.post(
            f"/v2/projects/{p1}/sessions", headers=hdr_w, json={"title": "Sub", "kind": "subagent"}
        ).json()["id"]
        s_trash = client.post(f"/v2/projects/{p2}/sessions", headers=hdr_w, json={"title": "Trashed"}).json()["id"]
        assert client.patch(f"/v2/sessions/{s_trash}", headers=hdr_w, json={"trash": True}).status_code == 200

        # Set deterministic updated_at timestamps
        with app.state.store.tx() as db:
            db.execute("UPDATE session SET updated_at = 100 WHERE id = ?", (s1,))
            db.execute("UPDATE session SET updated_at = 200 WHERE id = ?", (s2,))
            db.execute("UPDATE session SET updated_at = 300 WHERE id = ?", (s3,))

        # Global listing returns non-trashed chat sessions newest-first
        page1 = client.get("/v2/sessions?limit=2", headers=hdr_r).json()
        assert [it["id"] for it in page1["items"]] == [s3, s2]
        assert page1["next"] is not None
        page2 = client.get(f"/v2/sessions?limit=2&cursor={page1['next']}", headers=hdr_r).json()
        assert [it["id"] for it in page2["items"]] == [s1]
        assert page2["next"] is None

        # Filter by pid
        only_p2 = client.get(f"/v2/sessions?pid={p2}", headers=hdr_r).json()
        assert [it["id"] for it in only_p2["items"]] == [s2]

        # Filter include_subagents=1
        with_sub = client.get("/v2/sessions?include_subagents=1", headers=hdr_r).json()
        assert s_sub in {it["id"] for it in with_sub["items"]}

        # Filter trash=1
        trashed = client.get("/v2/sessions?trash=1", headers=hdr_r).json()
        assert [it["id"] for it in trashed["items"]] == [s_trash]


# ---------------------------------------------------------------------------
# Task 3 — G7: POST /v2/sessions/{sid}/kernel/interrupt
# ---------------------------------------------------------------------------


def test_g7_interrupt_kernel_route(tmp_path: Path) -> None:
    sec = _sec()
    ws = tmp_path / "ws"
    ws.mkdir()
    stub_k = _CellLlmKernel()
    app = create_app(tmp_path / "db.sqlite", security=sec, kernel=stub_k)
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_w = _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "P", "root_path": str(ws)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]
        ro_sid = client.post(
            f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "RO", "readonly": True}
        ).json()["id"]

        r_py = client.post(f"/v2/sessions/{sid}/kernel/interrupt", headers=hdr_w)
        assert r_py.status_code == 200, r_py.text
        assert r_py.json() == {"kernel_id": f"k_{sid}_python", "lang": "python", "interrupted": True}

        r_r = client.post(f"/v2/sessions/{sid}/kernel/interrupt", headers=hdr_w, json={"lang": "r"})
        assert r_r.status_code == 200
        assert r_r.json() == {"kernel_id": f"k_{sid}_r", "lang": "r", "interrupted": True}
        assert stub_k.interrupted == [f"k_{sid}_python", f"k_{sid}_r"]

        # Readonly session -> 409, unknown session -> 404
        assert client.post(f"/v2/sessions/{ro_sid}/kernel/interrupt", headers=hdr_w).status_code == 409
        assert client.post("/v2/sessions/s_missing/kernel/interrupt", headers=hdr_w).status_code == 404


# ---------------------------------------------------------------------------
# Task 3 — G9: Route-level X-Frame-Options: SAMEORIGIN preserved
# ---------------------------------------------------------------------------


def test_g9_route_level_x_frame_options_sameorigin_preserved(tmp_path: Path) -> None:
    sec = _sec()
    app = create_app(tmp_path / "db.sqlite", security=sec)

    async def _preview(request: Request) -> Response:
        return PlainTextResponse("preview", headers={"X-Frame-Options": "SAMEORIGIN"})

    app.router.routes.append(Route("/v2/test-frame-preview", _preview, methods=["GET"]))
    with TestClient(app, base_url=BASE_URL) as client:
        r_prev = client.get("/v2/test-frame-preview", headers=_hdr(sec))
        assert r_prev.status_code == 200
        assert r_prev.headers["X-Frame-Options"] == "SAMEORIGIN"

        r_health = client.get("/v2/health")
        assert r_health.headers["X-Frame-Options"] == "DENY"


# ---------------------------------------------------------------------------
# Task 3 — G10: Tightened is_host_allowed under allow_non_loopback=True
# ---------------------------------------------------------------------------


def test_g10_is_host_allowed_rejects_arbitrary_domains_under_allow_non_loopback() -> None:
    sec = SecurityConfig(auth_token="tok", allow_non_loopback=True, server_port=8765)
    # Loopback and IP literals allowed
    assert sec.is_host_allowed("127.0.0.1:8765") is True
    assert sec.is_host_allowed("localhost:8765") is True
    assert sec.is_host_allowed("[::1]:8765") is True
    assert sec.is_host_allowed("192.168.1.42:8765") is True
    assert sec.is_host_allowed("10.0.0.9:8765") is True
    assert sec.is_host_allowed("[fd00::1]:8765") is True

    # Arbitrary non-allowlisted domains MUST be rejected (anti-DNS-rebinding)
    assert sec.is_host_allowed("evil.example.com") is False
    assert sec.is_host_allowed("evil.example.com:8765") is False
    assert sec.is_host_allowed("rebind.attacker.test:8765") is False

    # Explicitly allowlisted hostname still allowed
    sec_named = SecurityConfig(
        auth_token="tok",
        allow_non_loopback=True,
        allowed_hosts=DEFAULT_ALLOWED_HOSTS | {"workstation.example.org"},
    )
    assert sec_named.is_host_allowed("workstation.example.org:8765") is True
    assert sec_named.is_host_allowed("evil.example.com:8765") is False


# ---------------------------------------------------------------------------
# Task 4 — W0: scripts/gen_v2_types.py --check
# ---------------------------------------------------------------------------


def test_w0_gen_v2_types_check_and_drift_detection(tmp_path: Path) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    ok = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "gen_v2_types.py"), "--check"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert ok.returncode == 0, f"stdout={ok.stdout}\nstderr={ok.stderr}"

    gen_text = (ROOT / "frontend" / "src" / "api" / "types.gen.ts").read_text(encoding="utf-8")
    for expected in (
        "export type ItemPayload =",
        "export interface Item {",
        "export type ClientFrame =",
        "export type ServerFrame =",
        'kind: "user_msg";',
        't: "hello";',
        't: "ev";',
        "export interface TurnCreate {",
        "export interface ExportCreate {",
    ):
        assert expected in gen_text

    drifted = tmp_path / "drifted.ts"
    drifted.write_text("// stale\n", encoding="utf-8")
    bad = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "gen_v2_types.py"),
            "--check",
            "--out",
            str(drifted),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert bad.returncode != 0
