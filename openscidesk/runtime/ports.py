"""openscidesk/runtime/ports.py - the nine seams.

The workbench imports this module and runtime.build, nothing else.
Eight ports point down into the runtime; ControlPort is the only upward seam.
"""

from __future__ import annotations

import re

try:
    from re import _parser as _re_parser  # type: ignore[attr-defined]
except ImportError:  # pragma: no cover
    import sre_parse as _re_parser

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


# ---------------------------------------------------------------------------
# Shared pure-stdlib ReDoS-safe regex validator (used by runtime.host & api.tools)
# ---------------------------------------------------------------------------

MAX_REGEX_LENGTH = 512
_MAX_REGEX_DEPTH = 16
_MAX_FINITE_REPEAT = 100
_MAX_TOTAL_FINITE_REPEAT = 500
_MAX_VARIABLE_REPEATS = 4

def _re_ops(*names: str) -> frozenset[Any]:
    return frozenset(op for n in names if (op := getattr(_re_parser, n, None)) is not None)


_REPEAT_OPS = _re_ops("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT")
_ASSERT_OPS = _re_ops("ASSERT", "ASSERT_NOT")
_BACKREF_OPS = _re_ops("GROUPREF", "GROUPREF_EXISTS")
_ATOMIC_OPS = _re_ops("ATOMIC_GROUP")
_SIMPLE_SAFE_OPS = _re_ops("LITERAL", "NOT_LITERAL", "ANY", "AT", "IN", "CATEGORY")

# Negative sentinel ints for regex character categories (never collide with Unicode >= 0).
_CAT_NON_ASCII_SPACE = -1
_CAT_NON_ASCII_DIGIT = -2
_CAT_NON_ASCII_WORD = -3
_ASCII_SPACE = frozenset({9, 10, 11, 12, 13, 32})
_ASCII_DIGIT = frozenset(range(48, 58))
_ASCII_WORD = frozenset(
    list(range(48, 58)) + list(range(65, 91)) + list(range(97, 123)) + [95]
)
_CAT_SPACE_SET = _ASCII_SPACE | {_CAT_NON_ASCII_SPACE}
_CAT_DIGIT_SET = _ASCII_DIGIT | {_CAT_NON_ASCII_DIGIT}
_CAT_WORD_SET = _ASCII_WORD | {_CAT_NON_ASCII_WORD, _CAT_NON_ASCII_DIGIT}


class UnsafeRegexError(ValueError):
    """Raised when a ``grep`` regex is invalid, oversized, or ReDoS-unsafe."""


# ---------------------------------------------------------------------------
# AST-checked ReDoS-safe regex validation (pure stdlib ``re._parser``)
# ---------------------------------------------------------------------------


def _fold_char_set(code: int, ignorecase: bool) -> set[int] | None:
    if not ignorecase:
        return {code}
    if code <= 127:
        ch = chr(code)
        low = ch.lower()
        out = {ord(low), ord(ch.upper())}
        if low == "k":
            out.add(0x212A)
        elif low == "s":
            out.add(0x017F)
        return out
    return None


def _category_char_set(cat: Any) -> frozenset[int] | None:
    if cat == getattr(_re_parser, "CATEGORY_SPACE", None):
        return _CAT_SPACE_SET
    if cat == getattr(_re_parser, "CATEGORY_DIGIT", None):
        return _CAT_DIGIT_SET
    if cat == getattr(_re_parser, "CATEGORY_WORD", None):
        return _CAT_WORD_SET
    return None


def _branch_first_chars(
    subpattern: Any, flags: int = 0
) -> tuple[frozenset[int] | None, bool]:
    """Return ``(first_char_set_or_None_if_broad, can_match_empty)`` respecting flags."""
    ignorecase = bool(flags & re.IGNORECASE)
    chars: set[int] = set()
    for op, av in subpattern:
        if op == _re_parser.AT:
            continue
        if op == _re_parser.LITERAL:
            folded = _fold_char_set(int(av), ignorecase)
            if folded is None:
                return None, False
            chars.update(folded)
            return frozenset(chars), False
        if op == _re_parser.CATEGORY:
            cset = _category_char_set(av)
            if cset is None:
                return None, False
            chars.update(cset)
            return frozenset(chars), False
        if op == _re_parser.IN:
            if av and av[0][0] == _re_parser.NEGATE:
                return None, False
            for sop, sav in av:
                if sop == _re_parser.LITERAL:
                    folded = _fold_char_set(int(sav), ignorecase)
                    if folded is None:
                        return None, False
                    chars.update(folded)
                elif sop == _re_parser.RANGE and int(sav[1]) - int(sav[0]) <= 256:
                    for c in range(int(sav[0]), int(sav[1]) + 1):
                        folded = _fold_char_set(c, ignorecase)
                        if folded is None:
                            return None, False
                        chars.update(folded)
                elif sop == _re_parser.CATEGORY:
                    cset = _category_char_set(sav)
                    if cset is None:
                        return None, False
                    chars.update(cset)
                else:
                    return None, False
            return frozenset(chars), False
        if op == _re_parser.SUBPATTERN:
            sub_flags = (flags | av[1]) & ~av[2]
            sub_c, sub_n = _branch_first_chars(av[3], sub_flags)
            if sub_c is None:
                return None, sub_n
            chars.update(sub_c)
            if not sub_n:
                return frozenset(chars), False
        elif op == _re_parser.BRANCH:
            any_n = False
            for br in av[1]:
                bc, bn = _branch_first_chars(br, flags)
                if bc is None:
                    return None, bn or any_n
                chars.update(bc)
                any_n = any_n or bn
            if not any_n:
                return frozenset(chars), False
        elif op in _REPEAT_OPS:
            min_c, _max_c, inner = av
            sub_c, sub_n = _branch_first_chars(inner, flags)
            if sub_c is None:
                return None, min_c == 0 or sub_n
            chars.update(sub_c)
            if min_c > 0 and not sub_n:
                return frozenset(chars), False
        else:
            return None, False
    return frozenset(chars), True


def _chars_overlap(a: frozenset[int] | None, b: frozenset[int] | None) -> bool:
    if a is None or b is None:
        return True
    return bool(a & b)


def _merge_chars(
    a: frozenset[int] | None, b: frozenset[int] | None
) -> frozenset[int] | None:
    if a is None or b is None:
        return None
    return a | b


def _atom_char_set(op: Any, av: Any, flags: int) -> frozenset[int] | None:
    """Return exact char set for a simple consuming regex opcode, or None if broad."""
    ignorecase = bool(flags & re.IGNORECASE)
    if op == _re_parser.LITERAL:
        folded = _fold_char_set(int(av), ignorecase)
        return frozenset(folded) if folded is not None else None
    if op == _re_parser.CATEGORY:
        return _category_char_set(av)
    if op == _re_parser.IN:
        if av and av[0][0] == _re_parser.NEGATE:
            return None
        chars: set[int] = set()
        for sop, sav in av:
            if sop == _re_parser.LITERAL:
                folded = _fold_char_set(int(sav), ignorecase)
                if folded is None:
                    return None
                chars.update(folded)
            elif sop == _re_parser.RANGE and int(sav[1]) - int(sav[0]) <= 256:
                for c in range(int(sav[0]), int(sav[1]) + 1):
                    folded = _fold_char_set(c, ignorecase)
                    if folded is None:
                        return None
                    chars.update(folded)
            elif sop == _re_parser.CATEGORY:
                cset = _category_char_set(sav)
                if cset is None:
                    return None
                chars.update(cset)
            else:
                return None
        return frozenset(chars)
    # ANY (.) and NOT_LITERAL are broad
    return None


def validate_safe_regex(
    pattern: str,
    *,
    max_length: int = MAX_REGEX_LENGTH,
    error_cls: type[ValueError] = UnsafeRegexError,
) -> re.Pattern[str]:
    """Validate and compile a regex, rejecting ReDoS-prone AST shapes in < 0.1s."""
    if not isinstance(pattern, str) or not pattern:
        raise error_cls("regex pattern must be a non-empty string")
    if len(pattern) > max_length:
        raise error_cls(f"regex pattern length {len(pattern)} exceeds {max_length}")
    try:
        parsed = _re_parser.parse(pattern)
    except re.error as exc:
        raise error_cls(f"invalid regex syntax: {exc}") from exc

    base_flags = int(getattr(getattr(parsed, "state", None), "flags", 0))
    variable_repeat_count = 0
    broad_unbounded_count = 0
    total_finite_repeat = 0

    def walk(
        subpattern: Any,
        *,
        in_multi: bool,
        depth: int,
        flags: int,
        active_unbounded: list[frozenset[int] | None] | None = None,
    ) -> tuple[bool, frozenset[int] | None, bool, frozenset[int] | None, bool, list[frozenset[int] | None]]:
        """Return ``(starts_with_var, head_var_chars, ends_with_var, tail_var_chars, can_empty, active_unbounded)``."""
        nonlocal variable_repeat_count, broad_unbounded_count, total_finite_repeat
        if depth > _MAX_REGEX_DEPTH:
            raise error_cls("regex nesting depth exceeds safety limit")

        prev_has_var = False
        prev_var_chars: frozenset[int] | None = None
        first_consuming_seen = False
        starts_with_var = False
        head_var_chars: frozenset[int] | None = None
        seq_can_empty = True
        live_unbounded: list[frozenset[int] | None] = list(active_unbounded or ())

        for op, av in subpattern:
            if op in _BACKREF_OPS:
                raise error_cls("backreferences are forbidden in grep patterns")
            if op in _ATOMIC_OPS:
                raise error_cls("atomic groups are forbidden in grep patterns")
            if op in _ASSERT_OPS:
                if in_multi:
                    raise error_cls("lookaround assertions inside quantifiers are forbidden")
                walk(av[1], in_multi=False, depth=depth + 1, flags=flags)
                continue
            if op in _REPEAT_OPS:
                min_c, max_c, inner = av
                is_unbounded = max_c == _re_parser.MAXREPEAT
                is_variable = is_unbounded or min_c != max_c
                is_multi = is_unbounded or max_c > 1
                if not is_unbounded:
                    if max_c > _MAX_FINITE_REPEAT:
                        raise error_cls(
                            f"quantifier bound {max_c} exceeds {_MAX_FINITE_REPEAT}"
                        )
                    total_finite_repeat += max_c
                    if total_finite_repeat > _MAX_TOTAL_FINITE_REPEAT:
                        raise error_cls("total finite quantifier count exceeds safety limit")
                if in_multi and is_multi:
                    raise error_cls("nested quantifiers are forbidden")
                if is_variable:
                    variable_repeat_count += 1
                    if variable_repeat_count > _MAX_VARIABLE_REPEATS:
                        raise error_cls("too many variable/unbounded quantifiers in pattern")

                cur_chars, inner_nullable = _branch_first_chars(inner, flags)
                if is_multi and inner_nullable:
                    raise error_cls("nullable subpattern inside quantifier is forbidden")

                if is_unbounded:
                    if cur_chars is None:
                        broad_unbounded_count += 1
                        if broad_unbounded_count > 1:
                            raise error_cls(
                                "multiple unbounded wildcard quantifiers are forbidden"
                            )
                    if any(_chars_overlap(u, cur_chars) for u in live_unbounded):
                        raise error_cls(
                            "competing unbounded quantifiers without disjoint barrier are forbidden"
                        )
                    if min_c > 0 and cur_chars is not None:
                        live_unbounded = [u for u in live_unbounded if _chars_overlap(u, cur_chars)]
                    live_unbounded.append(cur_chars)
                elif min_c > 0 and not inner_nullable and cur_chars is not None:
                    live_unbounded = [u for u in live_unbounded if _chars_overlap(u, cur_chars)]

                if is_variable:
                    if prev_has_var and _chars_overlap(prev_var_chars, cur_chars):
                        raise error_cls(
                            "adjacent overlapping variable quantifiers are forbidden"
                        )
                    if not first_consuming_seen:
                        starts_with_var = True
                        head_var_chars = (
                            cur_chars
                            if head_var_chars is None and not starts_with_var
                            else _merge_chars(head_var_chars, cur_chars)
                            if head_var_chars is not None
                            else cur_chars
                        )
                    if min_c == 0 and prev_has_var:
                        prev_var_chars = _merge_chars(prev_var_chars, cur_chars)
                    else:
                        prev_var_chars = cur_chars
                    prev_has_var = True
                    if min_c > 0 and not inner_nullable:
                        first_consuming_seen = True
                        seq_can_empty = False
                else:
                    # Fixed repeat (min_c == max_c)
                    if min_c > 0 and not inner_nullable:
                        first_consuming_seen = True
                        seq_can_empty = False
                        prev_has_var = False
                        prev_var_chars = None

                walk(inner, in_multi=in_multi or is_multi, depth=depth + 1, flags=flags)
                continue

            if op == _re_parser.SUBPATTERN:
                sub_flags = (flags | av[1]) & ~av[2]
                s_var, s_hchars, e_var, e_tchars, sub_empty, live_unbounded = walk(
                    av[3],
                    in_multi=in_multi,
                    depth=depth + 1,
                    flags=sub_flags,
                    active_unbounded=live_unbounded,
                )
                if s_var and prev_has_var and _chars_overlap(prev_var_chars, s_hchars):
                    raise error_cls(
                        "adjacent overlapping variable quantifiers are forbidden"
                    )
                if not first_consuming_seen and s_var:
                    starts_with_var = True
                    head_var_chars = (
                        s_hchars
                        if head_var_chars is None
                        else _merge_chars(head_var_chars, s_hchars)
                    )
                if sub_empty:
                    if e_var:
                        prev_var_chars = (
                            _merge_chars(prev_var_chars, e_tchars)
                            if prev_has_var
                            else e_tchars
                        )
                        prev_has_var = True
                else:
                    first_consuming_seen = True
                    seq_can_empty = False
                    prev_has_var = e_var
                    prev_var_chars = e_tchars
                continue

            if op == _re_parser.BRANCH:
                if in_multi:
                    seen: set[int] = set()
                    for br in av[1]:
                        bc, bn = _branch_first_chars(br, flags)
                        if bn or bc is None:
                            raise error_cls("ambiguous or nullable alternation in quantifier")
                        if seen & bc:
                            raise error_cls("overlapping alternation branches in quantifier")
                        seen.update(bc)
                any_start_var = False
                union_head: frozenset[int] | None = frozenset()
                any_end_var = False
                union_tail: frozenset[int] | None = frozenset()
                any_empty = False
                merged_live: list[frozenset[int] | None] = []
                for br in av[1]:
                    s_v, s_hc, e_v, e_tc, b_empty, br_live = walk(
                        br,
                        in_multi=in_multi,
                        depth=depth + 1,
                        flags=flags,
                        active_unbounded=live_unbounded,
                    )
                    for u in br_live:
                        if u not in merged_live:
                            merged_live.append(u)
                    if s_v:
                        if prev_has_var and _chars_overlap(prev_var_chars, s_hc):
                            raise error_cls(
                                "adjacent overlapping variable quantifiers are forbidden"
                            )
                        any_start_var = True
                        union_head = _merge_chars(union_head, s_hc)
                    if e_v:
                        any_end_var = True
                        union_tail = _merge_chars(union_tail, e_tc)
                    any_empty = any_empty or b_empty
                live_unbounded = merged_live
                if not first_consuming_seen and any_start_var:
                    starts_with_var = True
                    head_var_chars = (
                        union_head
                        if head_var_chars is None
                        else _merge_chars(head_var_chars, union_head)
                    )
                if any_empty:
                    if any_end_var:
                        prev_var_chars = (
                            _merge_chars(prev_var_chars, union_tail)
                            if prev_has_var
                            else union_tail
                        )
                        prev_has_var = True
                else:
                    first_consuming_seen = True
                    seq_can_empty = False
                    prev_has_var = any_end_var
                    prev_var_chars = union_tail if any_end_var else None
                continue

            if op in _SIMPLE_SAFE_OPS:
                if op != _re_parser.AT:
                    tok_chars = _atom_char_set(op, av, flags)
                    if tok_chars is not None and live_unbounded:
                        live_unbounded = [
                            u for u in live_unbounded if _chars_overlap(u, tok_chars)
                        ]
                    first_consuming_seen = True
                    seq_can_empty = False
                    prev_has_var = False
                    prev_var_chars = None
                continue

            # Fail closed on any unrecognized regex AST opcode.
            raise error_cls(f"unsupported regex construct: {op!r}")

        return (
            starts_with_var,
            head_var_chars,
            prev_has_var,
            prev_var_chars,
            seq_can_empty,
            live_unbounded,
        )

    walk(parsed, in_multi=False, depth=0, flags=base_flags)
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise error_cls(f"failed to compile regex: {exc}") from exc
