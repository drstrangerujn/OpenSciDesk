"""Comprehensive O18 Branch F1 regression tests for v1_app, api/, and control/."""

from __future__ import annotations

import asyncio
import io
import time
import zipfile
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

import openscidesk.v1_app as v1_app
from openscidesk.api.app import create_app
from openscidesk.api.cell_exec import MAX_CELL_OUTPUT_BYTES, _RunCellHost, execute_cell_run
from openscidesk.api.context import MAX_FILE_LOCKS, MAX_IDEMPOTENCY_ENTRIES
from openscidesk.api.review_util import gather_review_payload
from openscidesk.api.security import SecurityConfig
from openscidesk.api.ws import SERVER_FRAME_DECODER, Live
from openscidesk.api.ws_pump import WsPump
from openscidesk.control.events import (
    AssistantMsg,
    Compaction,
    LlmCall,
    ToolResult,
    TurnEnd,
    UserMsg,
)
from openscidesk.control.ledger import (
    append_item,
    finish_run,
    read_items,
    record_reported_value,
    record_run_start,
    session_evidence,
)
from openscidesk.control.subagents import SubagentRunner
from openscidesk.control.turns import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    DEFAULT_SYSTEM_PROMPT,
    ToolOutcome,
    TurnBudget,
    TurnLoop,
    TurnRequest,
    _build_history_messages,
)
from openscidesk.runtime.build import RuntimeConfig, build_runtime
from openscidesk.runtime.llm.client import MultiProviderLlm, ProviderConfig
from openscidesk.runtime.ports import (
    CellEvent,
    CellHost,
    JobSpec,
    JobState,
    LlmEvent,
    LlmRequest,
    Price,
    Runtime,
    SandboxSpec,
    VarInfo,
)
from openscidesk.store import StoreDB

BASE_URL = "http://127.0.0.1:8765"
ORIGIN = "http://127.0.0.1:8765"


def _sec() -> SecurityConfig:
    return SecurityConfig(
        auth_token="o18-test-auth-token",
        launch_token="o18-test-launch-token",
        server_port=8765,
    )


def _hdr(sec: SecurityConfig, *, mutate: bool = False) -> dict[str, str]:
    h = {"Authorization": f"Bearer {sec.auth_token}", "Origin": ORIGIN}
    if mutate:
        h["X-OSD"] = "1"
    return h


class _ScriptedLlm:
    def __init__(self, handler: Any, *, is_local: bool = False) -> None:
        self._handler = handler
        self.is_local = is_local
        self.requests: list[LlmRequest] = []

    async def stream(self, req: LlmRequest) -> AsyncIterator[LlmEvent]:
        self.requests.append(req)
        events = self._handler(len(self.requests), req)
        if asyncio.iscoroutine(events):
            events = await events
        for ev in events:
            yield ev

    async def json(
        self, req: LlmRequest, schema: Mapping[str, Any]
    ) -> tuple[bytes, LlmEvent]:
        self.requests.append(req)
        return b'{"findings": []}', LlmEvent(kind="end", usage=(50, 20, 0), stop="end")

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
# 1. N-P0-1: Provider/model config loading, credentials API, Stage 2 auto-build,
#    503 provider_not_configured, AutoStart.model, CLI flags
# ---------------------------------------------------------------------------


def test_n_p0_1_provider_config_credentials_api_stage2_and_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(k, raising=False)

    ws = tmp_path / "ws"
    dd = tmp_path / "data"
    ws.mkdir()
    sec = _sec()
    app = v1_app.build_v1_app(data_dir=dd, workspace=ws, security=sec)

    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "P", "root_path": str(ws)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]

        # No provider configured -> clean 503 provider_not_configured (not mid-turn failure)
        r_turn = client.post(f"/v2/sessions/{sid}/turns", headers=hdr_w, json={"text": "Hello"})
        assert r_turn.status_code == 503
        assert r_turn.json()["error"]["code"] == "provider_not_configured"

        r_auto = client.post(
            f"/v2/sessions/{sid}/auto",
            headers=hdr_w,
            json={"goal": "g", "done_when": "d", "accept_no_sandbox": True, "model": "claude-sonnet-4-6"},
        )
        assert r_auto.status_code == 503
        assert r_auto.json()["error"]["code"] == "provider_not_configured"
        assert app.state.ctx.stage2_reviewer is None

        # /v2/settings still rejects cleartext secret keys
        r_bad_set = client.patch("/v2/settings", headers=hdr_w, json={"anthropic_api_key": "nope"})
        assert r_bad_set.status_code == 422
        assert r_bad_set.json()["error"]["code"] == "secret_not_allowed"

        # Credentials API: write-only PUT, GET returns names only (NEVER values), reloads providers + Stage 2
        assert client.get("/v2/credentials", headers=hdr_r).json() == {"names": []}
        synth_key = "test-" + "anthropic-" + "secret-val"
        r_put = client.put("/v2/credentials/anthropic_api_key", headers=hdr_w, json={"value": synth_key})
        assert r_put.status_code == 200
        assert synth_key not in r_put.text
        r_list = client.get("/v2/credentials", headers=hdr_r)
        assert r_list.status_code == 200
        assert r_list.json() == {"names": ["anthropic_api_key"]}
        assert synth_key not in r_list.text

        assert app.state.ctx.default_model == "claude-sonnet-4-6"
        assert app.state.ctx.turn_loop.default_model == "claude-sonnet-4-6"
        assert app.state.ctx.reviewer_model == "claude-haiku-4-5"
        assert app.state.ctx.stage2_reviewer is not None
        assert isinstance(app.state.runtime.llm, MultiProviderLlm)
        assert "anthropic" in app.state.runtime.llm._providers

        # Custom OpenAI-compatible endpoint via settings reloads cleanly
        r_set = client.patch(
            "/v2/settings",
            headers=hdr_w,
            json={
                "providers": {
                    "local_vllm": {
                        "kind": "openai_chat",
                        "base_url": "http://127.0.0.1:8000/v1",
                        "models": ["qwen-local"],
                    }
                },
                "default_model": "local_vllm/qwen-local",
            },
        )
        assert r_set.status_code == 200
        assert app.state.ctx.default_model == "local_vllm/qwen-local"
        assert "local_vllm" in app.state.runtime.llm._providers

        # Deleting credential removes anthropic provider
        r_del = client.delete("/v2/credentials/anthropic_api_key", headers=hdr_w)
        assert r_del.status_code == 200
        assert client.get("/v2/credentials", headers=hdr_r).json() == {"names": []}
        assert "anthropic" not in app.state.runtime.llm._providers

    # Env vars & CLI overrides populate providers, default_model, reviewer_model, and Stage 2
    monkeypatch.setenv("OPENAI_API_KEY", "test-" + "openai-" + "key-12345")
    dd2 = tmp_path / "data2"
    app2 = v1_app.build_v1_app(
        data_dir=dd2,
        workspace=ws,
        security=sec,
        default_model="gpt-5.4",
        reviewer_model="gpt-5-mini",
    )
    try:
        assert app2.state.ctx.default_model == "gpt-5.4"
        assert app2.state.ctx.turn_loop.default_model == "gpt-5.4"
        assert app2.state.ctx.reviewer_model == "gpt-5-mini"
        assert app2.state.ctx.stage2_reviewer is not None
        assert "openai" in app2.state.runtime.llm._providers
    finally:
        app2.state.store.close()
        if app2.state.data_dir_lock is not None:
            app2.state.data_dir_lock.release()


def test_n_p0_1_auto_start_accepts_model_and_forwards_to_turn_request(tmp_path: Path) -> None:
    ws = tmp_path / "ws_auto"
    dd = tmp_path / "dd_auto"
    ws.mkdir()
    sec = _sec()
    seen_models: list[str] = []

    def _script(call_no: int, req: LlmRequest) -> list[LlmEvent]:
        seen_models.append(req.model)
        return [
            LlmEvent(
                kind="tool_call",
                tool={"id": "fin_1", "name": "auto_finish", "args": {"met": True, "summary": "Done cleanly."}},
            ),
            LlmEvent(kind="end", usage=(20, 10, 0), stop="tool_use"),
        ]

    rt = _with_llm_runtime(ws, dd, _ScriptedLlm(_script))
    app = v1_app.build_v1_app(
        data_dir=dd, workspace=ws, runtime=rt, security=sec, default_model="claude-sonnet-4-6"
    )
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "P", "root_path": str(ws)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]
        r = client.post(
            f"/v2/sessions/{sid}/auto",
            headers=hdr_w,
            json={
                "goal": "Check",
                "done_when": "Done",
                "accept_no_sandbox": True,
                "model": "gpt-5.4",
            },
        )
        assert r.status_code == 202
        aid = r.json()["id"]
        for _ in range(80):
            st = client.get(f"/v2/auto/{aid}", headers=hdr_r).json()["state"]
            if st == "done":
                break
            time.sleep(0.02)
        assert seen_models == ["gpt-5.4"]


# ---------------------------------------------------------------------------
# 2. N-P1-1: Sensitive paths blocked in tools (with & without HostPort) and files routes
# ---------------------------------------------------------------------------


def test_n_p1_1_sensitive_paths_blocked_in_tools_and_files_routes(tmp_path: Path) -> None:
    ws = tmp_path / "ws_sec"
    dd = tmp_path / "dd_sec"
    ws.mkdir()
    sensitive_files = [
        ".env",
        ".env.production",
        ".openscidesk/v1/credentials.json",
        "credentials.json",
        ".netrc",
        ".npmrc",
        "id_rsa",
        "id_ed25519",
        ".git-credentials",
        ".pypirc",
        ".Renviron",
    ]
    for rel in sensitive_files:
        p = ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("TOP_SECRET_VALUE=1", encoding="utf-8")
    (ws / "public.txt").write_text("hello world", encoding="utf-8")
    (ws / "sneaky_link.txt").symlink_to(ws / ".env")

    sec = _sec()
    app = v1_app.build_v1_app(data_dir=dd, workspace=ws, security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "SecP", "root_path": str(ws)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "SecS"}).json()["id"]

        # Files route: directory listing hides all sensitive files & symlink to .env
        r_ls = client.get(f"/v2/projects/{pid}/files", headers=hdr_r)
        assert r_ls.status_code == 200
        listed = {it["path"] for it in r_ls.json()["items"]}
        assert "public.txt" in listed
        for rel in (".env", "credentials.json", ".netrc", "id_rsa", "sneaky_link.txt"):
            assert rel not in listed

        # Files route: GET / PUT / DELETE all return 403 sensitive_path_blocked
        for rel in (".env", ".openscidesk/v1/credentials.json", "credentials.json", ".Renviron", "sneaky_link.txt"):
            assert client.get(f"/v2/projects/{pid}/file", params={"path": rel}, headers=hdr_r).status_code == 403
            assert client.put(f"/v2/projects/{pid}/file", params={"path": rel}, headers=hdr_w, content=b"x").status_code == 403
            assert client.delete(f"/v2/projects/{pid}/file", params={"path": rel}, headers=hdr_w).status_code == 403

        # Tools (both WITH LocalHost AND with host=None fallback!) block every sensitive file
        registry = app.state.tool_registry
        from openscidesk.api.tools import _CURRENT_TOOL_CTX, ToolRunContext

        async def _check_tools() -> None:
            tok = _CURRENT_TOOL_CTX.set(ToolRunContext(sid, pid, str(ws)))
            try:
                for mode in ("with_host", "no_host"):
                    orig_host = app.state.ctx.host
                    orig_factory = app.state.ctx.host_for_root
                    if mode == "no_host":
                        app.state.ctx.host = None
                        app.state.ctx.host_for_root = None
                    try:
                        ls_out = await registry.execute("ls", {}, 5.0)
                        assert ls_out.status == "ok"
                        assert "public.txt" in ls_out.preview
                        assert ".env" not in ls_out.preview
                        assert "credentials.json" not in ls_out.preview
                        for rel in sensitive_files:
                            ro = await registry.execute("read_file", {"path": rel}, 5.0)
                            assert ro.status == "error", f"{mode}: read_file allowed {rel}"
                            assert "TOP_SECRET_VALUE" not in ro.preview
                            wo = await registry.execute("write_file", {"path": rel, "content": "hack"}, 5.0)
                            assert wo.status == "error", f"{mode}: write_file allowed {rel}"
                        ok_r = await registry.execute("read_file", {"path": "public.txt"}, 5.0)
                        assert ok_r.status == "ok" and "hello world" in ok_r.preview
                    finally:
                        app.state.ctx.host = orig_host
                        app.state.ctx.host_for_root = orig_factory
            finally:
                _CURRENT_TOOL_CTX.reset(tok)

        asyncio.run(_check_tools())


# ---------------------------------------------------------------------------
# 3. N-P1-3, N-P1-4, N-P1-6, P2-7, P2-8, P2-20, P2-21: Cell execution & host bridge
# ---------------------------------------------------------------------------


def test_n_p1_3_cell_llm_charges_budget_clamps_max_tokens_and_records_llm_call(tmp_path: Path) -> None:
    ws = tmp_path / "ws_llm"
    ws.mkdir()
    store = StoreDB(tmp_path / "osd.db")
    seen_max_tokens: list[int] = []

    def _handler(_n: int, req: LlmRequest) -> list[LlmEvent]:
        seen_max_tokens.append(req.max_output_tokens)
        return [
            LlmEvent(kind="text", text="cell reply"),
            LlmEvent(kind="end", usage=(1000, 1000, 0), stop="end"),
        ]

    llm = _ScriptedLlm(_handler)
    app = create_app(store, llm=llm, security=_sec())
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_w = _hdr(app.state.security, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "P", "root_path": str(ws)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]

        # Tight spend cap: $0.005 (5,000 uusd); each call worst-case is ~12,300 uusd if max_tokens=4096
        budget = TurnBudget(max_spend_uusd=5_000)
        bridge = _RunCellHost(app.state.ctx, project_id=pid, project_root=str(ws), session_id=sid, budget=budget)

        # Exceeding spend cap raises Stop("budget_spend")!
        with pytest.raises(Exception, match="budget_spend"):
            asyncio.run(bridge.call("r1", "llm", {"prompt": "big", "max_tokens": 99_999}))

        # With sufficient cap, max_tokens is clamped to 4096, budget is charged, and LlmCall is recorded!
        budget2 = TurnBudget(max_spend_uusd=500_000)
        bridge2 = _RunCellHost(app.state.ctx, project_id=pid, project_root=str(ws), session_id=sid, budget=budget2)
        res = asyncio.run(bridge2.call("r2", "llm", {"prompt": "hello", "max_tokens": 50_000}))
        assert res == "cell reply"
        assert seen_max_tokens[-1] == 4096
        assert budget2.spent_uusd > 0 and budget2.tokens == 2000
        llm_items = [it for it in read_items(store.conn, sid) if isinstance(it.data, LlmCall)]
        assert len(llm_items) == 1
        assert llm_items[0].data.tokens_in == 1000
    store.close()


def test_n_p1_4_osd_submit_requires_remote_job_approval_and_records_run(tmp_path: Path) -> None:
    ws = tmp_path / "ws_sub"
    ws.mkdir()
    store = StoreDB(tmp_path / "osd.db")

    class _FakeCompute:
        def __init__(self) -> None:
            self.submitted: list[JobSpec] = []

        async def submit(self, job: JobSpec) -> str:
            self.submitted.append(job)
            return f"slurm_{len(self.submitted)}"

        async def poll(self, host: str, refs: Sequence[str]) -> list[JobState]:
            return []

    comp = _FakeCompute()
    app = create_app(store, compute=comp, security=_sec())
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_w = _hdr(app.state.security, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "P", "root_path": str(ws)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]
        bridge = _RunCellHost(app.state.ctx, project_id=pid, project_root=str(ws), session_id=sid)

        async def _test_denied_then_approved() -> None:
            # Denied remote_job approval -> PermissionError, 0 jobs submitted
            async def _deny() -> None:
                for _ in range(50):
                    if app.state.ctx.approval_waiters:
                        aid = next(iter(app.state.ctx.approval_waiters))
                        row = store.fetchone("SELECT trigger, action_sha256 FROM approval WHERE id = ?", (aid,))
                        assert row is not None and row["trigger"] == "remote_job"
                        app.state.ctx.approvals.decide(
                            aid, decision="denied", action_sha256=str(row["action_sha256"]), scope="once"
                        )
                        app.state.ctx.resolve_approval_waiter(aid, ("denied", None))
                        return
                    await asyncio.sleep(0.01)

            t = asyncio.create_task(_deny())
            with pytest.raises(PermissionError):
                await bridge.call("r_cell", "submit", {"host": "hpc01", "script": "echo hi", "resources": {"cpus": 64}})
            await t
            assert len(comp.submitted) == 0

            # Approved remote_job -> submits and creates durable remote run row
            async def _approve() -> None:
                for _ in range(50):
                    if app.state.ctx.approval_waiters:
                        aid = next(iter(app.state.ctx.approval_waiters))
                        row = store.fetchone("SELECT action_sha256 FROM approval WHERE id = ?", (aid,))
                        assert row is not None
                        app.state.ctx.approvals.decide(
                            aid, decision="approved", action_sha256=str(row["action_sha256"]), scope="once"
                        )
                        app.state.ctx.resolve_approval_waiter(aid, ("approved", None))
                        return
                    await asyncio.sleep(0.01)

            t2 = asyncio.create_task(_approve())
            ref = await bridge.call("r_cell", "submit", {"host": "hpc01", "script": "echo hi", "resources": {"cpus": 16}})
            await t2
            assert ref == "slurm_1"
            assert len(comp.submitted) == 1
            rrow = store.fetchone("SELECT * FROM run WHERE remote_ref = ?", ("slurm_1",))
            assert rrow is not None
            assert rrow["target"] == "hpc01"
            assert rrow["status"] == "queued"

        asyncio.run(_test_denied_then_approved())
    store.close()


def test_n_p1_6_p2_7_p2_8_p2_20_p2_21_cell_cancel_user_approval_reentry_ask_timeout_and_output_cap(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws_cell"
    ws.mkdir()
    store = StoreDB(tmp_path / "osd.db")

    class _ControllableKernel:
        def __init__(self) -> None:
            self.interrupted: list[str] = []

        async def start(self, kernel_id: str, lang: Any, env: str, sandbox: SandboxSpec) -> None:
            return None

        async def execute(
            self, kernel_id: str, run_id: str, code: str, timeout_s: float, host: CellHost
        ) -> AsyncIterator[CellEvent]:
            if code == "SLOW_CANCEL":
                yield CellEvent(kind="stdout", text="started\n")
                await asyncio.sleep(10.0)
                yield CellEvent(kind="done", status="ok", ms=10)
            elif code == "ASK_PAUSE":
                ans = await host.call(run_id, "ask", {"question": "Proceed?", "options": ["yes"]})
                yield CellEvent(kind="stdout", text=f"ans={ans}\n")
                yield CellEvent(kind="done", status="ok", ms=5)
            elif code == "REENTER":
                await host.call(run_id, "tool", {"name": "run_python", "args": {"code": "1+1"}})
                yield CellEvent(kind="done", status="ok", ms=1)
            elif code == "USER_WRITE_TOOL":
                res = await host.call(
                    run_id, "tool", {"name": "write_file", "args": {"path": "out.txt", "content": "ok"}}
                )
                yield CellEvent(kind="stdout", text=str(res))
                yield CellEvent(kind="done", status="ok", ms=1)
            elif code == "HUGE_OUT":
                chunk = "A" * 524_288  # 512 KiB
                for _ in range(6):  # 3 MiB total > 2 MiB cap
                    yield CellEvent(kind="stdout", text=chunk)
                yield CellEvent(kind="done", status="ok", ms=5)

        async def interrupt(self, kernel_id: str) -> None:
            self.interrupted.append(kernel_id)

        async def variables(self, kernel_id: str, limit: int = 200) -> list[VarInfo]:
            return []

        async def env_lock(self, kernel_id: str) -> bytes:
            return b'{"v":1,"lang":"python","packages":[]}'

        async def stop(self, kernel_id: str) -> None:
            return None

    kern = _ControllableKernel()
    app = create_app(store, kernel=kern, security=_sec())
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_w = _hdr(app.state.security, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "P", "root_path": str(ws)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]

        async def _run_all() -> None:
            # N-P1-6: Cancelling running cell finalizes run as 'interrupted' + CodeResult + re-raises
            task = asyncio.create_task(
                execute_cell_run(
                    app.state.ctx, session_id=sid, project_id=pid, project_root=str(ws), lang="python", code="SLOW_CANCEL"
                )
            )
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            r_int = store.fetchone("SELECT status FROM run WHERE session_id = ? ORDER BY ledger_no DESC LIMIT 1", (sid,))
            assert r_int is not None and r_int["status"] == "interrupted"

            # P2-20a: Cell timeout pauses during osd.ask (timeout=0.15s survives 0.3s human wait)
            async def _answer_after_delay() -> None:
                for _ in range(50):
                    if app.state.ctx.approval_waiters:
                        await asyncio.sleep(0.30)
                        aid = next(iter(app.state.ctx.approval_waiters))
                        row = store.fetchone("SELECT action_sha256 FROM approval WHERE id = ?", (aid,))
                        assert row is not None
                        app.state.ctx.approvals.decide(
                            aid, decision="approved", action_sha256=str(row["action_sha256"]), scope="once", answer="GO"
                        )
                        app.state.ctx.resolve_approval_waiter(aid, ("approved", "GO"))
                        return
                    await asyncio.sleep(0.01)

            ans_t = asyncio.create_task(_answer_after_delay())
            res_ask = await execute_cell_run(
                app.state.ctx,
                session_id=sid,
                project_id=pid,
                project_root=str(ws),
                lang="python",
                code="ASK_PAUSE",
                timeout_s=0.15,
            )
            await ans_t
            assert res_ask["status"] == "ok" and "ans=GO" in res_ask["output"]

            # P2-20b: Cancelling cell while awaiting osd.ask expires the pending approval
            ask_task = asyncio.create_task(
                execute_cell_run(
                    app.state.ctx,
                    session_id=sid,
                    project_id=pid,
                    project_root=str(ws),
                    lang="python",
                    code="ASK_PAUSE",
                    timeout_s=5.0,
                )
            )
            for _ in range(50):
                if app.state.ctx.approval_waiters:
                    break
                await asyncio.sleep(0.01)
            aid_pending = next(iter(app.state.ctx.approval_waiters))
            ask_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await ask_task
            ap_after = store.fetchone("SELECT status FROM approval WHERE id = ?", (aid_pending,))
            assert ap_after is not None and ap_after["status"] == "expired"

            # P2-8: Re-entrant osd.tool("run_python") fails immediately instead of deadlocking
            t0 = time.monotonic()
            res_re = await execute_cell_run(
                app.state.ctx,
                session_id=sid,
                project_id=pid,
                project_root=str(ws),
                lang="python",
                code="REENTER",
                timeout_s=5.0,
            )
            assert time.monotonic() - t0 < 2.0
            assert res_re["status"] == "error"
            assert "Re-entrant" in str(res_re["error"])

            # P2-7: User-triggered cell (turn_id=None) using approved tool passes turn_id=None (no FK error)
            async def _approve_write() -> None:
                for _ in range(50):
                    if app.state.ctx.approval_waiters:
                        aid = next(iter(app.state.ctx.approval_waiters))
                        row = store.fetchone("SELECT turn_id, action_sha256 FROM approval WHERE id = ?", (aid,))
                        assert row is not None and row["turn_id"] is None
                        app.state.ctx.approvals.decide(
                            aid, decision="approved", action_sha256=str(row["action_sha256"]), scope="once"
                        )
                        app.state.ctx.resolve_approval_waiter(aid, ("approved", None))
                        return
                    await asyncio.sleep(0.01)

            wt = asyncio.create_task(_approve_write())
            res_uw = await execute_cell_run(
                app.state.ctx,
                session_id=sid,
                project_id=pid,
                project_root=str(ws),
                lang="python",
                code="USER_WRITE_TOOL",
                turn_id=None,
            )
            await wt
            assert res_uw["status"] == "ok"
            assert (ws / "out.txt").read_text("utf-8") == "ok"

            # P2-21: Output > 2 MiB is truncated with explicit notice
            res_big = await execute_cell_run(
                app.state.ctx,
                session_id=sid,
                project_id=pid,
                project_root=str(ws),
                lang="python",
                code="HUGE_OUT",
            )
            assert res_big["status"] == "ok"
            assert "output truncated:" in res_big["output"]
            assert "1048576 bytes omitted" in res_big["output"]
            assert len(res_big["output"].encode("utf-8")) <= MAX_CELL_OUTPUT_BYTES + 128

        asyncio.run(_run_all())
    store.close()


# ---------------------------------------------------------------------------
# 4. N-P1-5: _LazyStartKernel never wipes state on error text containing "lost"
# ---------------------------------------------------------------------------


def test_n_p1_5_clostridium_error_does_not_wipe_kernel_state(tmp_path: Path) -> None:
    ws = tmp_path / "ws_clost"
    dd = tmp_path / "dd_clost"
    ws.mkdir()
    sec = _sec()
    app = v1_app.build_v1_app(data_dir=dd, workspace=ws, security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_w = _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "P", "root_path": str(ws)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]

        r1 = client.post(f"/v2/sessions/{sid}/runs", headers=hdr_w, json={"lang": "python", "code": "keep_me = 42"})
        assert r1.status_code == 201 and r1.json()["status"] == "ok"
        epoch1 = r1.json()["kernel_epoch"]

        # Error containing substring "lost" ("Clostridium") MUST NOT reset kernel or bump epoch!
        r2 = client.post(
            f"/v2/sessions/{sid}/runs",
            headers=hdr_w,
            json={"lang": "python", "code": "raise KeyError('Clostridium')"},
        )
        assert r2.status_code == 201 and r2.json()["status"] == "error"

        r3 = client.post(
            f"/v2/sessions/{sid}/runs",
            headers=hdr_w,
            json={"lang": "python", "code": "print(f'survived={keep_me}')"},
        )
        assert r3.status_code == 201 and r3.json()["status"] == "ok"
        assert "survived=42" in r3.json()["output"]
        assert r3.json()["kernel_epoch"] == epoch1


# ---------------------------------------------------------------------------
# 5. N-P1-8, P2-11, P2-12, P2-13: Reviews ordering, project isolation, dismissed gates, user/tool sources
# ---------------------------------------------------------------------------


def test_n_p1_8_p2_11_p2_12_p2_13_reviews_hardening(tmp_path: Path) -> None:
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    dd = tmp_path / "dd_rev"
    sec = _sec()
    app = v1_app.build_v1_app(data_dir=dd, workspace=ws1, security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_w = _hdr(sec, mutate=True)
        p1 = client.post("/v2/projects", headers=hdr_w, json={"name": "P1", "root_path": str(ws1)}).json()["id"]
        p2 = client.post("/v2/projects", headers=hdr_w, json={"name": "P2", "root_path": str(ws2)}).json()["id"]
        s1 = client.post(f"/v2/projects/{p1}/sessions", headers=hdr_w, json={"title": "S1"}).json()["id"]

        # Create 12 runs; run 3 belongs to subject turn t_subj, runs 0..11 otherwise
        store = app.state.store
        with store.tx() as db:
            db.execute(
                """INSERT INTO turn (id, session_id, ordinal, origin, status, model, started_at, ended_at)
                   VALUES ('t_subj', ?, 1, 'user', 'done', 'm', 1, 2)""",
                (s1,),
            )
        for i in range(12):
            rid = f"r_ord_{i:02d}"
            with store._lock:
                record_run_start(
                    store.conn,
                    run_id=rid,
                    project_id=p1,
                    session_id=s1,
                    turn_id="t_subj" if i == 3 else None,
                    title=f"Run {i}",
                    lang="python",
                    code=f"x = {i}",
                    env_lock={"v": 1, "lang": "python", "packages": []},
                    status="running",
                    blob_dir=store.blobs_dir,
                )
                record_reported_value(store.conn, run_id=rid, name=f"val_{i:02d}", value=float(i))
                finish_run(store.conn, run_id=rid, status="ok", output_bytes=f"out={i}\n".encode(), blob_dir=store.blobs_dir)

        # N-P1-8: subject turn's run FIRST, then newest runs (up to 8 total)
        payload, _ = gather_review_payload(
            store,
            sid=s1,
            pid=p1,
            subject_text="Summary",
            subject_item_id=None,
            subject_av_id=None,
            turn_id="t_subj",
        )
        run_ids = [r["run_id"] for r in payload["runs"]]
        assert len(run_ids) == 8
        assert run_ids[0] == "r_ord_03"  # subject turn first!
        assert run_ids[1:] == [f"r_ord_{i:02d}" for i in range(11, 4, -1)]  # newest next!
        assert payload["reported"][0]["name"] == "val_03"
        assert payload["reported"][1]["name"] == "val_11"

        # P2-11: cross-project artifact_version_id rejected with 404
        a2 = client.post(
            f"/v2/projects/{p2}/artifacts",
            headers=hdr_w,
            json={"path": "secret_other.txt", "kind": "document", "content_text": "Other project secret"},
        ).json()
        av2_id = a2["version"]["id"]
        r_cross = client.post(
            f"/v2/sessions/{s1}/reviews", headers=hdr_w, json={"artifact_version_id": av2_id}
        )
        assert r_cross.status_code == 404

        # P2-13: numbers quoted from user_msg or ok tool_result do NOT trigger G3
        with store.tx() as db:
            append_item(db, s1, "user", UserMsg(), text="Prior study reported HR = 0.84 in 2024.")
            append_item(db, s1, "system", ToolResult(call_id="c_ok", status="ok", preview="reference AUC = 0.91"))
            append_item(
                db,
                s1,
                "assistant",
                AssistantMsg(),
                text="Consistent with the user prompt (HR = 0.84) and tool lookup (AUC = 0.91).",
            )
        r_p213 = client.post(f"/v2/sessions/{s1}/reviews", headers=hdr_w, json={})
        assert r_p213.status_code == 201
        assert r_p213.json()["gate_status"] == "pass", r_p213.json()

        # P2-12: dismissed Stage 1 gate finding does NOT return as open on re-review
        with store.tx() as db:
            append_item(db, s1, "assistant", AssistantMsg(), text="Fabricated HR = 7.77.")
        rev1 = client.post(f"/v2/sessions/{s1}/reviews", headers=hdr_w, json={}).json()
        assert len(rev1["findings"]) >= 1
        fid = rev1["findings"][0]["id"]
        assert client.patch(f"/v2/findings/{fid}", headers=hdr_w, json={"status": "dismissed"}).status_code == 200
        rev2 = client.post(f"/v2/sessions/{s1}/reviews", headers=hdr_w, json={}).json()
        assert rev2["findings"] == []
        assert "dismissed" in rev2["dropped"]


# ---------------------------------------------------------------------------
# 6. N-P1-9: Auto Mode no_progress fires on repeated identical cells & failed runs
# ---------------------------------------------------------------------------


def test_n_p1_9_identical_cells_trigger_auto_no_progress(tmp_path: Path) -> None:
    ws = tmp_path / "ws_np"
    dd = tmp_path / "dd_np"
    ws.mkdir()
    sec = _sec()

    def _script(call_no: int, req: LlmRequest) -> list[LlmEvent]:
        if call_no % 2 == 1:
            return [
                LlmEvent(
                    kind="tool_call",
                    tool={"id": f"c_{call_no}", "name": "run_python", "args": {"code": "print('same')\nosd.report('m', 1.0)"}},
                ),
                LlmEvent(kind="end", usage=(20, 10, 0), stop="tool_use"),
            ]
        return [
            LlmEvent(kind="text", text="Ran identical cell."),
            LlmEvent(kind="end", usage=(20, 10, 0), stop="end"),
        ]

    rt = _with_llm_runtime(ws, dd, _ScriptedLlm(_script))
    app = v1_app.build_v1_app(data_dir=dd, workspace=ws, runtime=rt, security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "NP", "root_path": str(ws)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]

        # Grant session approval for run_python so Auto runs unattended
        ap_r = client.post(
            "/v2/approvals",
            headers=hdr_w,
            json={"session_id": sid, "trigger": "tool", "rule": "tool:run_python", "summary": "Allow py", "action": {"tool": "run_python"}},
        ).json()
        client.post(
            f"/v2/approvals/{ap_r['id']}/decide",
            headers=hdr_w,
            json={"decision": "approved", "action_sha256": ap_r["action_sha256"], "scope": "session"},
        )

        r = client.post(
            f"/v2/sessions/{sid}/auto",
            headers=hdr_w,
            json={"goal": "Loop", "done_when": "Never", "caps": {"max_steps": 10}, "accept_no_sandbox": True},
        )
        assert r.status_code == 202
        aid = r.json()["id"]
        state = {}
        for _ in range(150):
            state = client.get(f"/v2/auto/{aid}", headers=hdr_r).json()
            if state["state"] == "paused":
                break
            time.sleep(0.03)
        assert state["state"] == "paused"
        assert state["reason"] == "no_progress"
        assert state["steps"] < 10

        # Also verify session_evidence ignores error runs
        with app.state.store._lock:
            record_run_start(
                app.state.store.conn,
                run_id="r_err_ev",
                project_id=pid,
                session_id=sid,
                turn_id=None,
                title="Err",
                lang="python",
                code="1/0",
                status="running",
                blob_dir=app.state.store.blobs_dir,
            )
            err_dig = finish_run(
                app.state.store.conn,
                run_id="r_err_ev",
                status="error",
                output_bytes=b"ZeroDivisionError",
                blob_dir=app.state.store.blobs_dir,
            )
            ev = session_evidence(app.state.store.conn, sid)
            assert f"run:{err_dig}" not in ev


# ---------------------------------------------------------------------------
# 7. N-P1-10, P2-1, P2-2, P2-3, P2-10, P2-19: TurnLoop control fixes
# ---------------------------------------------------------------------------


def test_n_p1_10_p2_1_p2_2_p2_3_p2_19_turn_loop_fixes(tmp_path: Path) -> None:
    store = StoreDB(tmp_path / "ctrl.db")
    with store.tx() as db:
        db.execute("INSERT INTO project (id, name, root_path, created_at) VALUES ('p1', 'P', ?, 1)", (str(tmp_path),))
        db.execute("INSERT INTO session (id, project_id, created_at, updated_at) VALUES ('s1', 'p1', 1, 1)")

    # N-P1-10: default max_output_tokens == 16384
    assert TurnRequest("s1", "hi", "user").max_output_tokens == 16384 == DEFAULT_MAX_OUTPUT_TOKENS

    # N-P1-10: truncated tool-call JSON stream error recovers cleanly on next round
    def _trunc_handler(call_no: int, req: LlmRequest) -> list[LlmEvent]:
        assert req.system == DEFAULT_SYSTEM_PROMPT  # P2-1 default scientific system prompt
        if call_no == 1:
            raise RuntimeError("truncated or malformed tool arguments for 'write_file': Unterminated string")
        assert "cut off or malformed JSON" in str(req.messages[-1]["content"])
        return [
            LlmEvent(kind="text", text="Recovered with HR = {{hr:.2f}}."),
            LlmEvent(kind="end", usage=(20, 10, 0), stop="truncated"),  # P2-19
        ]

    # Seed reported value so P2-2 renders {{hr:.2f}} -> 0.72 and stores bindings!
    record_run_start(
        store.conn,
        run_id="r_val",
        project_id="p1",
        session_id="s1",
        turn_id=None,
        title="R",
        lang="python",
        code="osd.report('hr', 0.724)",
        env_lock={"v": 1, "lang": "python", "packages": []},
        status="running",
    )
    record_reported_value(store.conn, run_id="r_val", name="hr", value=0.724)
    finish_run(store.conn, run_id="r_val", status="ok", output_bytes=b"0.724")

    llm = _ScriptedLlm(_trunc_handler)
    loop = TurnLoop(store.conn, llm)
    out = asyncio.run(loop.run_turn(TurnRequest("s1", "Write report", "user"), TurnBudget()))
    assert out.status == "done"
    assert out.stop_reason == "truncated"
    assert "HR = 0.72." in out.text
    assert "{{hr" not in out.text

    asst_items = [it for it in read_items(store.conn, "s1") if isinstance(it.data, AssistantMsg)]
    assert len(asst_items) == 1
    assert asst_items[0].text == "Recovered with HR = 0.72."
    assert asst_items[0].data.partial is True  # P2-19: stop="truncated" -> partial=True
    assert len(asst_items[0].data.bindings) == 1  # P2-2: bindings stored!
    b = asst_items[0].data.bindings[0]
    assert b.name == "hr" and b.shown == "0.72"
    assert asst_items[0].text[b.start : b.end] == "0.72"

    # P2-3: _build_history_messages trims strictly to a user message boundary
    with store.tx() as db:
        db.execute("INSERT INTO session (id, project_id, created_at, updated_at) VALUES ('s_trim', 'p1', 1, 1)")
    for i in range(6):
        append_item(store.conn, "s_trim", "user", UserMsg(), text=f"U{i} " + ("a" * 160))
        append_item(store.conn, "s_trim", "assistant", AssistantMsg(), text=f"A{i} " + ("b" * 160))
    msgs = _build_history_messages(store.conn, "s_trim", "t_now", "Now", max_history_tokens=90)
    assert msgs[0]["role"] == "user"
    assert msgs[-1] == {"role": "user", "content": "Now"}

    # P2-1: automatic Compaction written when history approaches max_history_tokens
    loop_c = TurnLoop(store.conn, _ScriptedLlm(lambda _n, _r: [LlmEvent(kind="text", text="OK"), LlmEvent(kind="end", usage=(10, 5, 0), stop="end")]), max_history_tokens=150)
    asyncio.run(loop_c.run_turn(TurnRequest("s_trim", "Next", "user"), TurnBudget()))
    comp_items = [it for it in read_items(store.conn, "s_trim") if isinstance(it.data, Compaction)]
    assert len(comp_items) >= 1

    store.close()


def test_p2_10_parent_cancel_during_subagent_stops_parent_immediately(tmp_path: Path) -> None:
    store = StoreDB(tmp_path / "sub.db")
    with store.tx() as db:
        db.execute("INSERT INTO project (id, name, root_path, created_at) VALUES ('p1', 'P', ?, 1)", (str(tmp_path),))
        db.execute("INSERT INTO session (id, project_id, created_at, updated_at) VALUES ('s_par', 'p1', 1, 1)")

    parent_calls = 0
    child_started = asyncio.Event()

    async def _llm_handler(call_no: int, req: LlmRequest) -> list[LlmEvent]:
        nonlocal parent_calls
        if "[Subagent task]" in str(req.messages[-1]["content"]):
            child_started.set()
            await asyncio.sleep(10.0)
            return [LlmEvent(kind="text", text="late"), LlmEvent(kind="end", usage=(10, 5, 0), stop="end")]
        parent_calls += 1
        if parent_calls == 1:
            return [
                LlmEvent(kind="tool_call", tool={"id": "sub_1", "name": "subagent", "args": {"task": "slow work"}}),
                LlmEvent(kind="end", usage=(10, 5, 0), stop="tool_use"),
            ]
        return [LlmEvent(kind="text", text="SHOULD NEVER RUN"), LlmEvent(kind="end", usage=(10, 5, 0), stop="end")]

    llm = _ScriptedLlm(_llm_handler)
    sub_holder: list[SubagentRunner] = []

    async def _exec(name: str, args: dict[str, Any], timeout_s: float) -> ToolOutcome:
        res = await sub_holder[0].delegate(
            parent_session_id="s_par", parent_origin="user", budget=TurnBudget(), task=str(args["task"])
        )
        return ToolOutcome(status="ok" if res.status == "ok" else "error", preview=res.summary or res.status)

    loop = TurnLoop(
        store.conn,
        llm,
        execute_tool=_exec,
        on_cancel_subagents=lambda sid: sub_holder[0].cancel_children(sid),
    )
    sub_holder.append(SubagentRunner(store.conn, loop))

    async def _run() -> None:
        parent_task = asyncio.create_task(
            loop.run_turn(TurnRequest("s_par", "Delegate", "user"), TurnBudget())
        )
        await asyncio.wait_for(child_started.wait(), timeout=2.0)
        # Cancel parent task directly (as happens during shutdown or external cancel)
        parent_task.cancel()
        out = await parent_task
        assert out.status == "cancelled"
        assert parent_calls == 1  # NEVER made a second LLM call!

    asyncio.run(_run())
    store.close()


# ---------------------------------------------------------------------------
# 8. P2-4: Live WS stream stays open across pre-tool AssistantMsg until TurnEnd
# ---------------------------------------------------------------------------


def test_p2_4_live_stream_continues_after_pre_tool_assistant_msg(tmp_path: Path) -> None:
    store = StoreDB(tmp_path / "ws.db")
    with store.tx() as db:
        db.execute("INSERT INTO project (id, name, root_path, created_at) VALUES ('p1', 'P', ?, 1)", (str(tmp_path),))
        db.execute("INSERT INTO session (id, project_id, created_at, updated_at) VALUES ('s1', 'p1', 1, 1)")
        db.execute(
            "INSERT INTO turn (id, session_id, ordinal, origin, status, model, started_at) VALUES ('t1', 's1', 1, 'user', 'running', 'm', 1)"
        )

    sent: list[Any] = []

    class _FakeWs:
        async def send_text(self, data: str) -> None:
            sent.append(SERVER_FRAME_DECODER.decode(data))

        async def receive_text(self) -> str:
            await asyncio.sleep(10)
            return ""

        async def close(self, code: int = 1000, reason: str = "") -> None:
            return None

    async def _run() -> None:
        pump = WsPump(_FakeWs(), boot_id="b1", db=store.conn)
        pump.subscribe("s1", 0)
        # Pre-tool assistant message persisted mid-turn
        append_item(store.conn, "s1", "assistant", AssistantMsg(partial=False), turn_id="t1", text="Running tool...")
        await pump.flush_once()
        # Live text emitted AFTER pre-tool AssistantMsg MUST still be delivered!
        pump.push_live("s1", "t1", "Final answer chunk")
        await pump.flush_once()
        live_frames = [f for f in sent if isinstance(f, Live)]
        assert any("Final answer chunk" in f.text for f in live_frames)

        # Only TurnEnd closes the live stream
        append_item(store.conn, "s1", "system", TurnEnd(status="done"), turn_id="t1")
        pump.notify("s1")
        await pump.flush_once()
        sent.clear()
        pump.push_live("s1", "t1", "Late chunk after TurnEnd")
        await pump.flush_once()
        assert not any(isinstance(f, Live) for f in sent)

    asyncio.run(_run())
    store.close()


# ---------------------------------------------------------------------------
# 9. P2-5, P2-6, P2-22: AutoMode resume conflict, interrupt_cell wiring, auto_finish review
# ---------------------------------------------------------------------------


def test_p2_5_p2_6_p2_22_auto_mode_resume_conflict_interrupt_cell_and_review(tmp_path: Path) -> None:
    ws = tmp_path / "ws_am"
    dd = tmp_path / "dd_am"
    ws.mkdir()
    sec = _sec()

    # P2-22: auto_finish with impossible p = 1.42 is rejected by Stage 1 review_fn on first try!
    def _script(call_no: int, req: LlmRequest) -> list[LlmEvent]:
        if call_no == 1:
            return [
                LlmEvent(
                    kind="tool_call",
                    tool={"id": "fin_bad", "name": "auto_finish", "args": {"met": True, "summary": "Result p = 1.42."}},
                ),
                LlmEvent(kind="end", usage=(20, 10, 0), stop="tool_use"),
            ]
        # Round 2 sees the review finding error and corrects its summary
        assert "Open review findings:" in str(req.messages[-1]["content"])
        return [
            LlmEvent(
                kind="tool_call",
                tool={"id": "fin_ok", "name": "auto_finish", "args": {"met": True, "summary": "Analysis complete without errors."}},
            ),
            LlmEvent(kind="end", usage=(20, 10, 0), stop="tool_use"),
        ]

    rt = _with_llm_runtime(ws, dd, _ScriptedLlm(_script))
    app = v1_app.build_v1_app(data_dir=dd, workspace=ws, runtime=rt, security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "AM", "root_path": str(ws)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]

        # P2-6: AutoMode has interrupt_cell callback wired in create_app
        assert app.state.ctx.auto_mode._interrupt_cell is not None

        # P2-22: auto_finish triggers review_fn, rejects p = 1.42, then accepts clean summary
        r = client.post(
            f"/v2/sessions/{sid}/auto",
            headers=hdr_w,
            json={"goal": "Verify", "done_when": "Clean", "accept_no_sandbox": True},
        )
        assert r.status_code == 202
        aid = r.json()["id"]
        for _ in range(100):
            st = client.get(f"/v2/auto/{aid}", headers=hdr_r).json()
            if st["state"] == "done":
                break
            time.sleep(0.02)
        assert st["state"] == "done" and st["reason"] == "met"
        assert len(rt.llm.requests) == 2

        # P2-5: resuming Auto while a manual turn is active returns 409 turn_active (not stranded)
        sid2 = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S2"}).json()["id"]
        aid2 = app.state.ctx.auto_mode.start(
            session_id=sid2, goal="G", done_when="D", accept_no_sandbox=True
        )
        app.state.ctx.auto_mode.pause(aid2)
        with app.state.store.tx() as db:
            db.execute(
                """INSERT INTO turn (id, session_id, ordinal, origin, status, model, started_at)
                   VALUES ('t_busy', ?, 1, 'user', 'running', 'm', 1)""",
                (sid2,),
            )
        r_res = client.post(f"/v2/auto/{aid2}/resume", headers=hdr_w, json={})
        assert r_res.status_code == 409
        assert r_res.json()["error"]["code"] == "turn_active"
        assert app.state.ctx.auto_mode.row(aid2)["state"] == "paused"


# ---------------------------------------------------------------------------
# 10. P2-14, P2-15, P2-17, P3-1: Non-Latin download, include_inputs ZIP,
#     restricted project enforcement, readonly unlock block, bash cwd, run_r, bounded caches
# ---------------------------------------------------------------------------


def test_p2_14_p2_15_p2_17_p3_1_files_exports_restricted_readonly_bash_cwd_and_caches(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws_misc"
    dd = tmp_path / "dd_misc"
    ws.mkdir()
    (ws / "subdir").mkdir()
    (ws / "subdir" / "marker.txt").write_text("in_subdir", encoding="utf-8")
    (ws / "结果报告_α.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (ws / "input_cohort.csv").write_text("id,val\n1,0.72\n", encoding="utf-8")
    (ws / ".env").write_text("SECRET=abc", encoding="utf-8")

    sec = _sec()
    cfg = RuntimeConfig(
        workspace=ws,
        data_dir=dd,
        probe_isolation=False,
        providers={
            "cloud_oai": ProviderConfig(
                name="cloud_oai",
                kind="openai_chat",
                base_url="https://api.openai.com",
                api_key="test-" + "key-cloud",
                models=("gpt-cloud",),
            ),
            "local_llm": ProviderConfig(
                name="local_llm",
                kind="openai_chat",
                base_url="http://127.0.0.1:11434/v1",
                api_key="",
                models=("llama-local",),
            ),
        },
        default_provider="cloud_oai",
    )
    app = v1_app.build_v1_app(data_dir=dd, workspace=ws, runtime_config=cfg, security=sec)
    with TestClient(app, base_url=BASE_URL) as client:
        hdr_r, hdr_w = _hdr(sec), _hdr(sec, mutate=True)
        pid = client.post("/v2/projects", headers=hdr_w, json={"name": "NormalP", "root_path": str(ws)}).json()["id"]
        sid = client.post(f"/v2/projects/{pid}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]

        # P2-14: Non-Latin filename downloads with 200 and RFC 5987 filename*=UTF-8''
        r_dl = client.get(f"/v2/projects/{pid}/file", params={"path": "结果报告_α.csv"}, headers=hdr_r)
        assert r_dl.status_code == 200
        cd = r_dl.headers["content-disposition"]
        assert "filename*=UTF-8''" in cd
        assert "a,b\n1,2\n" == r_dl.text

        # P2-15: include_inputs=True packages workspace inputs under work/ (and matches preflight!)
        r_run = client.post(
            f"/v2/sessions/{sid}/runs",
            headers=hdr_w,
            json={
                "lang": "python",
                "code": "p = osd.input('input_cohort.csv')\nprint(p)\nosd.report('hr', 0.72)\n",
            },
        )
        assert r_run.status_code == 201 and r_run.json()["status"] == "ok"
        r_pf = client.post(
            "/v2/exports/preflight",
            headers=hdr_w,
            json={"formats": ["zip"], "session_id": sid, "include_inputs": True},
        )
        assert r_pf.status_code == 200
        pf_sha = r_pf.json()["preflight_sha256"]
        r_zip = client.post(
            f"/v2/sessions/{sid}/export/bundle",
            headers=hdr_w,
            json={"include_inputs": True, "preflight_sha256": pf_sha},
        )
        assert r_zip.status_code == 200, r_zip.text
        with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
            names = zf.namelist()
            assert any(n.endswith("/work/input_cohort.csv") for n in names), names

        # P2-17: restricted project blocks outbound cloud LLM with 403 restricted_project
        ws_rest = tmp_path / "ws_rest"
        ws_rest.mkdir()
        p_rest = client.post(
            "/v2/projects",
            headers=hdr_w,
            json={"name": "PHI", "root_path": str(ws_rest), "data_class": "restricted"},
        ).json()["id"]
        s_rest = client.post(f"/v2/projects/{p_rest}/sessions", headers=hdr_w, json={"title": "S"}).json()["id"]

        r_blk_turn = client.post(
            f"/v2/sessions/{s_rest}/turns",
            headers=hdr_w,
            json={"text": "Analyze PHI", "model": "cloud_oai/gpt-cloud"},
        )
        assert r_blk_turn.status_code == 403
        assert r_blk_turn.json()["error"]["code"] == "restricted_project"

        r_blk_auto = client.post(
            f"/v2/sessions/{s_rest}/auto",
            headers=hdr_w,
            json={"goal": "G", "done_when": "D", "accept_no_sandbox": True, "model": "cloud_oai/gpt-cloud"},
        )
        assert r_blk_auto.status_code == 403
        assert r_blk_auto.json()["error"]["code"] == "restricted_project"

        # Local model IS recognized as local by is_model_local!
        assert app.state.ctx.is_model_local("local_llm/llama-local") is True
        assert app.state.ctx.is_model_local("cloud_oai/gpt-cloud") is False

        # P3-1a: PATCH readonly=false rejected on read-only & migrated v063 sessions (409 read_only_chat)
        s_ro = client.post(
            f"/v2/projects/{pid}/sessions",
            headers=hdr_w,
            json={"title": "RO", "readonly": True},
        ).json()["id"]
        r_unlock = client.patch(f"/v2/sessions/{s_ro}", headers=hdr_w, json={"readonly": False})
        assert r_unlock.status_code == 409
        assert r_unlock.json()["error"]["code"] == "read_only_chat"

        # P3-1b: run_bash honors cwd inside project root & rejects escaping cwd
        res_bash = asyncio.run(
            execute_cell_run(
                app.state.ctx,
                session_id=sid,
                project_id=pid,
                project_root=str(ws),
                lang="bash",
                code="cat marker.txt",
                cwd="subdir",
            )
        )
        assert res_bash["status"] == "ok"
        assert "in_subdir" in res_bash["output"]

        res_esc = asyncio.run(
            execute_cell_run(
                app.state.ctx,
                session_id=sid,
                project_id=pid,
                project_root=str(ws),
                lang="bash",
                code="pwd",
                cwd="../outside",
            )
        )
        assert res_esc["status"] == "error"

        # P3-1c: run_r is NOT advertised without R driver / Rscript
        assert "run_r" not in app.state.ctx.turn_loop.tool_specs

        # P3-1d: file_locks & idempotency caches stay bounded
        for i in range(MAX_FILE_LOCKS + 50):
            app.state.ctx.file_lock(f"/tmp/f_{i}")
        assert len(app.state.ctx.file_locks) <= MAX_FILE_LOCKS
        for i in range(MAX_IDEMPOTENCY_ENTRIES + 50):
            app.state.ctx.set_idempotency_hash("s", f"k_{i}", "fp")
        assert len(app.state.ctx.idempotency_hashes) <= MAX_IDEMPOTENCY_ENTRIES
