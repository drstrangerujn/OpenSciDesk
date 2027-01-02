"""openscidesk/api/app.py - Starlette ASGI factory, boot recovery lifespan & uvicorn runner."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import ipaddress
import json
import os
import shutil
import socket
import sys
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, TextIO

from starlette.applications import Starlette
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import Response

from openscidesk.api.context import (
    ApiContext,
    HostFactoryFn,
    Stage1ReviewerFn,
    Stage2ReviewerFn,
    WsHub,
)
from openscidesk.api.http_util import map_credential_store_error
from openscidesk.api.routes import build_v2_routes
from openscidesk.api.security import (
    ApiHttpError,
    SecurityConfig,
    SecurityMiddleware,
    StaticGzipMiddleware,
    error_response,
)
from openscidesk.api.tools import ContextTurnLoop, ToolRegistry
from openscidesk.control.approvals import ApprovalGate
from openscidesk.control.auto_mode import AutoMode, recover_on_boot
from openscidesk.control.events import Item, TurnEnd
from openscidesk.control.ledger import register_item_hook, unregister_item_hook
from openscidesk.control.subagents import SubagentRunner
from openscidesk.control.turns import SessionControlPort
from openscidesk.runtime.ports import (
    CellEvent,
    CellHost,
    ComputePort,
    CredentialPort,
    CredentialStoreError,
    HostPort,
    IsolationPort,
    KernelPort,
    LlmEvent,
    LlmPort,
    LlmRequest,
    McpPort,
    Price,
    SandboxSpec,
    VarInfo,
)
from openscidesk.store import StoreDB

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


# ---------------------------------------------------------------------------
# Minimal deterministic stub ports (fail-closed when real runtime ports are omitted)
# ---------------------------------------------------------------------------


class StubIsolationPort:
    """Fail-closed local isolation reporter when no OS sandbox port is injected."""

    def __init__(self, level: Literal["enforced", "partial", "none"] = "none") -> None:
        self._level = level

    def level(self) -> Literal["enforced", "partial", "none"]:
        return self._level

    def wrap(self, argv: Sequence[str], spec: SandboxSpec) -> list[str]:
        return list(argv)

    def kill_tree(self, pid: int, grace_s: float = 2.0) -> None:
        return None


class StubLlmPort:
    """Deterministic zero-network LlmPort for local dev and testing."""

    def __init__(self, reply_text: str = "Acknowledged.") -> None:
        self.reply_text = reply_text

    async def stream(self, req: LlmRequest) -> AsyncIterator[LlmEvent]:
        yield LlmEvent(kind="text", text=self.reply_text)
        yield LlmEvent(kind="end", usage=(16, 8, 0), stop="end")

    async def json(
        self, req: LlmRequest, schema: Mapping[str, Any]
    ) -> tuple[bytes, LlmEvent]:
        return b"{}", LlmEvent(kind="end", usage=(16, 4, 0), stop="end")

    def count(self, req: LlmRequest) -> int:
        return max(1, sum(len(str(m.get("content", ""))) for m in req.messages) // 4)

    def price(self, model: str) -> Price | None:
        return Price(
            in_uusd_per_mtok=1_000_000,
            out_uusd_per_mtok=3_000_000,
            cache_uusd_per_mtok=100_000,
        )

    async def models(self, provider: str) -> list[str]:
        return ["stub-model"]


def _extract_literal_reports(code: str) -> list[dict[str, Any]]:
    """Safely parse literal `osd.report(...)` calls via AST (never executes user code)."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    reports: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and func.attr == "report"
            and isinstance(func.value, ast.Name)
            and func.value.id == "osd"
        ):
            continue
        try:
            pos_args = [ast.literal_eval(arg) for arg in node.args]
            kw_args = {
                kw.arg: ast.literal_eval(kw.value) for kw in node.keywords if kw.arg
            }
        except Exception:
            continue
        if len(pos_args) >= 2:
            kw_args.setdefault("name", pos_args[0])
            kw_args.setdefault("value", pos_args[1])
        if "name" in kw_args and "value" in kw_args:
            reports.append(kw_args)
    return reports


class StubKernelPort:
    """Safe zero-exec KernelPort bridging literal `osd.report(...)` calls."""

    async def start(
        self,
        kernel_id: str,
        lang: Literal["python", "r"],
        env: str,
        sandbox: SandboxSpec,
    ) -> None:
        return None

    async def execute(
        self,
        kernel_id: str,
        run_id: str,
        code: str,
        timeout_s: float,
        host: CellHost,
    ) -> AsyncIterator[CellEvent]:
        reports = _extract_literal_reports(code)
        lines: list[str] = []
        for rep in reports:
            await host.call(run_id, "report", rep)
            lines.append(f"{rep['name']}={rep['value']}")
        if lines:
            yield CellEvent(kind="stdout", text="\n".join(lines) + "\n")
        yield CellEvent(kind="done", status="ok", ms=1)

    async def interrupt(self, kernel_id: str) -> None:
        return None

    async def variables(self, kernel_id: str, limit: int = 200) -> list[VarInfo]:
        return []

    async def env_lock(self, kernel_id: str) -> bytes:
        return json.dumps(
            {"v": 1, "lang": "python", "packages": []},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    async def stop(self, kernel_id: str) -> None:
        return None


# ---------------------------------------------------------------------------
# Exception handlers
# ---------------------------------------------------------------------------


async def _handle_api_error(request: Request, exc: ApiHttpError) -> Response:
    return error_response(
        exc.status_code,
        exc.code,
        exc.message,
        detail=exc.detail,
        headers=exc.headers,
    )


async def _handle_http_error(request: Request, exc: StarletteHTTPException) -> Response:
    code = {
        400: "bad_request",
        401: "unauthorized",
        403: "forbidden",
        404: "not_found",
        405: "method_not_allowed",
        409: "conflict",
        412: "precondition_failed",
        422: "validation_error",
        428: "precondition_required",
    }.get(exc.status_code, "http_error")
    return error_response(exc.status_code, code, str(exc.detail))


async def _handle_credential_store_error(
    request: Request, exc: CredentialStoreError
) -> Response:
    mapped = map_credential_store_error(exc)
    return error_response(
        mapped.status_code,
        mapped.code,
        mapped.message,
        detail=mapped.detail,
        headers=mapped.headers,
    )


async def _handle_unexpected_error(request: Request, exc: Exception) -> Response:
    return error_response(
        500,
        "internal_error",
        "An unexpected internal error occurred.",
        detail={"type": type(exc).__name__},
    )


# ---------------------------------------------------------------------------
# Launch URL / token file emitter (P0 #5)
# ---------------------------------------------------------------------------


def emit_launch_credentials(
    security: SecurityConfig,
    *,
    host: str,
    port: int,
    token_file: str | Path | None = None,
    stream: TextIO | None = None,
) -> str | None:
    """Emit the one-time launch URL to stdout and optionally a 0600 ``token_file``."""
    if not security.launch_token:
        return None
    clean_host = host.strip().strip("[]")
    display_host = f"[{clean_host}]" if ":" in clean_host else clean_host
    url = f"http://{display_host}:{port}/#token={security.launch_token}"
    if token_file is not None:
        tf_path = Path(token_file).expanduser().resolve()
        tf_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = tf_path.parent / f".{tf_path.name}.{uuid.uuid4().hex[:8]}.tmp"
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            if os.name == "posix":
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(url + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, tf_path)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise
    out = stream if stream is not None else sys.stdout
    out.write(f"OpenSciDesk v1.0 launch URL: {url}\n")
    out.flush()
    return url


def write_server_json(
    data_dir: str | Path,
    *,
    pid: int,
    port: int,
    boot_id: str,
    version: str,
    bearer: str,
) -> Path:
    """Atomically write ``<data_dir>/run/server.json`` with 0600 permissions."""
    run_dir = Path(data_dir).expanduser().resolve() / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.chmod(run_dir, 0o700)
    target = run_dir / "server.json"
    tmp_path = run_dir / f".server.json.{uuid.uuid4().hex[:8]}.tmp"
    payload = (
        json.dumps(
            {
                "pid": int(pid),
                "port": int(port),
                "boot_id": str(boot_id),
                "version": str(version),
                "bearer": str(bearer),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        + "\n"
    )
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return target


def remove_server_json(data_dir: str | Path) -> None:
    """Remove ``<data_dir>/run/server.json`` if present."""
    target = Path(data_dir).expanduser().resolve() / "run" / "server.json"
    with contextlib.suppress(FileNotFoundError, OSError):
        target.unlink()


# ---------------------------------------------------------------------------
# ASGI factory & runner
# ---------------------------------------------------------------------------


def create_app(
    store: StoreDB | str | os.PathLike[str],
    *,
    security: SecurityConfig | None = None,
    llm: LlmPort | None = None,
    kernel: KernelPort | None = None,
    isolation: IsolationPort | None = None,
    host: HostPort | None = None,
    host_for_root: HostFactoryFn | None = None,
    credentials: CredentialPort | None = None,
    compute: ComputePort | None = None,
    mcp: McpPort | None = None,
    enable_subagents: bool = True,
    stage1_reviewer: Stage1ReviewerFn | None = None,
    stage2_reviewer: Stage2ReviewerFn | None = None,
    default_model: str | None = None,
    provider: str = "default",
    reviewer_model: str | None = None,
    reload_providers: Callable[[], dict[str, Any]] | None = None,
    is_model_configured: Callable[[str | None], bool] | None = None,
    is_model_local: Callable[[str | None], bool] | None = None,
    chatgpt_plan_ops: Any = None,
    list_providers: Callable[[], dict[str, Any]] | None = None,
    probe_provider: Callable[..., Awaitable[list[dict[str, Any]]]] | None = None,
    boot_id: str | None = None,
    app_version: str = "1.0.0",
    auto_drive: bool = False,
    ws_hello_timeout_s: float = 5.0,
    ws_hb_interval_s: float = 15.0,
    ws_hb_timeout_s: float = 10.0,
    on_shutdown: Callable[[], Awaitable[None]] | None = None,
) -> Starlette:
    """Create the Starlette ASGI application for OpenSciDesk v1.0 `/v2/*` & `/v2/ws`."""
    owns_store = not isinstance(store, StoreDB)
    store_obj = store if isinstance(store, StoreDB) else StoreDB(store)
    sec = security if security is not None else SecurityConfig()
    iso_port: IsolationPort = (
        isolation if isolation is not None else StubIsolationPort("none")
    )
    llm_port: LlmPort = llm if llm is not None else StubLlmPort()
    kernel_port: KernelPort = kernel if kernel is not None else StubKernelPort()

    ws_hub = WsHub()
    approvals = ApprovalGate(store_obj.conn)

    ctx_holder: list[ApiContext] = []

    def _get_ctx() -> ApiContext:
        return ctx_holder[0]

    async def _approval_waiter(approval_id: str) -> tuple[str, str | None]:
        return await ctx_holder[0].wait_for_approval(approval_id)

    def _on_approval_expired(approval_id: str) -> None:
        if ctx_holder:
            ctx_holder[0].resolve_approval_waiter(approval_id, ("expired", None))

    def _on_item_appended(item: Item) -> None:
        ws_hub.notify(item.session_id)
        # P2-4: only finish live WS buffer on TurnEnd (never on pre-tool AssistantMsg).
        if item.turn_id and isinstance(item.data, TurnEnd):
            ws_hub.finish_live(item.session_id, item.turn_id)

    # P3-1: only advertise run_r if Rscript is available and kernel supports R.
    supports_lang_fn = getattr(kernel_port, "supports_lang", None)
    has_r_driver = bool(supports_lang_fn("r")) if callable(supports_lang_fn) else True
    include_r = bool(shutil.which("Rscript") is not None and has_r_driver)

    registry = ToolRegistry(_get_ctx)
    tool_specs = registry.specs(
        include_subagent=enable_subagents,
        include_mcp=mcp is not None,
        include_compute=compute is not None,
        include_r=include_r,
    )

    turn_loop_holder: list[ContextTurnLoop] = []
    subagent_holder: list[SubagentRunner | None] = []
    control_port = SessionControlPort(
        store_obj.conn,
        approvals=approvals,
        approval_waiter=_approval_waiter,
        blob_dir=store_obj.blobs_dir,
        on_live=ws_hub.push_live,
        turn_id_lookup=lambda sid: (
            turn_loop_holder[0].active_turn_for_session(sid)
            if turn_loop_holder
            else None
        ),
    )

    review_fn = registry.make_review_fn()
    turn_loop = ContextTurnLoop(
        store_obj.conn,
        llm_port,
        default_model=default_model or "default",
        provider=provider,
        tools=tool_specs,
        execute_tool=registry.execute,
        approvals=approvals,
        classify_approval=registry.classify_approval,
        approval_waiter=_approval_waiter,
        control=control_port,
        review_fn=review_fn,
        unverified_fn=registry.make_unverified_fn(),
        blob_dir=store_obj.blobs_dir,
        on_cancel_subagents=lambda sid: (
            subagent_holder[0].cancel_children(sid)
            if subagent_holder and subagent_holder[0] is not None
            else 0
        ),
        is_model_local=is_model_local,
    )
    turn_loop_holder.append(turn_loop)

    subagent_runner = (
        SubagentRunner(store_obj.conn, turn_loop) if enable_subagents else None
    )
    subagent_holder.append(subagent_runner)

    def _interrupt_cell(auto_id: str) -> None:
        """P2-6: interrupt any active kernel or bash cell running for ``auto_id``."""
        if not ctx_holder:
            return
        cur_ctx = ctx_holder[0]
        try:
            arow = store_obj.fetchone(
                "SELECT session_id FROM auto_run WHERE id = ?", (auto_id,)
            )
            if arow is None:
                return
            sid = str(arow["session_id"])
        except Exception:
            return
        # Cancel any tracked active cell tasks (covers python, r, and bash).
        for task in list(cur_ctx.active_cell_tasks.get(sid, ())):
            if not task.done():
                task.cancel()
        # Also send SIGINT to any active session kernels on the running event loop.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for lang in ("python", "r"):
            kid = f"k_{sid}_{lang}"
            if kid in cur_ctx.active_kernels:
                t = loop.create_task(kernel_port.interrupt(kid))
                t.add_done_callback(lambda fut: fut.exception() if not fut.cancelled() else None)

    auto_mode = AutoMode(
        store_obj.conn,
        turn_loop,
        approvals=approvals,
        isolation_level=iso_port.level,
        interrupt_cell=_interrupt_cell,
        on_approval_expired=_on_approval_expired,
        review_fn=review_fn,
    )

    ctx = ApiContext(
        store=store_obj,
        security=sec,
        turn_loop=turn_loop,
        auto_mode=auto_mode,
        approvals=approvals,
        ws_hub=ws_hub,
        boot_id=boot_id or f"boot_{uuid.uuid4().hex[:12]}",
        app_version=app_version,
        llm=llm_port,
        kernel=kernel_port,
        host=host,
        host_for_root=host_for_root,
        isolation=iso_port,
        credentials=credentials,
        compute=compute,
        mcp=mcp,
        subagent_runner=subagent_runner,
        stage1_reviewer=stage1_reviewer,
        stage2_reviewer=stage2_reviewer,
        default_model=default_model,
        reviewer_model=reviewer_model,
        reload_providers=reload_providers,
        is_model_configured=is_model_configured,
        is_model_local=is_model_local,
        auto_drive=auto_drive,
        ws_hello_timeout_s=ws_hello_timeout_s,
        ws_hb_interval_s=ws_hb_interval_s,
        ws_hb_timeout_s=ws_hb_timeout_s,
    )
    ctx_holder.append(ctx)

    @contextlib.asynccontextmanager
    async def lifespan(asgi_app: Starlette) -> AsyncIterator[None]:
        register_item_hook(store_obj.conn, _on_item_appended)
        approvals.register_on_expired(_on_approval_expired)
        with store_obj._lock:
            ctx.recovery = recover_on_boot(store_obj.conn)
        ctx.ready = True
        try:
            yield
        finally:
            ctx.ready = False
            # 1. Cancel and await all background tasks FIRST (while runtime & store are open).
            for task in list(ctx.tasks.values()):
                if not task.done():
                    task.cancel()
            if ctx.tasks:
                await asyncio.gather(*ctx.tasks.values(), return_exceptions=True)
            ctx.tasks.clear()
            # 2. Expire any remaining in-memory approval waiters.
            for aid in list(ctx.approval_waiters):
                ctx.resolve_approval_waiter(aid, ("expired", None))
            ctx.approval_waiters.clear()
            # 3. Unregister hooks.
            approvals.unregister_on_expired(_on_approval_expired)
            unregister_item_hook(store_obj.conn, _on_item_appended)
            # 4. Run caller shutdown hook (runtime -> store -> DataDirLock).
            try:
                if on_shutdown is not None:
                    await on_shutdown()
            finally:
                if owns_store:
                    store_obj.close()

    app = Starlette(
        routes=build_v2_routes(),
        middleware=[
            Middleware(StaticGzipMiddleware),
            Middleware(SecurityMiddleware, config=sec),
        ],
        exception_handlers={
            ApiHttpError: _handle_api_error,
            CredentialStoreError: _handle_credential_store_error,
            StarletteHTTPException: _handle_http_error,
            Exception: _handle_unexpected_error,
        },
        lifespan=lifespan,
    )
    app.state.ctx = ctx
    app.state.store = store_obj
    app.state.security = sec
    app.state.tool_registry = registry
    app.state.chatgpt_plan_ops = chatgpt_plan_ops
    app.state.list_providers_fn = list_providers
    app.state.probe_provider_fn = probe_provider
    return app


def _bind_ephemeral_socket(host: str) -> socket.socket:
    """Bind a listening TCP socket on ``(host, 0)`` without DNS lookup so callers learn the assigned port."""
    bare = host.strip().strip("[]")
    if bare.lower() == "localhost":
        family, sockaddr = socket.AF_INET, ("127.0.0.1", 0)
    else:
        addr = ipaddress.ip_address(bare)
        if addr.version == 6:
            family, sockaddr = socket.AF_INET6, (str(addr), 0, 0, 0)
        else:
            family, sockaddr = socket.AF_INET, (str(addr), 0)
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(sockaddr)
        sock.listen(2048)
        return sock
    except BaseException:
        sock.close()
        raise


def run_server(
    app: Starlette,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    log_level: str = "info",
    allow_non_loopback: bool = False,
    token_file: str | Path | None = None,
    emit_token: bool = True,
) -> None:
    """Run the OpenSciDesk v1.0 ASGI server via uvicorn (loopback-only by default)."""
    if (
        not allow_non_loopback
        and host.strip().lower().strip("[]") not in _LOOPBACK_HOSTS
    ):
        raise ValueError(
            f"Refusing to bind to non-loopback host {host!r}; pass allow_non_loopback=True explicitly."
        )
    bound_sock: socket.socket | None = None
    if port == 0:
        bound_sock = _bind_ephemeral_socket(host)
        port = int(bound_sock.getsockname()[1])
    sec: SecurityConfig | None = getattr(app.state, "security", None)
    if sec is not None:
        sec.bind_server(host=host, port=port, allow_non_loopback=allow_non_loopback)
        if emit_token:
            emit_launch_credentials(sec, host=host, port=port, token_file=token_file)
    data_dir = getattr(app.state, "data_dir", None)
    ctx = getattr(app.state, "ctx", None)
    wrote_server_json = False
    if data_dir is not None and ctx is not None and sec is not None:
        write_server_json(
            data_dir,
            pid=os.getpid(),
            port=port,
            boot_id=ctx.boot_id,
            version=ctx.app_version,
            bearer=sec.auth_token,
        )
        wrote_server_json = True
    try:
        import uvicorn

        if bound_sock is not None:
            config = uvicorn.Config(
                app,
                host=host,
                port=port,
                log_level=log_level,
                timeout_graceful_shutdown=5,
            )
            uvicorn.Server(config).run(sockets=[bound_sock])
        else:
            uvicorn.run(
                app,
                host=host,
                port=port,
                log_level=log_level,
                timeout_graceful_shutdown=5,
            )
    finally:
        if bound_sock is not None:
            with contextlib.suppress(OSError):
                bound_sock.close()
        if wrote_server_json and data_dir is not None:
            remove_server_json(data_dir)
        lock = getattr(app.state, "data_dir_lock", None)
        if lock is not None and getattr(lock, "locked", False):
            lock.release()
