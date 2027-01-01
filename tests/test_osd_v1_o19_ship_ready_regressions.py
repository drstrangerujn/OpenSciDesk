"""Focused O19 ship-ready regression tests covering all 4 P1s, 5 P2s, and 3 P3s."""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import socketserver
import threading
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

import openscidesk
import openscidesk.v1_app as v1_app
from openscidesk.api.app import create_app
from openscidesk.api.security import SecurityConfig
from openscidesk.control.events import AssistantMsg, Code, CodeResult, Compaction, LlmCall, UserMsg
from openscidesk.control.ledger import append_item, read_items
from openscidesk.control.turns import (
    RestrictedProjectError,
    TurnBudget,
    TurnLoop,
    TurnRequest,
)
from openscidesk.runtime.build import RuntimeConfig, build_runtime, close_runtime
from openscidesk.runtime.credentials import FileCredentialStore
from openscidesk.runtime.egress import EgressBlockedError, EgressClient
from openscidesk.runtime.llm.client import ProviderConfig
from openscidesk.runtime.llm.providers import build_anthropic_request
from openscidesk.runtime.ports import LlmEvent, LlmRequest, Price, Runtime
from openscidesk.store import StoreDB

BASE_URL = "http://127.0.0.1:8765"
ORIGIN = "http://127.0.0.1:8765"


def _sec() -> SecurityConfig:
    return SecurityConfig(
        auth_token="o19-test-auth-token",
        launch_token="o19-test-launch-token",
        server_port=8765,
    )


def _hdr(sec: SecurityConfig, *, mutate: bool = False) -> dict[str, str]:
    h = {"Authorization": f"Bearer {sec.auth_token}", "Origin": ORIGIN}
    if mutate:
        h["X-OSD"] = "1"
    return h


class _ScriptedLlm:
    def __init__(
        self,
        stream_handler: Any,
        *,
        json_handler: Any = None,
        is_local: bool = False,
        base_url: str = "",
    ) -> None:
        self._stream_handler = stream_handler
        self._json_handler = json_handler
        self.is_local = is_local
        self.base_url = base_url
        self.stream_requests: list[LlmRequest] = []
        self.json_requests: list[tuple[LlmRequest, Mapping[str, Any]]] = []

    async def stream(self, req: LlmRequest) -> AsyncIterator[LlmEvent]:
        self.stream_requests.append(req)
        events = self._stream_handler(len(self.stream_requests), req)
        if asyncio.iscoroutine(events):
            events = await events
        for ev in events:
            yield ev

    async def json(
        self, req: LlmRequest, schema: Mapping[str, Any]
    ) -> tuple[bytes, LlmEvent]:
        self.json_requests.append((req, dict(schema)))
        if self._json_handler is not None:
            res = self._json_handler(len(self.json_requests), req, schema)
            if asyncio.iscoroutine(res):
                res = await res
            return res
        return b'{"findings": []}', LlmEvent(kind="end", usage=(40, 20, 0), stop="end")

    def count(self, req: LlmRequest) -> int:
        return 32

    def price(self, model: str) -> Price | None:
        return Price(1_000_000, 3_000_000, 100_000)

    async def models(self, provider: str) -> list[str]:
        return ["scripted-model"]


def _with_llm_runtime(ws: Path, data_dir: Path, llm: Any) -> Runtime:
    base = build_runtime(RuntimeConfig(workspace=ws, data_dir=data_dir, probe_isolation=False))
    return Runtime(
        kernels=base.kernels,
        host=base.host,
        llm=llm,
        isolation=base.isolation,
        credentials=base.credentials,
        compute=base.compute,
        mcp=base.mcp,
        egress=base.egress,
    )


# ---------------------------------------------------------------------------
# 0. Worktree import isolation sanity check
# ---------------------------------------------------------------------------


def test_o19_import_isolation_from_worktree() -> None:
    expected_root = Path(__file__).resolve().parents[1]
    imported_path = Path(openscidesk.__file__).resolve()
    assert imported_path.is_relative_to(expected_root), (
        f"Expected openscidesk under {expected_root}, got {imported_path}"
    )


# ---------------------------------------------------------------------------
# 1. O19 P1-1: Mid-Auto / mid-turn restricted project flip & subagent model inheritance
# ---------------------------------------------------------------------------


def test_o19_p1_1_mid_auto_restricted_flip_blocks_further_cloud_calls(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    dd = tmp_path / "dd"
    ws.mkdir()
    sec = _sec()

    store = StoreDB(dd / "openscidesk.db")
    pid_holder: list[str] = []

    def _handler(call_no: int, _req: LlmRequest) -> list[LlmEvent]:
        if call_no == 1:
            # Flip project to restricted right after first cloud call before next step!
            with store.tx() as db:
                db.execute(
                    "UPDATE project SET data_class = 'restricted' WHERE id = ?",
                    (pid_holder[0],),
                )
            return [
                LlmEvent(kind="text", text="Step 1 done."),
                LlmEvent(kind="end", usage=(20, 10, 0), stop="end"),
            ]
        return [
            LlmEvent(kind="text", text="SHOULD NEVER REACH CLOUD"),
            LlmEvent(kind="end", usage=(20, 10, 0), stop="end"),
        ]

    llm = _ScriptedLlm(_handler, is_local=False)
    rt = _with_llm_runtime(ws, dd, llm)
    app = v1_app.build_v1_app(
        data_dir=dd,
        workspace=ws,
        store=store,
        runtime=rt,
        security=sec,
        default_model="cloud/gpt-5.4",
        auto_drive=False,
    )

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_w = _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "P", "root_path": str(ws)}).json()["id"]
        pid_holder.append(pid)
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]

        r_auto = client.post(
            f"/v2/sessions/{sid}/auto",
            headers=hdr_w,
            json={"goal": "Analyze", "done_when": "Done", "accept_no_sandbox": True},
        )
        assert r_auto.status_code == 202
        aid = r_auto.json()["id"]

        asyncio.run(app.state.ctx.auto_mode.drive(aid))

        # Only the initial call before the flip ran; step 2 was blocked before hitting cloud LLM!
        assert len(llm.stream_requests) == 1
        arow = app.state.ctx.auto_mode.row(aid)
        assert arow["state"] == "paused"
        assert arow["reason"] == "restricted_project"

        # osd.llm inside TurnLoop.cell_host_call also refuses immediately on restricted project!
        with pytest.raises(RestrictedProjectError, match="restricted_project"):
            asyncio.run(
                app.state.ctx.turn_loop.cell_host_call(
                    session_id=sid,
                    project_id=pid,
                    turn_id=None,
                    budget=TurnBudget(),
                    method="llm",
                    args={"prompt": "leak PHI"},
                )
            )
        assert len(llm.stream_requests) == 1


def test_o19_p1_1_subagent_inherits_parent_model_on_restricted_project(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    dd = tmp_path / "dd"
    ws.mkdir()
    sec = _sec()

    seen_models: list[str] = []

    def _handler(call_no: int, req: LlmRequest) -> list[LlmEvent]:
        seen_models.append(req.model)
        if call_no == 1:
            return [
                LlmEvent(
                    kind="tool_call",
                    tool={"id": "c_sub", "name": "subagent", "args": {"task": "Summarize local data"}},
                ),
                LlmEvent(kind="end", usage=(20, 10, 0), stop="tool_use"),
            ]
        return [
            LlmEvent(kind="text", text="Local reply OK."),
            LlmEvent(kind="end", usage=(20, 10, 0), stop="end"),
        ]

    llm = _ScriptedLlm(_handler)
    app = create_app(
        dd / "openscidesk.db",
        security=sec,
        llm=llm,
        default_model="anthropic/claude-sonnet-4-6",
        is_model_local=lambda m: bool(m and m.startswith("local/")),
    )

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_w = _hdr(sec, mutate=True)
        pid = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "PHI", "root_path": str(ws), "data_class": "restricted"},
        ).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]

        out = asyncio.run(
            app.state.ctx.turn_loop.run_turn(
                TurnRequest(
                    session_id=sid,
                    prompt="Delegate locally",
                    origin="user",
                    model="local/llama-3",
                ),
                TurnBudget(),
            )
        )
        assert out.status == "done"
        # Parent round 1, child subagent turn, parent round 2 — ALL used local/llama-3, NEVER cloud default!
        assert seen_models == ["local/llama-3", "local/llama-3", "local/llama-3"]

        # Direct delegate with NO model (falls back to cloud default) MUST be blocked on restricted project!
        assert app.state.ctx.subagent_runner is not None
        blocked = asyncio.run(
            app.state.ctx.subagent_runner.delegate(
                parent_session_id=sid,
                parent_origin="user",
                budget=TurnBudget(),
                task="Should not touch cloud",
                model=None,
            )
        )
        assert blocked.status == "error"
        assert blocked.stop_reason == "restricted_project"
        assert len(seen_models) == 3


# ---------------------------------------------------------------------------
# 2. O19 P1-2: Exact-origin loopback LLM egress without relaxing global SSRF
# ---------------------------------------------------------------------------


def test_o19_p1_2_narrow_loopback_egress_allows_configured_llm_only(tmp_path: Path) -> None:
    sse_payload = (
        'data: {"choices":[{"delta":{"content":"hello local"},"finish_reason":null}]}\n\n'
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":2}}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")

    class _LocalLlmHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            cl = int(self.headers.get("Content-Length") or "0")
            if cl:
                self.rfile.read(cl)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse_payload)))
            self.end_headers()
            self.wfile.write(sse_payload)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/redirect-other-port":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port + 1}/secret")
                self.end_headers()
                return
            if self.path == "/redirect-external":
                self.send_response(302)
                self.send_header("Location", "https://example.com/leak")
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return None

    class _ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    srv = _ThreadedServer(("127.0.0.1", 0), _LocalLlmHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()

    try:
        ws = tmp_path / "ws"
        dd = tmp_path / "dd"
        ws.mkdir()
        dd.mkdir()

        cfg = RuntimeConfig(
            workspace=ws,
            data_dir=dd,
            probe_isolation=False,
            allow_private_egress=False,
            providers={
                "local": ProviderConfig(
                    name="local",
                    kind="openai_chat",
                    base_url=f"http://127.0.0.1:{port}/v1",
                    models=("llama-local",),
                )
            },
            default_provider="local",
        )
        rt = build_runtime(cfg)
        llm_egress = rt.llm._transport._egress  # type: ignore[attr-defined]
        assert llm_egress is not rt.egress
        assert llm_egress.allowed_loopback_origins == frozenset({f"http://127.0.0.1:{port}"})
        assert rt.egress.allowed_loopback_origins == frozenset()

        async def _verify() -> None:
            try:
                # 1. Configured loopback LLM provider succeeds!
                req = LlmRequest(
                    model="local/llama-local",
                    system="",
                    messages=[{"role": "user", "content": "hi"}],
                    max_output_tokens=64,
                )
                texts = [ev.text async for ev in rt.llm.stream(req) if ev.kind == "text"]
                assert "".join(texts) == "hello local"

                # 2. General rt.egress STILL blocks loopback (SSRF intact)!
                with pytest.raises(EgressBlockedError):
                    await rt.egress.fetch("GET", f"http://127.0.0.1:{port}/", purpose="test")

                # 3. Wrong loopback port is blocked even on llm_egress!
                with pytest.raises(EgressBlockedError):
                    await llm_egress.fetch("GET", f"http://127.0.0.1:{port + 1}/", purpose="test")

                # 4. Redirects away from exact loopback origin (other port or external) are blocked!
                with pytest.raises(EgressBlockedError):
                    await llm_egress.fetch(
                        "GET", f"http://127.0.0.1:{port}/redirect-other-port", purpose="test"
                    )
                with pytest.raises(EgressBlockedError):
                    await llm_egress.fetch(
                        "GET", f"http://127.0.0.1:{port}/redirect-external", purpose="test"
                    )
            finally:
                await close_runtime(rt)

        asyncio.run(_verify())

        # 5. Non-loopback origin rejected in allowed_loopback_origins; localhost & [::1] accepted.
        with pytest.raises(ValueError, match="not a loopback origin"):
            EgressClient(allowed_loopback_origins=frozenset({"http://169.254.169.254:80"}))
        ec_v6 = EgressClient(
            allowed_loopback_origins=frozenset(
                {"http://localhost:11434/v1", "http://[::1]:8080/v1"}
            )
        )
        assert ec_v6.allowed_loopback_origins == frozenset(
            {"http://localhost:11434", "http://[::1]:8080"}
        )

        # 6. Live reload via PATCH /v2/settings updates llm_egress loopback allowlist dynamically!
        dd2 = tmp_path / "dd2"
        sec = _sec()
        app = v1_app.build_v1_app(data_dir=dd2, workspace=ws, security=sec)
        with TestClient(app, base_url=BASE_URL) as client:
            hdr_w = _hdr(sec, mutate=True)
            r_patch = client.patch(
                "/v2/settings",
                headers=hdr_w,
                json={
                    "providers": {
                        "ollama": {
                            "base_url": f"http://127.0.0.1:{port}/v1",
                            "kind": "openai_chat",
                            "models": ["qwen-local"],
                        }
                    }
                },
            )
            assert r_patch.status_code == 200
            app_rt = app.state.runtime
            app_llm_egress = app_rt.llm._transport._egress
            assert f"http://127.0.0.1:{port}" in app_llm_egress.allowed_loopback_origins
            assert app_rt.egress.allowed_loopback_origins == frozenset()
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 3. O19 P1-3: Large Code / CodeResult output never triggers premature compaction
# ---------------------------------------------------------------------------


def test_o19_p1_3_large_cell_output_does_not_trigger_premature_compaction(tmp_path: Path) -> None:
    store = StoreDB(tmp_path / "comp.db")
    with store.tx() as db:
        db.execute(
            "INSERT INTO project (id, name, root_path, created_at) VALUES ('p1', 'P', ?, 1)",
            (str(tmp_path),),
        )
        db.execute(
            "INSERT INTO session (id, project_id, created_at, updated_at) VALUES ('s1', 'p1', 1, 1)"
        )
        append_item(db, "s1", "user", UserMsg(), text="First question about cohort A.")
        append_item(db, "s1", "assistant", AssistantMsg(), text="Cohort A has n=120 patients.")
        append_item(db, "s1", "user", UserMsg(), text="Run big print cell.")
        append_item(
            db,
            "s1",
            "user",
            Code(lang="python", code_sha256="a" * 64),
            text="print('X' * 320000)",
        )
        append_item(
            db,
            "s1",
            "system",
            CodeResult(status="ok", ms=12),
            text="X" * 320_000,
        )
        append_item(db, "s1", "assistant", AssistantMsg(), text="Cell finished cleanly.")

    llm = _ScriptedLlm(
        lambda _n, _r: [
            LlmEvent(kind="text", text="Remembered cohort A (n=120)."),
            LlmEvent(kind="end", usage=(30, 10, 0), stop="end"),
        ]
    )
    loop = TurnLoop(store.conn, llm, max_history_tokens=64_000)
    out = asyncio.run(
        loop.run_turn(TurnRequest(session_id="s1", prompt="What was n?", origin="user"), TurnBudget())
    )
    assert out.status == "done"

    items = read_items(store.conn, "s1", after=0, limit=100)
    assert not any(isinstance(it.data, Compaction) for it in items)
    sent_msgs = llm.stream_requests[0].messages
    assert any("Cohort A has n=120 patients." in str(m.get("content", "")) for m in sent_msgs)
    store.close()


# ---------------------------------------------------------------------------
# 4. O19 P1-4 / N-P1-9: Silent cells & identical subagents trigger no_progress
# ---------------------------------------------------------------------------


def test_o19_p1_4_silent_cells_and_identical_subagents_trigger_no_progress(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    dd = tmp_path / "dd"
    ws.mkdir()
    sec = _sec()

    # A. Repeated silent cells (`x = 1`) must pause on no_progress (not run all 8 steps).
    def _silent_cell_handler(call_no: int, _req: LlmRequest) -> list[LlmEvent]:
        if call_no % 2 == 1:
            return [
                LlmEvent(
                    kind="tool_call",
                    tool={"id": f"c_{call_no}", "name": "run_python", "args": {"code": "x = 1"}},
                ),
                LlmEvent(kind="end", usage=(20, 10, 0), stop="tool_use"),
            ]
        return [
            LlmEvent(kind="text", text="Ran silent cell."),
            LlmEvent(kind="end", usage=(20, 10, 0), stop="end"),
        ]

    llm_cell = _ScriptedLlm(_silent_cell_handler)
    rt = _with_llm_runtime(ws, dd, llm_cell)
    app = v1_app.build_v1_app(
        data_dir=dd,
        workspace=ws,
        runtime=rt,
        security=sec,
        default_model="scripted-model",
        auto_drive=False,
    )
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_w = _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "P", "root_path": str(ws)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]
        # Grant run_python for the session so Auto executes it automatically.
        with app.state.store._lock:
            ap_id, act_sha = app.state.ctx.approvals.request(
                project_id=pid,
                session_id=sid,
                turn_id=None,
                trigger="tool",
                rule="tool:run_python",
                summary="Allow run_python",
                action={"tool": "run_python"},
            )
            app.state.ctx.approvals.decide(
                ap_id, decision="approved", scope="session", action_sha256=act_sha
            )
        aid = client.post(
            f"/v2/sessions/{sid}/auto",
            headers=hdr_w,
            json={
                "goal": "Compute",
                "done_when": "Done",
                "accept_no_sandbox": True,
                "caps": {"max_steps": 8},
            },
        ).json()["id"]
        asyncio.run(app.state.ctx.auto_mode.drive(aid))
        arow = app.state.ctx.auto_mode.row(aid)
        assert arow["state"] == "paused"
        assert arow["reason"] == "no_progress"
        assert int(arow["steps"]) == 4  # step 1 establishes digest; steps 2-4 have no new progress

    # B. Repeated identical subagent outputs must also trigger no_progress.
    dd_sub = tmp_path / "dd_sub"

    def _subagent_handler(call_no: int, req: LlmRequest) -> list[LlmEvent]:
        if req.messages and "[Subagent task]" in str(req.messages[-1].get("content", "")):
            return [
                LlmEvent(kind="text", text="Identical subagent summary."),
                LlmEvent(kind="end", usage=(15, 8, 0), stop="end"),
            ]
        # Parent: odd non-subagent rounds call subagent, even rounds finish turn.
        if not any(m.get("role") == "tool" for m in req.messages):
            return [
                LlmEvent(
                    kind="tool_call",
                    tool={"id": f"cs_{call_no}", "name": "subagent", "args": {"task": "Check same thing"}},
                ),
                LlmEvent(kind="end", usage=(20, 10, 0), stop="tool_use"),
            ]
        return [
            LlmEvent(kind="text", text="Checked subagent."),
            LlmEvent(kind="end", usage=(20, 10, 0), stop="end"),
        ]

    llm_sub = _ScriptedLlm(_subagent_handler)
    app_sub = create_app(
        dd_sub / "openscidesk.db",
        security=sec,
        llm=llm_sub,
        default_model="scripted-model",
        auto_drive=False,
    )
    with TestClient(app_sub, base_url=BASE_URL) as client:
        hdr_w = _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "P2", "root_path": str(ws)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S2"}).json()["id"]
        aid2 = client.post(
            f"/v2/sessions/{sid}/auto",
            headers=hdr_w,
            json={
                "goal": "Check",
                "done_when": "Done",
                "accept_no_sandbox": True,
                "caps": {"max_steps": 8},
            },
        ).json()["id"]
        asyncio.run(app_sub.state.ctx.auto_mode.drive(aid2))
        arow2 = app_sub.state.ctx.auto_mode.row(aid2)
        assert arow2["state"] == "paused"
        assert arow2["reason"] == "no_progress"
        assert int(arow2["steps"]) == 4


# ---------------------------------------------------------------------------
# 5. O19 P2-1: write_file creates new files and safely CAS-overwrites existing files
# ---------------------------------------------------------------------------


def test_o19_p2_1_write_file_create_and_cas_overwrite(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    dd = tmp_path / "dd"
    ws.mkdir()
    sec = _sec()

    def _handler(call_no: int, _req: LlmRequest) -> list[LlmEvent]:
        if call_no == 1:
            return [
                LlmEvent(
                    kind="tool_call",
                    tool={"id": "w1", "name": "write_file", "args": {"path": "notes.txt", "content": "v1"}},
                ),
                LlmEvent(kind="end", usage=(10, 10, 0), stop="tool_use"),
            ]
        if call_no == 2:
            return [
                LlmEvent(
                    kind="tool_call",
                    tool={"id": "w2", "name": "write_file", "args": {"path": "notes.txt", "content": "v2-updated"}},
                ),
                LlmEvent(kind="end", usage=(10, 10, 0), stop="tool_use"),
            ]
        if call_no == 3:
            return [
                LlmEvent(
                    kind="tool_call",
                    tool={"id": "w3", "name": "write_file", "args": {"path": "empty.txt", "content": ""}},
                ),
                LlmEvent(kind="end", usage=(10, 10, 0), stop="tool_use"),
            ]
        if call_no == 4:
            return [
                LlmEvent(
                    kind="tool_call",
                    tool={"id": "w4", "name": "write_file", "args": {"path": "empty.txt", "content": "now-nonempty"}},
                ),
                LlmEvent(kind="end", usage=(10, 10, 0), stop="tool_use"),
            ]
        return [
            LlmEvent(kind="text", text="All writes done."),
            LlmEvent(kind="end", usage=(10, 5, 0), stop="end"),
        ]

    llm = _ScriptedLlm(_handler)
    rt = _with_llm_runtime(ws, dd, llm)
    app = v1_app.build_v1_app(data_dir=dd, workspace=ws, runtime=rt, security=sec)

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_w = _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "P", "root_path": str(ws)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]
        with app.state.store._lock:
            for fname in ("notes.txt", "empty.txt"):
                ap_id, act_sha = app.state.ctx.approvals.request(
                    project_id=pid,
                    session_id=sid,
                    turn_id=None,
                    trigger="tool",
                    rule=f"tool:write_file:{fname}",
                    summary=f"Allow write_file {fname}",
                    action={"tool": "write_file", "path": fname},
                )
                app.state.ctx.approvals.decide(
                    ap_id, decision="approved", scope="session", action_sha256=act_sha
                )
        out = asyncio.run(
            app.state.ctx.turn_loop.run_turn(
                TurnRequest(session_id=sid, prompt="Write and overwrite", origin="user"),
                TurnBudget(),
            )
        )
        assert out.status == "done"
        assert (ws / "notes.txt").read_text("utf-8") == "v2-updated"
        assert (ws / "empty.txt").read_text("utf-8") == "now-nonempty"
        assert all(e == "" for e in out.errors)


# ---------------------------------------------------------------------------
# 6. O19 P2-2: Claude Opus 5.6 / Fable 5.2 omit thinking:disabled & Stage 2 2048 tokens
# ---------------------------------------------------------------------------


def test_o19_p2_2_claude_opus_5_6_fable_5_2_thinking_and_reviewer_tokens() -> None:
    synth_key = "test-" + "anthropic-" + "key-val"
    for model in ("claude-opus-5-6", "claude-fable-5-2", "anthropic/claude-opus-5-6"):
        req_off = LlmRequest(
            model=model,
            system="sys",
            messages=[{"role": "user", "content": "review"}],
            max_output_tokens=2048,
            effort="low",
            thinking=False,
        )
        built_off = build_anthropic_request(
            req_off, base_url="https://api.anthropic.com", api_key=synth_key, model=model
        )
        body_off = json.loads(built_off.body.decode("utf-8"))
        assert "thinking" not in body_off
        assert body_off["output_config"]["effort"] == "low"

        req_on = LlmRequest(
            model=model,
            system="sys",
            messages=[{"role": "user", "content": "solve"}],
            max_output_tokens=4096,
            effort="high",
            thinking=True,
        )
        built_on = build_anthropic_request(
            req_on, base_url="https://api.anthropic.com", api_key=synth_key, model=model
        )
        body_on = json.loads(built_on.body.decode("utf-8"))
        assert body_on["thinking"] == {"type": "adaptive"}

    # Haiku & Sonnet still emit thinking: {"type": "disabled"} when thinking=False.
    for fast_model in ("claude-haiku-4-5", "claude-haiku-5-5", "claude-sonnet-5-5"):
        req_fast = LlmRequest(
            model=fast_model,
            system="sys",
            messages=[{"role": "user", "content": "review"}],
            max_output_tokens=1024,
            effort="low",
            thinking=False,
        )
        built_fast = build_anthropic_request(
            req_fast, base_url="https://api.anthropic.com", api_key=synth_key, model=fast_model
        )
        body_fast = json.loads(built_fast.body.decode("utf-8"))
        assert body_fast["thinking"] == {"type": "disabled"}

    # Stage 2 reviewer max_output_tokens: 2048 for Opus/Fable, 1024 for fast models.
    llm = _ScriptedLlm(lambda _n, _r: [])
    s2_opus = v1_app.make_stage2_reviewer(llm=llm, model_name="claude-opus-5-6")
    s2_fable = v1_app.make_stage2_reviewer(llm=llm, model_name="claude-fable-5-2")
    s2_haiku = v1_app.make_stage2_reviewer(llm=llm, model_name="claude-haiku-4-5")

    payload = {"text": "Answer text.", "stage1": {"failures": [], "settled": []}}
    asyncio.run(s2_opus(payload))
    asyncio.run(s2_fable(payload))
    asyncio.run(s2_haiku(payload))

    assert [req.max_output_tokens for req, _ in llm.json_requests] == [2048, 2048, 1024]


# ---------------------------------------------------------------------------
# 7. O19 P2-3: Reject synthetic URI roots in files API & finalize bash/cell error runs
# ---------------------------------------------------------------------------


def test_o19_p2_3_synthetic_uri_roots_in_files_and_cell_exec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    ws = tmp_path / "ws"
    dd = tmp_path / "dd"
    ws.mkdir()
    sec = _sec()

    app = v1_app.build_v1_app(data_dir=dd, workspace=ws, security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        pid = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "LegacyMigrated", "root_path": "v063://project/p1"},
        ).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]

        # Files routes all return 409 project_root_unset and never create v063:/ on disk!
        for resp in (
            client.get(f"/v2/projects/{pid}/files", headers=hdr_r),
            client.get(f"/v2/projects/{pid}/file", params={"path": "a.txt"}, headers=hdr_r),
            client.put(f"/v2/projects/{pid}/file", params={"path": "a.txt"}, headers=hdr_w, content=b"hi"),
            client.delete(f"/v2/projects/{pid}/file", params={"path": "a.txt"}, headers=hdr_w),
        ):
            assert resp.status_code == 409
            assert resp.json()["error"]["code"] == "project_root_unset"
        assert not (tmp_path / "v063:").exists()

        # Bash & Python cells on v063:// finalize cleanly as status="error" with CodeResult (no 500, no stuck running).
        for lang, code in (("bash", "echo hi"), ("python", "print(1)")):
            r_run = client.post(
                f"/v2/sessions/{sid}/runs",
                headers=hdr_w,
                json={"lang": lang, "code": code},
            )
            assert r_run.status_code == 201
            body = r_run.json()
            assert body["status"] == "error"
            assert body["ended_at"] is not None
            assert "project_root_unset" in (body["error"] or "")

        # Bash on a missing local directory also finalizes cleanly as status="error" (never 500 / stuck running).
        missing_dir = tmp_path / "deleted_workspace"
        pid_miss = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "Missing", "root_path": str(missing_dir)},
        ).json()["id"]
        sid_miss = client.post(
            f"/v2/projects/{pid_miss}/sessions", headers=hdr_w, json={"title": "S"}
        ).json()["id"]
        r_miss = client.post(
            f"/v2/sessions/{sid_miss}/runs",
            headers=hdr_w,
            json={"lang": "bash", "code": "pwd"},
        )
        assert r_miss.status_code == 201
        miss_body = r_miss.json()
        assert miss_body["status"] == "error"
        assert miss_body["ended_at"] is not None
        items_miss = read_items(app.state.store.conn, sid_miss, after=0, limit=50)
        assert any(
            isinstance(it.data, CodeResult) and it.data.status == "error" and it.run_id == miss_body["id"]
            for it in items_miss
        )


# ---------------------------------------------------------------------------
# 8. O19 P2-4: osd.llm(schema=...) calls llm.json, charges budget & persists LlmCall
# ---------------------------------------------------------------------------


def test_o19_p2_4_osd_llm_schema_uses_llm_json_and_charges_budget(tmp_path: Path) -> None:
    store = StoreDB(tmp_path / "osd_llm.db")
    with store.tx() as db:
        db.execute(
            "INSERT INTO project (id, name, root_path, created_at) VALUES ('p1', 'P', ?, 1)",
            (str(tmp_path),),
        )
        db.execute(
            "INSERT INTO session (id, project_id, created_at, updated_at) VALUES ('s1', 'p1', 1, 1)"
        )

    def _json_handler(call_no: int, _req: LlmRequest, _schema: Mapping[str, Any]) -> tuple[bytes, LlmEvent]:
        if call_no == 1:
            return (
                b'{"study_n": 142, "significant": true}',
                LlmEvent(kind="end", usage=(100, 25, 0), stop="end"),
            )
        return b"", LlmEvent(kind="end", usage=(80, 10, 0), stop="schema_failed")

    llm = _ScriptedLlm(lambda _n, _r: [], json_handler=_json_handler)
    loop = TurnLoop(store.conn, llm, default_model="claude-sonnet-4-6")
    budget = TurnBudget(max_tokens=100_000, max_spend_uusd=10_000_000)

    schema = {
        "type": "object",
        "properties": {"study_n": {"type": "integer"}, "significant": {"type": "boolean"}},
        "required": ["study_n", "significant"],
    }
    res = asyncio.run(
        loop.cell_host_call(
            session_id="s1",
            project_id="p1",
            turn_id=None,
            budget=budget,
            method="llm",
            args={"prompt": "Extract study_n", "schema": schema, "max_tokens": 256},
        )
    )
    assert res == {"study_n": 142, "significant": True}
    assert len(llm.json_requests) == 1
    assert len(llm.stream_requests) == 0
    assert llm.json_requests[0][1] == schema
    assert budget.tokens == 125
    assert budget.spent_uusd > 0

    # Schema failure raises ValueError while still settling budget & persisting LlmCall(stop='schema_failed').
    with pytest.raises(ValueError, match="JSON schema validation"):
        asyncio.run(
            loop.cell_host_call(
                session_id="s1",
                project_id="p1",
                turn_id=None,
                budget=budget,
                method="llm",
                args={"prompt": "Bad output", "schema": schema},
            )
        )
    assert budget.tokens == 215
    llm_calls = [
        it.data for it in read_items(store.conn, "s1", after=0, limit=50) if isinstance(it.data, LlmCall)
    ]
    assert len(llm_calls) == 2
    assert llm_calls[0].stop == "end"
    assert llm_calls[1].stop == "schema_failed"
    store.close()


# ---------------------------------------------------------------------------
# 9. O19 P2-5: PATCH /v2/settings allows providers.*.credential_name while blocking secrets
# ---------------------------------------------------------------------------


def test_o19_p2_5_settings_allows_provider_credential_name_and_blocks_secrets(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    dd = tmp_path / "dd"
    ws.mkdir()
    sec = _sec()

    app = v1_app.build_v1_app(data_dir=dd, workspace=ws, security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        # Allowed: non-secret credential_name reference inside providers.<name>
        r_ok = client.patch(
            "/v2/settings",
            headers=hdr_w,
            json={
                "providers": {
                    "custom_local": {
                        "base_url": "http://127.0.0.1:8000/v1",
                        "kind": "openai_chat",
                        "credential_name": "custom_local_cred",
                    }
                }
            },
        )
        assert r_ok.status_code == 200
        got = client.get("/v2/settings", headers=hdr_r).json()["settings"]
        assert got["providers"]["custom_local"]["credential_name"] == "custom_local_cred"

        # Still blocked: cleartext secrets inside providers or top-level credential_name
        for bad_payload in (
            {"providers": {"p": {"base_url": "http://127.0.0.1:8000", "api_key": "nope"}}},
            {"providers": {"p": {"base_url": "http://127.0.0.1:8000", "token": "nope"}}},
            {"providers": {"p": {"base_url": "http://127.0.0.1:8000", "secret": "nope"}}},
            {"providers": {"p": {"base_url": "http://127.0.0.1:8000", "password": "nope"}}},
            {"providers": {"p": {"base_url": "http://127.0.0.1:8000", "credential": "nope"}}},
            {"credential_name": "outside_providers"},
        ):
            r_bad = client.patch("/v2/settings", headers=hdr_w, json=bad_payload)
            assert r_bad.status_code == 422
            assert r_bad.json()["error"]["code"] == "secret_not_allowed"


# ---------------------------------------------------------------------------
# 10. O19 P3-1..3: Credential whitespace strip, 0644 -> 400 hint, Auto model persistence
# ---------------------------------------------------------------------------


def test_o19_p3_1_2_3_credentials_strip_permissions_400_and_auto_model_persistence(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    dd = tmp_path / "dd"
    ws.mkdir()
    sec = _sec()

    # P3-1a: FileCredentialStore.put strips leading/trailing whitespace & newlines
    direct_store = FileCredentialStore(tmp_path / "direct_creds.json")
    synth_val = "val-" + "trimmed-" + "secret"
    direct_store.put("my_key", f"  \t{synth_val}\r\n ")
    assert direct_store.get("my_key") == synth_val
    with pytest.raises(ValueError, match="empty"):
        direct_store.put("blank_key", "   \r\n\t  ")

    # P3-1b & P3-2: API PUT strips whitespace, rejects whitespace-only with 422,
    # and maps loose 0644 credentials.json to 400 credential_store_permissions with chmod hint.
    app = v1_app.build_v1_app(data_dir=dd, workspace=ws, security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        r_ws = client.put("/v2/credentials/empty_c", headers=hdr_w, json={"value": "  \n  "})
        assert r_ws.status_code == 422

        r_put = client.put(
            "/v2/credentials/custom_k",
            headers=hdr_w,
            json={"value": f"  {synth_val}\n"},
        )
        assert r_put.status_code == 200
        assert app.state.runtime.credentials.get("custom_k") == synth_val

        # Loosen permissions to 0644 -> GET/PUT/DELETE return 400 credential_store_permissions
        creds_file = dd / "credentials.json"
        os.chmod(creds_file, 0o644)
        try:
            for resp in (
                client.get("/v2/credentials", headers=hdr_r),
                client.put("/v2/credentials/another_k", headers=hdr_w, json={"value": synth_val}),
                client.delete("/v2/credentials/custom_k", headers=hdr_w),
            ):
                assert resp.status_code == 400
                err = resp.json()["error"]
                assert err["code"] == "credential_store_permissions"
                assert "chmod 600" in err["message"]
        finally:
            os.chmod(creds_file, 0o600)

    # P3-3: Auto run's chosen model persists across daemon restart & resumes with same model
    dd_auto = tmp_path / "dd_auto"
    seen_before: list[str] = []
    seen_after: list[str] = []

    llm1 = _ScriptedLlm(
        lambda _n, r: (
            seen_before.append(r.model)
            or [
                LlmEvent(kind="text", text="Pre-restart."),
                LlmEvent(kind="end", usage=(10, 5, 0), stop="end"),
            ]
        )
    )
    rt1 = _with_llm_runtime(ws, dd_auto, llm1)
    app1 = v1_app.build_v1_app(
        data_dir=dd_auto,
        workspace=ws,
        runtime=rt1,
        security=sec,
        default_model="default-other-model",
        auto_drive=False,
    )
    with TestClient(app1, base_url=BASE_URL) as client1:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        pid = client1.post("/v2/projects", headers=hdr_w, json={"name": "PA", "root_path": str(ws)}).json()["id"]
        sid = client1.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "SA"}).json()["id"]
        r_start = client1.post(
            f"/v2/sessions/{sid}/auto",
            headers=hdr_w,
            json={
                "goal": "Persist model",
                "done_when": "Done",
                "accept_no_sandbox": True,
                "model": "chosen/custom-auto-model",
            },
        )
        assert r_start.status_code == 202
        aid = r_start.json()["id"]
        # Internal auto_model:* key must not pollute GET /v2/settings.
        settings_out = client1.get("/v2/settings", headers=hdr_r).json()["settings"]
        assert not any(k.startswith("auto_model:") for k in settings_out)

    # Simulate daemon restart: fresh app + store on same data_dir (empty in-memory _run_models).
    llm2 = _ScriptedLlm(
        lambda _n, r: (
            seen_after.append(r.model)
            or [
                LlmEvent(
                    kind="tool_call",
                    tool={
                        "id": "fin_1",
                        "name": "auto_finish",
                        "args": {"met": True, "summary": "Finished after restart."},
                    },
                ),
                LlmEvent(kind="end", usage=(10, 5, 0), stop="tool_use"),
            ]
        )
    )
    rt2 = _with_llm_runtime(ws, dd_auto, llm2)
    app2 = v1_app.build_v1_app(
        data_dir=dd_auto,
        workspace=ws,
        runtime=rt2,
        security=sec,
        default_model="default-other-model",
        auto_drive=False,
    )
    with TestClient(app2, base_url=BASE_URL) as client2:
        hdr_w = _hdr(sec, mutate=True)
        # recover_on_boot paused the running auto_run; model_for restores persisted model from DB!
        assert app2.state.ctx.auto_mode.row(aid)["state"] == "paused"
        assert app2.state.ctx.auto_mode.model_for(aid) == "chosen/custom-auto-model"

        r_res = client2.post(f"/v2/auto/{aid}/resume", headers=hdr_w, json={})
        assert r_res.status_code == 200
        asyncio.run(app2.state.ctx.auto_mode.drive(aid))
        assert seen_after == ["chosen/custom-auto-model"]
        assert app2.state.ctx.auto_mode.row(aid)["state"] == "done"
