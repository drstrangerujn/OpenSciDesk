"""openscidesk/api/context.py - shared WsHub, WebSocket transport adapter, and ApiContext."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from starlette.websockets import WebSocket

from openscidesk.api.security import SecurityConfig
from openscidesk.api.ws import State
from openscidesk.api.ws_pump import WsPump, u16_len
from openscidesk.control.approvals import ApprovalGate
from openscidesk.control.auto_mode import AutoMode
from openscidesk.control.subagents import SubagentRunner
from openscidesk.control.turns import TurnLoop
from openscidesk.runtime.ports import (
    ComputePort,
    CredentialPort,
    HostPort,
    IsolationPort,
    KernelPort,
    LlmPort,
    McpPort,
)
from openscidesk.store import StoreDB

MAX_FILE_LOCKS = 1024
MAX_IDEMPOTENCY_ENTRIES = 2048
MAX_KERNEL_EPOCHS = 1024
MAX_LIVE_OFFSETS = 2048

Stage1ReviewerFn = Callable[[dict[str, Any]], dict[str, Any]]
Stage2ReviewerFn = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
HostFactoryFn = Callable[[str], HostPort]
ApprovalDecision = tuple[str, str | None]


class WsHub:
    """Tracks live /v2/ws WsPump instances for commit-triggered & live notifications."""

    def __init__(self) -> None:
        self._pumps: set[WsPump] = set()
        self._live_offsets: OrderedDict[tuple[str, str], int] = OrderedDict()

    def register(self, pump: WsPump) -> None:
        self._pumps.add(pump)

    def unregister(self, pump: WsPump) -> None:
        self._pumps.discard(pump)

    def notify(self, session_id: str) -> None:
        for pump in list(self._pumps):
            pump.notify(session_id)

    def push_live(self, session_id: str, stream: str, text: str) -> None:
        if not text:
            return
        key = (session_id, stream)
        start_off = self._live_offsets.get(key, 0)
        self._live_offsets[key] = start_off + u16_len(text)
        self._live_offsets.move_to_end(key)
        while len(self._live_offsets) > MAX_LIVE_OFFSETS:
            self._live_offsets.popitem(last=False)
        for pump in list(self._pumps):
            pump.push_live(session_id, stream, text, off=start_off)

    def push_state(self, state: State) -> None:
        for pump in list(self._pumps):
            pump.push_state(state)

    def finish_live(self, session_id: str, stream: str | None) -> None:
        if not stream:
            return
        self._live_offsets.pop((session_id, stream), None)
        for pump in list(self._pumps):
            pump.finish_live(session_id, stream)


class _StarletteWsTransport:
    """Minimal WsTransport adapter around Starlette's WebSocket."""

    def __init__(self, websocket: WebSocket) -> None:
        self._ws = websocket

    async def send_text(self, data: str) -> None:
        await self._ws.send_text(data)

    async def receive_text(self) -> str:
        return await self._ws.receive_text()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        try:
            await self._ws.close(code=code, reason=reason)
        except Exception:
            pass


@dataclass
class ApiContext:
    """Shared dependency container mounted on Starlette ``app.state.ctx``."""

    store: StoreDB
    security: SecurityConfig
    turn_loop: TurnLoop
    auto_mode: AutoMode
    approvals: ApprovalGate
    ws_hub: WsHub
    boot_id: str
    app_version: str = "1.0.0"
    llm: LlmPort | None = None
    kernel: KernelPort | None = None
    host: HostPort | None = None
    host_for_root: HostFactoryFn | None = None
    isolation: IsolationPort | None = None
    credentials: CredentialPort | None = None
    compute: ComputePort | None = None
    mcp: McpPort | None = None
    subagent_runner: SubagentRunner | None = None
    stage1_reviewer: Stage1ReviewerFn | None = None
    stage2_reviewer: Stage2ReviewerFn | None = None
    default_model: str | None = None
    reviewer_model: str | None = None
    reload_providers: Callable[[], dict[str, Any]] | None = None
    is_model_configured: Callable[[str | None], bool] | None = None
    is_model_local: Callable[[str | None], bool] | None = None
    auto_drive: bool = False
    ws_hello_timeout_s: float = 5.0
    ws_hb_interval_s: float = 15.0
    ws_hb_timeout_s: float = 10.0
    ready: bool = False
    recovery: dict[str, int] = field(default_factory=dict)
    tasks: dict[str, asyncio.Task[Any]] = field(default_factory=dict)
    approval_waiters: dict[str, asyncio.Future[ApprovalDecision]] = field(default_factory=dict)
    file_locks: OrderedDict[str, asyncio.Lock] = field(default_factory=OrderedDict)
    idempotency_locks: OrderedDict[tuple[str, str], asyncio.Lock] = field(default_factory=OrderedDict)
    idempotency_hashes: OrderedDict[tuple[str, str], str] = field(default_factory=OrderedDict)
    kernel_epochs: OrderedDict[str, int] = field(default_factory=OrderedDict)
    active_kernels: set[str] = field(default_factory=set)
    active_cell_sessions: set[str] = field(default_factory=set)
    active_cell_tasks: dict[str, set[asyncio.Task[Any]]] = field(default_factory=dict)

    def isolation_level(self) -> str:
        """Fail closed when no isolation port is configured."""
        if self.isolation is None:
            return "none"
        return str(self.isolation.level())

    def get_host_for_root(self, root_path: str) -> HostPort | None:
        if self.host_for_root is not None:
            return self.host_for_root(root_path)
        return self.host

    def file_lock(self, abs_path: str) -> asyncio.Lock:
        lock = self.file_locks.get(abs_path)
        if lock is not None:
            self.file_locks.move_to_end(abs_path)
            return lock
        while len(self.file_locks) >= MAX_FILE_LOCKS:
            evicted = False
            for k, lk in list(self.file_locks.items()):
                if not lk.locked():
                    self.file_locks.pop(k, None)
                    evicted = True
                    break
            if not evicted:
                break
        lock = asyncio.Lock()
        self.file_locks[abs_path] = lock
        return lock

    def idempotency_lock(self, session_id: str, client_key: str) -> asyncio.Lock:
        key = (session_id, client_key)
        lock = self.idempotency_locks.get(key)
        if lock is not None:
            self.idempotency_locks.move_to_end(key)
            return lock
        while len(self.idempotency_locks) >= MAX_IDEMPOTENCY_ENTRIES:
            evicted = False
            for k, lk in list(self.idempotency_locks.items()):
                if not lk.locked():
                    self.idempotency_locks.pop(k, None)
                    evicted = True
                    break
            if not evicted:
                break
        lock = asyncio.Lock()
        self.idempotency_locks[key] = lock
        return lock

    def set_idempotency_hash(self, session_id: str, client_key: str, fp: str) -> None:
        key = (session_id, client_key)
        self.idempotency_hashes[key] = fp
        self.idempotency_hashes.move_to_end(key)
        while len(self.idempotency_hashes) > MAX_IDEMPOTENCY_ENTRIES:
            self.idempotency_hashes.popitem(last=False)

    def bump_kernel_epoch(self, kernel_id: str) -> int:
        epoch = self.kernel_epochs.get(kernel_id, 0) + 1
        self.kernel_epochs[kernel_id] = epoch
        self.kernel_epochs.move_to_end(kernel_id)
        while len(self.kernel_epochs) > MAX_KERNEL_EPOCHS:
            self.kernel_epochs.popitem(last=False)
        return epoch

    def kernel_epoch(self, kernel_id: str) -> int:
        epoch_fn = getattr(self.kernel, "epoch_of", None)
        if callable(epoch_fn):
            return int(epoch_fn(kernel_id))
        return self.kernel_epochs.get(kernel_id, 0)

    def resolve_approval_waiter(
        self,
        approval_id: str,
        decision: str | ApprovalDecision,
        answer: str | None = None,
    ) -> None:
        if isinstance(decision, tuple):
            result: ApprovalDecision = (str(decision[0]), decision[1])
        else:
            result = (str(decision), answer)
        fut = self.approval_waiters.pop(approval_id, None)
        if fut is not None and not fut.done():
            fut.set_result(result)

    async def wait_for_approval(self, approval_id: str) -> ApprovalDecision:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[ApprovalDecision] = loop.create_future()
        self.approval_waiters[approval_id] = fut
        try:
            return await fut
        finally:
            self.approval_waiters.pop(approval_id, None)
