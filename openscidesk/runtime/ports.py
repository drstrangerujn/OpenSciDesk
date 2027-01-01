"""openscidesk/runtime/ports.py - the nine seams.

The workbench imports this module and runtime.build, nothing else.
Eight ports point down into the runtime; ControlPort is the only upward seam.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from typing import Any, Literal, Protocol

from msgspec import Struct


class SandboxSpec(Struct, frozen=True):
    rw: tuple[str, ...]
    ro: tuple[str, ...] = ()
    network: Literal["none", "proxy"] = "proxy"
    env: dict[str, str] = {}
    mem_mb: int | None = None
    cpus: int | None = None


class FileStat(Struct, frozen=True):
    path: str
    size: int
    mtime_ns: int
    is_dir: bool = False
    sha256: str | None = None


class CellEvent(Struct, frozen=True):
    kind: Literal["stdout", "stderr", "display", "done"]
    text: str = ""
    mime: str = ""
    blob_sha256: str | None = None
    status: Literal["ok", "error", "interrupted"] | None = None
    error: str | None = None
    ms: int = 0


class VarInfo(Struct, frozen=True):
    name: str
    type: str
    summary: str
    bytes: int


class CellHost(Protocol):
    """Host side of CellHostBridge."""

    async def call(self, run_id: str, method: str, args: dict[str, Any]) -> Any: ...


class KernelPort(Protocol):  # 1
    async def start(
        self,
        kernel_id: str,
        lang: Literal["python", "r"],
        env: str,
        sandbox: SandboxSpec,
    ) -> None: ...

    def execute(
        self,
        kernel_id: str,
        run_id: str,
        code: str,
        timeout_s: float,
        host: CellHost,
    ) -> AsyncIterator[CellEvent]: ...

    async def interrupt(self, kernel_id: str) -> None: ...

    async def variables(self, kernel_id: str, limit: int = 200) -> list[VarInfo]: ...

    async def env_lock(self, kernel_id: str) -> bytes: ...

    async def stop(self, kernel_id: str) -> None: ...


class ProcEvent(Struct, frozen=True):
    kind: Literal["stdout", "stderr", "exit"]
    text: str = ""
    code: int | None = None


class HostPort(Protocol):  # 2
    async def ls(
        self, path: str, glob: str = "*", limit: int = 1000
    ) -> list[FileStat]: ...

    async def read(
        self, path: str, offset: int = 0, limit: int = 1_000_000
    ) -> bytes: ...

    async def write(
        self, path: str, data: bytes, expect_sha256: str | None
    ) -> FileStat: ...

    async def delete(self, path: str, expect_sha256: str) -> None: ...

    async def grep(
        self, pattern: str, path: str, glob: str = "*", limit: int = 200
    ) -> list[tuple[str, int, str]]: ...

    def bash(
        self, script: str, cwd: str, timeout_s: float, sandbox: SandboxSpec
    ) -> AsyncIterator[ProcEvent]: ...


EffortLevel = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
SpeedTier = Literal["standard", "fast", "priority", "flex"]

EFFORT_LEVELS: tuple[EffortLevel, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
SPEED_TIERS: tuple[SpeedTier, ...] = ("standard", "fast", "priority", "flex")


class LlmRequest(Struct, frozen=True):
    """No temperature field, on purpose (O16 §6.1)."""

    model: str
    system: str
    messages: list[dict[str, Any]]
    max_output_tokens: int
    tools: list[dict[str, Any]] = []
    effort: EffortLevel | None = None
    thinking: bool = True
    speed: SpeedTier | None = None
    timeout_s: float = 600
    before_attempt: Callable[[], None] | None = None


class Price(Struct, frozen=True):
    in_uusd_per_mtok: int
    out_uusd_per_mtok: int
    cache_uusd_per_mtok: int
    cache_write_uusd_per_mtok: int | None = None


class LlmEvent(Struct, frozen=True):
    kind: Literal["text", "thinking", "tool_call", "end"]
    text: str = ""
    tool: dict[str, Any] | None = None
    raw: bytes | None = None
    usage: tuple[int, ...] = (0, 0, 0)
    stop: Literal[
        "end", "tool_use", "length", "refusal", "schema_failed", "pause_turn", "truncated"
    ] | None = None


class LlmPort(Protocol):  # 3
    def stream(self, req: LlmRequest) -> AsyncIterator[LlmEvent]: ...

    async def json(
        self, req: LlmRequest, schema: Mapping[str, Any]
    ) -> tuple[bytes, LlmEvent]: ...

    def count(self, req: LlmRequest) -> int: ...

    def price(self, model: str) -> Price | None: ...

    async def models(self, provider: str) -> list[str]: ...


class IsolationPort(Protocol):  # 4
    def level(self) -> Literal["enforced", "partial", "none"]: ...

    def wrap(self, argv: Sequence[str], spec: SandboxSpec) -> list[str]: ...

    def kill_tree(self, pid: int, grace_s: float = 2.0) -> None: ...


class CredentialStoreError(RuntimeError):
    """Raised on credential store corruption or unsafe storage state."""


class CredentialPort(Protocol):  # 5; values never reach HTTP, WS, logs or ledger
    def names(self) -> list[str]: ...

    def get(self, name: str) -> str | None: ...

    def put(self, name: str, secret: str) -> None: ...

    def delete(self, name: str) -> None: ...


class JobSpec(Struct, frozen=True):
    run_id: str
    host: str
    script: str
    workdir: str
    inputs: tuple[str, ...] = ()
    cpus: int = 1
    mem_mb: int = 4096
    gpus: int = 0
    wall_min: int = 60
    array: int = 1


class JobState(Struct, frozen=True):
    ref: str
    state: Literal["queued", "running", "ok", "error", "cancelled", "unknown"]
    exit_code: int | None = None
    core_hours: float = 0


class ComputePort(Protocol):  # 6
    async def probe(self, host: str) -> dict[str, Any]: ...

    async def submit(self, job: JobSpec) -> str: ...

    async def poll(self, host: str, refs: Sequence[str]) -> list[JobState]: ...

    async def tail(self, host: str, ref: str, max_bytes: int = 65_536) -> str: ...

    async def fetch(
        self, host: str, ref: str, paths: Sequence[str], dest: str
    ) -> list[FileStat]: ...

    async def cancel(self, host: str, ref: str) -> None: ...


class McpServer(Struct, frozen=True):
    name: str
    transport: Literal["stdio", "http"]
    target: str
    credential: str | None = None
    env: dict[str, str] = {}


class McpPort(Protocol):  # 7
    async def connect(self, server: McpServer) -> list[dict[str, Any]]: ...

    async def call(
        self, server: str, tool: str, args: dict[str, Any], timeout_s: float
    ) -> dict[str, Any]: ...

    def status(self) -> dict[str, str]: ...

    async def close(self, server: str) -> None: ...


class HttpReply(Struct, frozen=True):
    status: int
    headers: dict[str, str]
    body: bytes
    url: str


class EgressPort(Protocol):  # 8; its module is the only one that imports httpx
    async def fetch(
        self,
        method: str,
        url: str,
        *,
        purpose: str,
        headers: Mapping[str, str] = {},
        body: bytes = b"",
        max_bytes: int = 20_000_000,
        timeout_s: float = 30,
        project_id: str = "",
    ) -> HttpReply: ...

    def allowed(self, project_id: str, host: str, method: str) -> bool: ...

    def proxy_url(self, sandbox_id: str) -> str: ...


class Ask(Struct, frozen=True):
    session_id: str
    trigger: str
    rule: str
    summary: str
    action: dict[str, Any]


class ControlPort(Protocol):  # 9; the only upward call, implemented by openscidesk.control
    async def ask(self, ask: Ask) -> Literal["approved", "denied", "expired"]: ...

    async def put_blob(self, data: bytes) -> str: ...

    def live(self, session_id: str, stream: str, text: str) -> None: ...

    def note(self, session_id: str, code: str, args: dict[str, Any]) -> None: ...


class Runtime(Struct, frozen=True):
    kernels: KernelPort
    host: HostPort
    llm: LlmPort
    isolation: IsolationPort
    credentials: CredentialPort
    compute: ComputePort
    mcp: McpPort
    egress: EgressPort
