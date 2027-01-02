"""openscidesk/control/turns.py - budget-enforced single turn loop driver (O16 §2.5).

Every model call reserves and settles through ``Budget`` (including on cancel/error).
Every tool call passes ``budget.check()`` and receives ``budget.seconds_left()``.
Every emitted ``tool_call`` is guaranteed a paired ``tool_result`` even on cancel or crash.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import time
import urllib.parse
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, Protocol

from msgspec import Struct

from openscidesk.store import INLINE_BLOB_LIMIT, DbConnection, DbError

from openscidesk.control.approvals import ActionChangedError, ApprovalError, ApprovalGate
from openscidesk.control.events import (
    AssistantMsg,
    Binding,
    Code,
    CodeResult,
    Compaction,
    FileRef,
    Item,
    LlmCall,
    Note,
    ToolCall,
    ToolResult,
    TurnEnd,
    UserMsg,
)
from openscidesk.control.ledger import (
    append_item,
    build_compaction_item,
    canonical_json,
    latest_reported_values,
    now_ms,
    put_blob,
    read_items,
    sanitize_utf8,
    sha256_bytes,
    sha256_text,
    tx,
)
from openscidesk.control.tokens import render as render_tokens
from openscidesk.runtime.ports import (
    EFFORT_LEVELS,
    SPEED_TIERS,
    Ask,
    ControlPort,
    CredentialStoreError,
    EffortLevel,
    LlmPort,
    LlmRequest,
    Price,
    SpeedTier,
)

_sanitize_utf8 = sanitize_utf8

_ISO_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?\b"
)
_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_DUR_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:ns|us|µs|ms|secs?|seconds?|mins?|minutes?|hrs?|hours?|s)\b",
    re.IGNORECASE,
)
_PATH_RE = re.compile(r"(?:/[\w.\-]+){2,}")
_TMP_NAME_RE = re.compile(r"\b(?:tmp|temp)[a-zA-Z0-9_\-]{4,}\b")
_HTTP_CODE_PREFIX_RE = re.compile(
    r"(?i)\b(http(?:/\d(?:\.\d)?)?\s+|status(?:[_\s]?code)?\s*[:=]?\s*)([1-5]\d{2})\b"
)
_HTTP_CODE_PHRASE_RE = re.compile(
    r"(?i)\b([45]\d{2})\b(?=\s+(?:not\s+found|internal\s+server|bad\s+(?:request|gateway)|"
    r"unauthorized|forbidden|too\s+many|service\s+unavailable|gateway\s+timeout|"
    r"conflict|unprocessable|client\s+error|server\s+error|error))"
)
_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_HTTP_SENTINEL_RE = re.compile(r"\x00HTTP(\d{3})\x00")
_WS_RE = re.compile(r"\s+")
_LOCAL_LLM_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_local_base_url(base_url: str) -> bool:
    if not base_url:
        return False
    try:
        host = (urllib.parse.urlparse(base_url).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in _LOCAL_LLM_HOSTS

DEFAULT_MAX_HISTORY_TOKENS = 64_000
DEFAULT_MAX_OUTPUT_TOKENS = 16_384
MAX_CELL_LLM_TOKENS = 4096
DEFAULT_SYSTEM_PROMPT = (
    "You are OpenSciDesk, a rigorous scientific research assistant. "
    "Verify every numeric result by running code in the session kernel rather than guessing. "
    "Report every key number you will cite using osd.report(name, value, ...) in code "
    "(with unit, n, ci, p, and method when applicable), and reference reported values in prose "
    "using {{name}} or {{name:.2f}} value tokens (e.g. {{hr:.2f}}, {{p_val:p}}). "
    "State uncertainty, sample sizes, and limitations clearly."
)


def _is_tool_parse_truncation_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    if "truncated or malformed tool arguments" in msg or "malformed tool" in msg:
        return True
    if "tool" in msg and "json" in msg and any(
        w in msg for w in ("truncated", "unterminated", "expecting", "eof")
    ):
        return True
    return False


def error_signature(name: str, message: str) -> str:
    """Normalized error signature preserving HTTP codes while stripping volatile tokens."""
    text = message.strip().splitlines()[-1] if message.strip() else ""
    text = _ISO_TS_RE.sub("<ts>", text)
    text = _ADDR_RE.sub("<addr>", text)
    text = _DUR_RE.sub("<dur>", text)
    text = _PATH_RE.sub("<path>", text)
    text = _TMP_NAME_RE.sub("<tmp>", text)
    # Protect HTTP status codes before replacing generic numbers.
    text = _HTTP_CODE_PREFIX_RE.sub(lambda m: f"{m.group(1)}\x00HTTP{m.group(2)}\x00", text)
    text = _HTTP_CODE_PHRASE_RE.sub(lambda m: f"\x00HTTP{m.group(1)}\x00", text)
    text = _NUMBER_RE.sub("<n>", text)
    text = _HTTP_SENTINEL_RE.sub(r"\1", text)
    text = _WS_RE.sub(" ", text).strip()
    return hashlib.sha256(f"{name}|{text[:300]}".encode("utf-8", errors="replace")).hexdigest()[:16]


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, str):
        return _sanitize_utf8(value)
    if isinstance(value, Mapping):
        return {_sanitize_utf8(str(k)): _sanitize_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_value(v) for v in value)
    return value


def estimate_tokens(text: str) -> int:
    """Estimate token count: ASCII at ~4 chars/token and CJK/non-ASCII at ~1 token/char."""
    if not text:
        return 0
    if text.isascii():
        return max(1, len(text) // 4)
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii_chars = len(text) - ascii_chars
    return max(1, ascii_chars // 4 + non_ascii_chars)


def _estimate_request_tokens_single_pass(req: LlmRequest) -> tuple[int, int]:
    """Return ``(token_estimate, char_count_estimate)`` serializing each message/tool once."""
    chars = len(req.system) if req.system else 0
    total = estimate_tokens(req.system) if req.system else 0
    for msg in req.messages:
        s = json.dumps(msg, ensure_ascii=False, default=str)
        chars += len(s)
        total += estimate_tokens(s)
    for tool in req.tools:
        s = json.dumps(tool, ensure_ascii=False, default=str)
        chars += len(s)
        total += estimate_tokens(s)
    return max(1, total), max(1, (chars + 3) // 4)


def estimate_request_tokens(req: LlmRequest) -> int:
    """Conservative fallback token estimate for an ``LlmRequest``."""
    est, _char_est = _estimate_request_tokens_single_pass(req)
    return est


def _estimate_in_tokens(llm: LlmPort, req: LlmRequest) -> int:
    est, char_est = _estimate_request_tokens_single_pass(req)
    count_fn = getattr(type(llm), "count", None)
    if getattr(count_fn, "_is_default_char_count", False) and "count" not in getattr(
        llm, "__dict__", {}
    ):
        return max(char_est, est)
    return max(int(llm.count(req)), est)


class Finish(Struct, frozen=True):
    met: bool
    summary: str
    open_findings: int = 0


class TurnRequest(Struct, frozen=True):
    session_id: str
    prompt: str
    origin: Literal["user", "auto", "subagent", "review_fix"]
    auto_run_id: str | None = None
    step_no: int | None = None
    extra_tools: tuple[str, ...] = ()
    model: str | None = None
    client_key: str | None = None
    system: str = ""
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    approval_policy: Literal["ask", "deny_and_report"] = "ask"
    effort: EffortLevel | None = None
    thinking: bool | None = None
    speed: SpeedTier | None = None
    attachments: tuple[FileRef, ...] = ()


class TurnOutcome(Struct, frozen=True):
    turn_id: str
    status: Literal["done", "failed", "cancelled", "interrupted"]
    stop_reason: str | None = None
    evidence: frozenset[str] = frozenset()
    errors: tuple[str, ...] = ()
    unverified: tuple[str, ...] = ()
    finish: Finish | None = None
    text: str = ""
    run_ids: tuple[str, ...] = ()
    artifact_ids: tuple[str, ...] = ()


class Stop(Exception):
    """Raised by a Budget when a cap, pause, or cancellation stops the turn."""


class UnknownModelPriceError(Stop):
    """Raised when a dollar spend cap is enforced but model pricing is unknown."""


class RestrictedProjectError(PermissionError):
    """Raised when a restricted project attempts an outbound non-local LLM call."""


class Budget(Protocol):
    def reserve(self, worst_uusd: int, worst_tokens: int) -> None: ...
    def settle(self, worst_uusd: int, actual_uusd: int, tokens: int) -> None: ...
    def check(self) -> None: ...
    def seconds_left(self) -> float: ...


class TurnRunner(Protocol):
    async def run_turn(self, req: TurnRequest, budget: Budget) -> TurnOutcome: ...


class ToolOutcome(Struct, frozen=True):
    status: Literal["ok", "error", "denied", "interrupted"] = "ok"
    preview: str = ""
    sources: tuple[str, ...] = ()
    evidence: frozenset[str] = frozenset()
    error_name: str = ""
    run_id: str | None = None
    artifact_id: str | None = None


class ToolNeedApproval(Struct, frozen=True):
    trigger: str
    rule: str
    summary: str
    action: dict[str, Any]
    created_by_run: bool = False
    job_in_envelope: bool = False


ApprovalWaiterResult = str | tuple[str, str | None]
ToolFn = Callable[[str, dict[str, Any], float], Awaitable[ToolOutcome]]
ApprovalClassifier = Callable[[str, dict[str, Any]], ToolNeedApproval | None]
ApprovalWaiterFn = Callable[[str], Awaitable[ApprovalWaiterResult]]
ReviewFn = Callable[[str], Awaitable[list[str]]]
UnverifiedFn = Callable[[str], tuple[str, ...]]
WaitHumanHook = Callable[[str, str | None, str], None]
HumanAnsweredHook = Callable[[str, str | None], None]


def _unpack_approval_result(res: ApprovalWaiterResult) -> tuple[str, str | None]:
    if isinstance(res, tuple):
        decision = str(res[0])
        answer = None if len(res) < 2 or res[1] is None else str(res[1])
        return decision, answer
    return str(res), None


class TurnBudget:
    """Interactive-turn implementation of ``Budget`` with optional hard caps."""

    def __init__(
        self,
        *,
        max_tokens: int = 1_500_000,
        max_active_ms: int = 120 * 60_000,
        max_spend_uusd: int | None = None,
        max_cost_uusd: int | None = None,
    ) -> None:
        self.max_tokens = max_tokens
        self.max_active_ms = max_active_ms
        self.max_spend_uusd = (
            max_spend_uusd if max_spend_uusd is not None else max_cost_uusd
        )
        self.tokens = 0
        self.spent_uusd = 0
        self.reserved_uusd = 0
        self.started_at = time.monotonic()
        self._paused_at: float | None = None
        self._paused_total_s: float = 0.0
        self.cancelled = False
        self.cancel_reason = "cancelled"

    @property
    def max_cost_uusd(self) -> int | None:
        return self.max_spend_uusd

    def has_spend_cap(self) -> bool:
        return self.max_spend_uusd is not None

    def pause_clock(self) -> None:
        if self._paused_at is None:
            self._paused_at = time.monotonic()

    def resume_clock(self) -> None:
        if self._paused_at is not None:
            self._paused_total_s += max(0.0, time.monotonic() - self._paused_at)
            self._paused_at = None

    def cancel(self, reason: str = "cancelled") -> None:
        self.cancelled = True
        self.cancel_reason = reason

    def seconds_left(self) -> float:
        now = self._paused_at if self._paused_at is not None else time.monotonic()
        elapsed_ms = max(0.0, (now - self.started_at - self._paused_total_s) * 1000.0)
        return max(0.0, (self.max_active_ms - elapsed_ms) / 1000.0)

    def check(self) -> None:
        if self.cancelled:
            raise Stop(self.cancel_reason)
        if self.seconds_left() <= 0:
            raise Stop("budget_time")

    def reserve(self, worst_uusd: int, worst_tokens: int) -> None:
        self.check()
        if self.tokens + worst_tokens > self.max_tokens:
            raise Stop("budget_tokens")
        if (
            self.max_spend_uusd is not None
            and self.spent_uusd + self.reserved_uusd + worst_uusd > self.max_spend_uusd
        ):
            raise Stop("budget_spend")
        self.reserved_uusd += worst_uusd

    def settle(self, worst_uusd: int, actual_uusd: int, tokens: int) -> None:
        self.reserved_uusd = max(0, self.reserved_uusd - worst_uusd)
        self.spent_uusd += actual_uusd
        self.tokens += tokens


def _budget_has_spend_cap(budget: Budget) -> bool:
    has_cap = getattr(budget, "has_spend_cap", None)
    if callable(has_cap):
        return bool(has_cap())
    return (
        getattr(budget, "max_spend_uusd", None) is not None
        or getattr(budget, "max_cost_uusd", None) is not None
    )


def _ceil_div_mtok(cost_product: int) -> int:
    if cost_product <= 0:
        return 0
    return (cost_product + 999_999) // 1_000_000


def _worst_case_cost(
    price: Price | None,
    input_tokens: int,
    max_output_tokens: int,
    *,
    require_price: bool = False,
    model: str = "",
) -> int:
    if price is None:
        if require_price:
            raise UnknownModelPriceError(
                f"Cannot enforce spend cap for model {model!r}: price is unknown."
            )
        return 0
    return _ceil_div_mtok(
        input_tokens * price.in_uusd_per_mtok
        + max_output_tokens * price.out_uusd_per_mtok
    )


def _unpack_usage(usage: Sequence[int]) -> tuple[int, int, int, int]:
    """Normalize 3-tuple (in, out, cache_read) or 4-tuple (uncached_in, out, cache_read, cache_write)."""
    n = len(usage)
    if n == 4:
        return int(usage[0]), int(usage[1]), int(usage[2]), int(usage[3])
    if n == 3:
        return int(usage[0]), int(usage[1]), int(usage[2]), 0
    raise ValueError(f"expected 3- or 4-tuple usage, got length {n}")


def _actual_cost(
    price: Price | None,
    tokens_in_or_usage: int | Sequence[int],
    tokens_out: int | None = None,
    tokens_cache: int = 0,
    tokens_cache_write: int = 0,
) -> int | None:
    """Compute micro-USD cost from a 3-tuple or 4-tuple usage (or positional args)."""
    if price is None:
        return None
    if isinstance(tokens_in_or_usage, (tuple, list)):
        t_in, t_out, t_cache, t_cw = _unpack_usage(tokens_in_or_usage)
    else:
        if tokens_out is None:
            raise TypeError("tokens_out is required when passing positional token counts")
        t_in = int(tokens_in_or_usage)
        t_out = int(tokens_out)
        t_cache = int(tokens_cache)
        t_cw = int(tokens_cache_write)
    cw_rate = getattr(price, "cache_write_uusd_per_mtok", None)
    if cw_rate is None:
        cw_rate = price.in_uusd_per_mtok
    return _ceil_div_mtok(
        t_in * price.in_uusd_per_mtok
        + t_out * price.out_uusd_per_mtok
        + t_cache * price.cache_uusd_per_mtok
        + t_cw * int(cw_rate)
    )


def _format_tool_calls(
    calls: Sequence[tuple[str, str, dict[str, Any]]],
) -> list[dict[str, Any]]:
    return [
        {
            "id": cid,
            "type": "function",
            "function": {
                "name": name,
                "arguments": canonical_json(args).decode("utf-8"),
            },
        }
        for cid, name, args in calls
    ]


def _decode_raw_block(raw: bytes) -> dict[str, Any] | None:
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _build_assistant_round_message(
    round_text: Sequence[str],
    round_calls: Sequence[tuple[str, str, dict[str, Any]]],
    raw_entries: Sequence[tuple[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Build assistant message for multi-round replay, preserving raw provider blocks."""
    assistant_text = _sanitize_utf8("".join(round_text))
    formatted_calls = _format_tool_calls(round_calls)
    raw_blocks = [val for kind, val in raw_entries if kind == "raw"]

    if not raw_blocks:
        msg: dict[str, Any] = {"role": "assistant", "content": assistant_text}
        if formatted_calls:
            msg["tool_calls"] = formatted_calls
        return msg, []

    is_typed = any("type" in blk for blk in raw_blocks)
    blocks: list[dict[str, Any]] = []
    text_buf: list[str] = []

    def _flush_text() -> None:
        if not text_buf:
            return
        seg = _sanitize_utf8("".join(text_buf))
        text_buf.clear()
        if not seg:
            return
        if is_typed:
            blocks.append({"type": "text", "text": seg})
        else:
            blocks.append({"text": seg})

    for kind, val in raw_entries:
        if kind == "text":
            text_buf.append(val)
        elif kind == "raw":
            _flush_text()
            blocks.append(val)
        elif kind == "tool_call":
            _flush_text()
            cid, name, args = val
            if is_typed:
                blocks.append({"type": "tool_use", "id": cid, "name": name, "input": args})
            else:
                blocks.append({"functionCall": {"name": name, "args": args}})
    _flush_text()

    msg = {"role": "assistant", "content": blocks}
    if formatted_calls:
        msg["tool_calls"] = formatted_calls
    return msg, raw_blocks


def _read_items_from_latest_compaction(
    db: DbConnection, session_id: str
) -> list[Item]:
    """Read durable items starting at the most recent ``compaction`` item (or seq 1)."""
    comp_row = db.execute(
        "SELECT seq FROM item WHERE session_id = ? AND kind = 'compaction' ORDER BY seq DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    after = max(0, int(comp_row[0]) - 1) if comp_row is not None else 0
    collected: list[Item] = []
    while True:
        batch = read_items(db, session_id, after=after, limit=500)
        if not batch:
            break
        collected.extend(batch)
        after = batch[-1].seq
        if len(batch) < 500:
            break
    return collected


def _build_history_messages(
    db: DbConnection,
    session_id: str,
    current_turn_id: str,
    current_prompt: str,
    *,
    max_history_tokens: int = DEFAULT_MAX_HISTORY_TOKENS,
    preloaded_items: list[Item] | None = None,
) -> list[dict[str, Any]]:
    """Build bounded initial ``messages`` from durable items since latest compaction."""
    items = (
        preloaded_items
        if preloaded_items is not None
        else _read_items_from_latest_compaction(db, session_id)
    )
    prior_items = [it for it in items if it.turn_id != current_turn_id]

    compaction_msg: dict[str, Any] | None = None
    groups: list[list[dict[str, Any]]] = []
    call_name_map: dict[str, str] = {}

    idx = 0
    n = len(prior_items)
    while idx < n:
        it = prior_items[idx]
        data = it.data
        if isinstance(data, Compaction):
            summary = _sanitize_utf8(it.text or "")
            compaction_msg = {
                "role": "user",
                "content": f"[Conversation summary through seq {data.through_seq}]\n{summary}".strip(),
            }
            idx += 1
            continue

        if isinstance(data, UserMsg):
            groups.append([{"role": "user", "content": _sanitize_utf8(it.text or "")}])
            idx += 1
            continue

        if isinstance(data, AssistantMsg):
            text = _sanitize_utf8(it.text or "")
            # Look ahead to merge immediate tool_call items in the same turn.
            j = idx + 1
            tool_calls: list[tuple[str, str, dict[str, Any]]] = []
            while j < n:
                nxt = prior_items[j]
                if nxt.turn_id != it.turn_id:
                    break
                if isinstance(nxt.data, ToolCall):
                    tc = nxt.data
                    tool_calls.append((tc.call_id, tc.name, dict(tc.args)))
                    call_name_map[tc.call_id] = tc.name
                    j += 1
                elif isinstance(nxt.data, (LlmCall, Note)):
                    j += 1
                else:
                    break
            if tool_calls:
                grp: list[dict[str, Any]] = [
                    {
                        "role": "assistant",
                        "content": text,
                        "tool_calls": _format_tool_calls(tool_calls),
                    }
                ]
                wanted_ids = {cid for cid, _, _ in tool_calls}
                while j < n and wanted_ids:
                    nxt = prior_items[j]
                    if nxt.turn_id != it.turn_id:
                        break
                    if isinstance(nxt.data, ToolResult) and nxt.data.call_id in wanted_ids:
                        tr = nxt.data
                        grp.append(
                            {
                                "role": "tool",
                                "call_id": tr.call_id,
                                "name": call_name_map.get(tr.call_id, ""),
                                "content": _sanitize_utf8(tr.preview or tr.status),
                            }
                        )
                        wanted_ids.discard(tr.call_id)
                        j += 1
                    elif isinstance(nxt.data, (UserMsg, AssistantMsg, ToolCall, Compaction)):
                        break
                    else:
                        j += 1
                # Only keep assistant(tool_calls) group if every tool_call has a result.
                if not wanted_ids:
                    groups.append(grp)
                elif text:
                    groups.append([{"role": "assistant", "content": text}])
                idx = j
                continue
            groups.append([{"role": "assistant", "content": text}])
            idx += 1
            continue

        if isinstance(data, ToolCall):
            tool_calls = [(data.call_id, data.name, dict(data.args))]
            call_name_map[data.call_id] = data.name
            j = idx + 1
            while j < n:
                nxt = prior_items[j]
                if nxt.turn_id != it.turn_id:
                    break
                if isinstance(nxt.data, ToolCall):
                    tc = nxt.data
                    tool_calls.append((tc.call_id, tc.name, dict(tc.args)))
                    call_name_map[tc.call_id] = tc.name
                    j += 1
                elif isinstance(nxt.data, (LlmCall, Note)):
                    j += 1
                else:
                    break
            grp = [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": _format_tool_calls(tool_calls),
                }
            ]
            wanted_ids = {cid for cid, _, _ in tool_calls}
            while j < n and wanted_ids:
                nxt = prior_items[j]
                if nxt.turn_id != it.turn_id:
                    break
                if isinstance(nxt.data, ToolResult) and nxt.data.call_id in wanted_ids:
                    tr = nxt.data
                    grp.append(
                        {
                            "role": "tool",
                            "call_id": tr.call_id,
                            "name": call_name_map.get(tr.call_id, ""),
                            "content": _sanitize_utf8(tr.preview or tr.status),
                        }
                    )
                    wanted_ids.discard(tr.call_id)
                    j += 1
                elif isinstance(nxt.data, (UserMsg, AssistantMsg, ToolCall, Compaction)):
                    break
                else:
                    j += 1
            if not wanted_ids:
                groups.append(grp)
            idx = j
            continue

        idx += 1

    # Enforce deterministic token budget over prior history (newest groups win; compaction kept).
    budget_left = max(0, int(max_history_tokens))
    prefix: list[dict[str, Any]] = []
    if compaction_msg is not None and budget_left > 0:
        comp_tokens = estimate_tokens(json.dumps(compaction_msg, ensure_ascii=False))
        if comp_tokens <= budget_left:
            prefix.append(compaction_msg)
            budget_left -= comp_tokens
        else:
            # Truncate oversized compaction summary deterministically to fit cap.
            char_cap = max(64, budget_left * 3)
            truncated = dict(compaction_msg)
            truncated["content"] = str(compaction_msg["content"])[:char_cap]
            prefix.append(truncated)
            budget_left = 0

    kept_reversed: list[list[dict[str, Any]]] = []
    for grp in reversed(groups):
        grp_tokens = sum(
            estimate_tokens(json.dumps(m, ensure_ascii=False)) for m in grp
        )
        if grp_tokens <= budget_left:
            kept_reversed.append(grp)
            budget_left -= grp_tokens
        else:
            break

    kept = list(reversed(kept_reversed))
    while kept and (not kept[0] or kept[0][0].get("role") != "user"):
        kept.pop(0)

    result: list[dict[str, Any]] = list(prefix)
    for grp in kept:
        result.extend(grp)
    result.append({"role": "user", "content": _sanitize_utf8(current_prompt)})
    return result


class SessionControlPort:
    """Concrete ``ControlPort`` implementation bridging runtime upward calls to control."""

    def __init__(
        self,
        db: DbConnection,
        *,
        approvals: ApprovalGate | None = None,
        approval_waiter: ApprovalWaiterFn | None = None,
        blob_dir: Path | None = None,
        on_live: Callable[[str, str, str], None] | None = None,
        turn_id_lookup: Callable[[str], str | None] | None = None,
        on_wait_human: Callable[[str, str], None] | None = None,
        on_human_answered: Callable[[str], None] | None = None,
    ) -> None:
        self.db = db
        self.approvals = approvals or ApprovalGate(db)
        self.approval_waiter = approval_waiter
        self.blob_dir = blob_dir
        self._on_live = on_live
        self._turn_id_lookup = turn_id_lookup
        self._on_wait_human = on_wait_human
        self._on_human_answered = on_human_answered

    async def ask(self, ask: Ask) -> Literal["approved", "denied", "expired"]:
        """Check standing grants or request a human checkpoint and await decision."""
        row = self.db.execute(
            "SELECT project_id FROM session WHERE id = ?",
            (ask.session_id,),
        ).fetchone()
        if row is None:
            raise LookupError(f"session not found: {ask.session_id}")
        project_id = str(row[0])
        if not self.approvals.requires_approval(
            project_id=project_id,
            session_id=ask.session_id,
            trigger=ask.trigger,
            rule=ask.rule,
        ):
            return "approved"

        turn_id = self._turn_id_lookup(ask.session_id) if self._turn_id_lookup else None
        if turn_id is None:
            trow = self.db.execute(
                "SELECT id FROM turn WHERE session_id = ? AND status IN ('running', 'waiting') LIMIT 1",
                (ask.session_id,),
            ).fetchone()
            turn_id = str(trow[0]) if trow is not None else None

        aid, _ = self.approvals.request(
            project_id=project_id,
            session_id=ask.session_id,
            turn_id=turn_id,
            trigger=ask.trigger,
            rule=ask.rule,
            summary=_sanitize_utf8(ask.summary),
            action=_sanitize_value(ask.action),
        )
        if self.approval_waiter is None:
            return "denied"
        if self._on_wait_human is not None:
            self._on_wait_human(ask.session_id, ask.trigger)
        try:
            raw_res = await self.approval_waiter(aid)
        finally:
            if self._on_human_answered is not None:
                self._on_human_answered(ask.session_id)
        decision, _ = _unpack_approval_result(raw_res)
        if decision == "approved":
            ap_row = self.db.execute(
                "SELECT status, scope FROM approval WHERE id = ?", (aid,)
            ).fetchone()
            if ap_row is not None and ap_row[0] == "approved" and ap_row[1] == "once":
                self.approvals.verify_action_binding(aid, ask.action)
            return "approved"
        if decision == "expired":
            return "expired"
        return "denied"

    async def put_blob(self, data: bytes) -> str:
        """Persist bytes into the content-addressed blob store."""
        return put_blob(self.db, data, blob_dir=self.blob_dir)

    def live(self, session_id: str, stream: str, text: str) -> None:
        """Forward a sanitized ephemeral live chunk to the registered live sink."""
        if self._on_live is not None:
            self._on_live(session_id, stream, _sanitize_utf8(text))

    def note(self, session_id: str, code: str, args: dict[str, Any]) -> None:
        """Append a durable ``Note`` item to ``session_id``."""
        append_item(
            self.db,
            session_id,
            "system",
            Note(code=_sanitize_utf8(code), args=_sanitize_value(dict(args))),
        )


class _ActiveTurn:
    def __init__(self, turn_id: str, session_id: str) -> None:
        self.turn_id = turn_id
        self.session_id = session_id
        self.cancel_requested = False
        self.cancel_reason = "user_cancelled"
        self.task: asyncio.Task[Any] | None = None
        self.steer_queue: list[str] = []
        self.extra_tokens_in: int = 0
        self.extra_tokens_out: int = 0
        self.extra_tokens_cache: int = 0
        self.extra_cost_uusd: int = 0


class TurnLoop:
    """Single budget-enforced turn loop shared by chat, Auto Mode, and subagents."""

    def __init__(
        self,
        db: DbConnection,
        llm: LlmPort,
        *,
        default_model: str = "default",
        provider: str = "default",
        tools: Mapping[str, dict[str, Any]] | None = None,
        execute_tool: ToolFn | None = None,
        approvals: ApprovalGate | None = None,
        classify_approval: ApprovalClassifier | None = None,
        approval_waiter: ApprovalWaiterFn | None = None,
        control: ControlPort | None = None,
        review_fn: ReviewFn | None = None,
        unverified_fn: UnverifiedFn | None = None,
        max_rounds: int = 16,
        max_history_tokens: int = DEFAULT_MAX_HISTORY_TOKENS,
        blob_dir: Path | None = None,
        on_wait_human: WaitHumanHook | None = None,
        on_human_answered: HumanAnsweredHook | None = None,
        on_cancel_subagents: Callable[[str], int] | None = None,
        is_model_local: Callable[[str | None], bool] | None = None,
    ) -> None:
        self.db = db
        self.llm = llm
        self.default_model = default_model
        self.provider = provider
        self.tool_specs = dict(tools or {})
        self.execute_tool = execute_tool
        self.approvals = approvals
        self.classify_approval = classify_approval
        self.approval_waiter = approval_waiter
        self.control = control
        self.review_fn = review_fn
        self.unverified_fn = unverified_fn
        self.max_rounds = max_rounds
        self.max_history_tokens = max_history_tokens
        self.blob_dir = blob_dir
        self.on_wait_human = on_wait_human
        self.on_human_answered = on_human_answered
        self.on_cancel_subagents = on_cancel_subagents
        self.is_model_local = is_model_local
        self._active: dict[str, _ActiveTurn] = {}
        self._finish_attempts: OrderedDict[str, int] = OrderedDict()
        self._turn_created_waiters: dict[str, list[asyncio.Event]] = {}

    def watch_turn_created(
        self, session_id: str, event: asyncio.Event
    ) -> Callable[[], None]:
        """Register an ``asyncio.Event`` signaled once ``_create_turn_row`` commits."""
        bucket = self._turn_created_waiters.setdefault(session_id, [])
        bucket.append(event)

        def _unwatch() -> None:
            waiters = self._turn_created_waiters.get(session_id)
            if waiters is None:
                return
            with contextlib.suppress(ValueError):
                waiters.remove(event)
            if not waiters:
                self._turn_created_waiters.pop(session_id, None)

        return _unwatch

    def _notify_turn_created(self, session_id: str) -> None:
        waiters = self._turn_created_waiters.get(session_id)
        if not waiters:
            return
        for ev in list(waiters):
            ev.set()

    def _resolve_llm_options(
        self, req: TurnRequest
    ) -> tuple[EffortLevel | None, bool, SpeedTier | None]:
        """Resolve effort/thinking/speed from TurnRequest with settings fallback."""
        setting_effort: Any = None
        setting_thinking: Any = None
        setting_speed: Any = None
        with contextlib.suppress(Exception):
            rows = self.db.execute(
                "SELECT key, value FROM setting WHERE key IN ('llm', 'llm.effort', 'llm.thinking', 'llm.speed')"
            ).fetchall()
            parsed: dict[str, Any] = {}
            for r in rows:
                with contextlib.suppress(ValueError, TypeError):
                    parsed[str(r[0])] = json.loads(str(r[1]))
            llm_obj = parsed.get("llm") if isinstance(parsed.get("llm"), Mapping) else {}
            setting_effort = parsed.get("llm.effort", llm_obj.get("effort"))
            setting_thinking = parsed.get("llm.thinking", llm_obj.get("thinking"))
            setting_speed = parsed.get("llm.speed", llm_obj.get("speed"))

        raw_effort = req.effort if req.effort is not None else setting_effort
        eff_effort: EffortLevel | None = (
            raw_effort if isinstance(raw_effort, str) and raw_effort in EFFORT_LEVELS else None
        )
        if req.thinking is not None:
            eff_thinking = bool(req.thinking)
        elif isinstance(setting_thinking, bool):
            eff_thinking = setting_thinking
        else:
            eff_thinking = True
        raw_speed = req.speed if req.speed is not None else setting_speed
        eff_speed: SpeedTier | None = (
            raw_speed if isinstance(raw_speed, str) and raw_speed in SPEED_TIERS else None
        )
        return eff_effort, eff_thinking, eff_speed

    def _check_llm_allowed(self, project_id: str, model: str) -> None:
        """Re-verify restricted-project policy immediately before every LLM call (O19 P1-1)."""
        row = self.db.execute(
            "SELECT data_class FROM project WHERE id = ?", (project_id,)
        ).fetchone()
        if row is None or str(row[0]) != "restricted":
            return
        local_ok = False
        if self.is_model_local is not None:
            local_ok = bool(self.is_model_local(model))
        elif getattr(self.llm, "is_local", False):
            local_ok = True
        else:
            route_fn = getattr(self.llm, "_route", None)
            if callable(route_fn):
                try:
                    cfg, _m = route_fn(model)
                    local_ok = _is_local_base_url(str(getattr(cfg, "base_url", "")))
                except Exception:
                    local_ok = False
            else:
                burl = getattr(self.llm, "base_url", "")
                local_ok = _is_local_base_url(str(burl)) if burl else False
        if not local_ok:
            raise RestrictedProjectError(
                "restricted_project: Outbound non-local LLM calls are blocked on restricted projects."
            )

    def cancel(self, turn_id: str, reason: str = "user_cancelled") -> bool:
        """Request prompt cancellation of an active turn."""
        act = self._active.get(turn_id)
        if act is None:
            return False
        act.cancel_requested = True
        act.cancel_reason = reason
        if self.on_cancel_subagents is not None:
            with contextlib.suppress(Exception):
                self.on_cancel_subagents(act.session_id)
        if act.task is not None and not act.task.done():
            act.task.cancel()
        return True

    def cancel_session(self, session_id: str, reason: str = "user_cancelled") -> int:
        """Cancel all active turns belonging to ``session_id``."""
        count = 0
        for tid, act in list(self._active.items()):
            if act.session_id == session_id and self.cancel(tid, reason):
                count += 1
        return count

    def steer(self, turn_id: str, text: str) -> bool:
        """Queue a steering message delivered at the next tool call or turn boundary."""
        act = self._active.get(turn_id)
        if act is None:
            return False
        act.steer_queue.append(_sanitize_utf8(text))
        return True

    def _create_turn_row(self, req: TurnRequest, turn_id: str, model: str) -> str:
        stamp = now_ms()
        clean_prompt = _sanitize_utf8(req.prompt)
        with tx(self.db):
            sess = self.db.execute(
                "SELECT project_id FROM session WHERE id = ?",
                (req.session_id,),
            ).fetchone()
            if sess is None:
                raise LookupError(f"session not found: {req.session_id}")
            project_id = str(sess[0])
            row = self.db.execute(
                "SELECT COALESCE(MAX(ordinal), 0) FROM turn WHERE session_id = ?",
                (req.session_id,),
            ).fetchone()
            ordinal = int(row[0]) + 1
            self.db.execute(
                """INSERT INTO turn
                   (id, session_id, ordinal, origin, auto_run_id, step_no,
                    status, model, client_key, started_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?)""",
                (
                    turn_id,
                    req.session_id,
                    ordinal,
                    req.origin,
                    req.auto_run_id,
                    req.step_no,
                    model,
                    req.client_key,
                    stamp,
                ),
            )
            append_item(
                self.db,
                req.session_id,
                "user",
                UserMsg(attachments=list(req.attachments)),
                turn_id=turn_id,
                text=clean_prompt,
                ts=stamp,
            )
        self._notify_turn_created(req.session_id)
        return project_id

    def _finish_turn_row(
        self,
        *,
        session_id: str,
        turn_id: str,
        status: Literal["done", "failed", "cancelled", "interrupted"],
        stop_reason: str | None,
        tokens_in: int,
        tokens_out: int,
        tokens_cache: int,
        cost_uusd: int,
    ) -> None:
        stamp = now_ms()
        clean_reason = None if stop_reason is None else _sanitize_utf8(stop_reason)
        try:
            with tx(self.db):
                self.db.execute(
                    """UPDATE turn
                       SET status = ?, stop_reason = ?, tokens_in = ?, tokens_out = ?,
                           tokens_cache = ?, cost_uusd = ?, ended_at = ?
                       WHERE id = ?""",
                    (
                        status,
                        clean_reason,
                        tokens_in,
                        tokens_out,
                        tokens_cache,
                        cost_uusd,
                        stamp,
                        turn_id,
                    ),
                )
                append_item(
                    self.db,
                    session_id,
                    "system",
                    TurnEnd(status=status, stop_reason=clean_reason),
                    turn_id=turn_id,
                    ts=stamp,
                )
        except Exception:
            # Last-resort guard: ensure the turn row itself NEVER remains stuck in 'running'.
            with contextlib.suppress(Exception):
                with tx(self.db):
                    self.db.execute(
                        """UPDATE turn
                           SET status = ?, stop_reason = ?, tokens_in = ?, tokens_out = ?,
                               tokens_cache = ?, cost_uusd = ?, ended_at = ?
                           WHERE id = ? AND status IN ('running', 'waiting')""",
                        (
                            status,
                            clean_reason,
                            tokens_in,
                            tokens_out,
                            tokens_cache,
                            cost_uusd,
                            stamp,
                            turn_id,
                        ),
                    )

    def _flush_pending_calls(
        self,
        session_id: str,
        turn_id: str,
        pending_calls: dict[str, str],
        reason: str,
    ) -> list[str]:
        errs: list[str] = []
        clean_reason = _sanitize_utf8(reason)
        items = list(pending_calls.items())
        with tx(self.db):
            for call_id, name in items:
                append_item(
                    self.db,
                    session_id,
                    "system",
                    ToolResult(
                        call_id=call_id,
                        status="interrupted",
                        preview=f"Interrupted before completion: {clean_reason}",
                    ),
                    turn_id=turn_id,
                )
        for call_id, name in items:
            errs.append(error_signature(name, clean_reason))
            pending_calls.pop(call_id, None)
        return errs

    async def _await_human_approval(
        self,
        aid: str,
        *,
        turn_id: str | None,
        auto_run_id: str | None,
        trigger: str,
        budget: Budget | None = None,
    ) -> tuple[str, str | None]:
        """Mark turn/auto waiting while blocked on human approval, pausing active time."""
        if self.approval_waiter is None:
            return "denied", None
        if turn_id is not None:
            with contextlib.suppress(DbError):
                with tx(self.db):
                    self.db.execute(
                        "UPDATE turn SET status = 'waiting' WHERE id = ? AND status = 'running'",
                        (turn_id,),
                    )
        pause_clock = getattr(budget, "pause_clock", None)
        resume_clock = getattr(budget, "resume_clock", None)
        if callable(pause_clock):
            pause_clock()
        if self.on_wait_human is not None and (turn_id is not None or auto_run_id is not None):
            self.on_wait_human(turn_id or "", auto_run_id, trigger)
        try:
            raw = await self.approval_waiter(aid)
            return _unpack_approval_result(raw)
        finally:
            if callable(resume_clock):
                resume_clock()
            if turn_id is not None:
                with contextlib.suppress(DbError):
                    with tx(self.db):
                        self.db.execute(
                            "UPDATE turn SET status = 'running' WHERE id = ? AND status = 'waiting'",
                            (turn_id,),
                        )
            if self.on_human_answered is not None and (turn_id is not None or auto_run_id is not None):
                self.on_human_answered(turn_id or "", auto_run_id)

    def _verify_once_approval(
        self, aid: str, action: Mapping[str, Any]
    ) -> None:
        """Verify action binding when consuming an approved ``once`` approval."""
        if self.approvals is None:
            return
        row_ap = self.db.execute(
            "SELECT status, scope FROM approval WHERE id = ?", (aid,)
        ).fetchone()
        if row_ap is None:
            return
        status, scope = str(row_ap[0]), str(row_ap[1])
        if status == "approved" and scope == "once":
            self.approvals.verify_action_binding(aid, action)
        elif status in ("denied", "expired"):
            raise ApprovalError(
                "not_approved",
                f"Approval {aid} has status '{status}'.",
                409,
            )

    def _prepare_raw_blocks_blob(
        self, raw_blocks: list[dict[str, Any]]
    ) -> tuple[bytes | None, str | None]:
        """Return (inline_bytes, external_sha); writes >INLINE_BLOB_LIMIT to disk outside tx()."""
        if not raw_blocks:
            return None, None
        raw_bytes = json.dumps(
            _sanitize_value(raw_blocks),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(raw_bytes) <= INLINE_BLOB_LIMIT:
            return raw_bytes, None
        if self.blob_dir is not None:
            return None, put_blob(self.db, raw_bytes, blob_dir=self.blob_dir)
        return None, None

    def _render_assistant_text(
        self, session_id: str, raw_text: str
    ) -> tuple[str, list[Binding]]:
        """Render ``{{name[:spec]}}`` value tokens against latest reported values (P2-2)."""
        if "{{" not in raw_text:
            return raw_text, []
        try:
            latest = latest_reported_values(self.db, session_id)
            rendered, bindings, _missing = render_tokens(raw_text, latest)
            return rendered, bindings
        except Exception:
            return raw_text, []

    def _maybe_compact_history(self, session_id: str) -> list[Item] | None:
        """Write an automatic ``Compaction`` item when history approaches token budget (P2-1).

        Returns the fetched items when no compaction occurred so the caller can reuse them.
        """
        if self.max_history_tokens <= 0:
            return None
        items = _read_items_from_latest_compaction(self.db, session_id)
        if len(items) < 4:
            return items
        total_tokens = 0
        for it in items:
            # O19 P1-3: Code and CodeResult items are never replayed into LLM messages.
            if isinstance(it.data, (Code, CodeResult)):
                continue
            if not isinstance(
                it.data, (Compaction, UserMsg, AssistantMsg, ToolCall, ToolResult)
            ):
                continue
            total_tokens += estimate_tokens(it.text or "")
            if isinstance(it.data, ToolCall):
                total_tokens += estimate_tokens(
                    json.dumps(it.data.args, ensure_ascii=False, default=str)
                )
            elif isinstance(it.data, ToolResult):
                total_tokens += estimate_tokens(it.data.preview)
        threshold = max(64, int(self.max_history_tokens * 0.85))
        if total_tokens < threshold:
            return items

        # Collect run IDs, reported values, and latest user/assistant exchange for continuity.
        run_ids: list[str] = []
        seen_runs: set[str] = set()
        latest_user = ""
        latest_assistant = ""
        compacted_count = 0
        for it in items:
            if isinstance(it.data, Compaction):
                continue
            compacted_count += 1
            if it.run_id and it.run_id not in seen_runs:
                seen_runs.add(it.run_id)
                run_ids.append(it.run_id)
            if isinstance(it.data, UserMsg) and it.text:
                latest_user = _sanitize_utf8(it.text)
            elif isinstance(it.data, AssistantMsg) and it.text:
                latest_assistant = _sanitize_utf8(it.text)
        if compacted_count < 3:
            return items

        keep_run_ids = run_ids[-16:]
        rv_parts: list[str] = []
        with contextlib.suppress(Exception):
            rv_rows = self.db.execute(
                """SELECT rv.name, rv.raw FROM reported_value rv
                   JOIN run r ON r.id = rv.run_id
                   WHERE r.session_id = ?
                   ORDER BY rv.id DESC LIMIT 24""",
                (session_id,),
            ).fetchall()
            seen_rv: set[str] = set()
            for rname, rraw in rv_rows:
                ns = str(rname)
                if ns not in seen_rv:
                    seen_rv.add(ns)
                    rv_parts.append(f"{ns}={rraw}")

        char_cap = max(200, min(self.max_history_tokens * 3, 12_000))
        snippet_cap = max(80, char_cap // 3)
        parts = [f"Compacted {compacted_count} earlier items."]
        if keep_run_ids:
            parts.append("Runs: " + ", ".join(keep_run_ids[-8:]))
        if rv_parts:
            parts.append("Reported values: " + ", ".join(rv_parts[:12]))
        if latest_user:
            parts.append(f"Latest user: {latest_user[:snippet_cap]}")
        if latest_assistant:
            parts.append(f"Latest assistant: {latest_assistant[:snippet_cap]}")
        summary = "\n".join(parts)[:char_cap]
        with contextlib.suppress(DbError):
            build_compaction_item(
                self.db,
                session_id,
                through_seq=items[-1].seq,
                summary=summary,
                keep_run_ids=keep_run_ids,
            )
        return None

    async def cell_host_call(
        self,
        *,
        session_id: str,
        project_id: str,
        turn_id: str | None,
        budget: Budget,
        method: str,
        args: dict[str, Any],
        approval_policy: Literal["ask", "deny_and_report"] = "ask",
        default_model_override: str | None = None,
    ) -> Any:
        """Route ``osd.llm`` / ``osd.tool`` / ``osd.submit`` through the same budget & approvals."""
        budget.check()
        if method == "llm":
            prompt = _sanitize_utf8(str(args.get("prompt", "")))
            raw_max = int(args.get("max_tokens", 1024))
            max_tokens = max(1, min(raw_max, MAX_CELL_LLM_TOKENS))
            req_model = str(args.get("model") or default_model_override or self.default_model)
            schema = args.get("schema")
            if schema is not None and not isinstance(schema, Mapping):
                raise ValueError("osd.llm schema must be a JSON Schema mapping")
            self._check_llm_allowed(project_id, req_model)
            req = LlmRequest(
                model=req_model,
                system="",
                messages=[{"role": "user", "content": prompt}],
                max_output_tokens=max_tokens,
                timeout_s=max(0.1, budget.seconds_left()),
                before_attempt=lambda _pid=project_id, _m=req_model: self._check_llm_allowed(
                    _pid, _m
                ),
            )
            price = self.llm.price(req.model)
            in_est = _estimate_in_tokens(self.llm, req)
            worst_tok = in_est + max_tokens
            worst_usd = _worst_case_cost(
                price,
                in_est,
                max_tokens,
                require_price=_budget_has_spend_cap(budget),
                model=req.model,
            )
            prompt_sha = sha256_bytes(canonical_json(req.messages))
            budget.reserve(worst_usd, worst_tok)
            t0 = time.monotonic()
            t_in = t_out = t_cache = t_cw = 0
            actual_usd = 0
            ev_stop = "end"
            got_end = False
            parts: list[str] = []
            json_result: Any = None
            try:
                if schema is not None:
                    raw_json, ev = await self.llm.json(req, schema)
                    got_end = True
                    ev_stop = ev.stop or "end"
                    t_in, t_out, t_cache, t_cw = _unpack_usage(ev.usage)
                    cost = _actual_cost(price, t_in, t_out, t_cache, t_cw)
                    actual_usd = cost or 0
                    if ev_stop == "schema_failed" or not raw_json:
                        raise ValueError("LLM response failed JSON schema validation")
                    json_result = json.loads(raw_json.decode("utf-8"))
                else:
                    async for ev in self.llm.stream(req):
                        if ev.kind == "text":
                            parts.append(_sanitize_utf8(ev.text))
                        elif ev.kind == "end":
                            got_end = True
                            ev_stop = ev.stop or "end"
                            t_in, t_out, t_cache, t_cw = _unpack_usage(ev.usage)
                            cost = _actual_cost(price, t_in, t_out, t_cache, t_cw)
                            actual_usd = cost or 0
            except Exception as exc:
                if not got_end:
                    ev_stop = f"error:{type(exc).__name__}"
                raise
            finally:
                if not got_end:
                    t_in = in_est
                    t_out = estimate_tokens("".join(parts))
                    actual_usd = _actual_cost(price, t_in, t_out, 0, 0) or 0
                    if ev_stop == "end":
                        ev_stop = "error"
                budget.settle(worst_usd, actual_usd, t_in + t_out + t_cw)
                ms = int((time.monotonic() - t0) * 1000)
                if turn_id is not None and turn_id in self._active:
                    act = self._active[turn_id]
                    act.extra_tokens_in += t_in
                    act.extra_tokens_out += t_out
                    act.extra_tokens_cache += t_cache + t_cw
                    act.extra_cost_uusd += actual_usd
                with contextlib.suppress(DbError):
                    append_item(
                        self.db,
                        session_id,
                        "assistant",
                        LlmCall(
                            provider=self.provider,
                            model=req.model,
                            purpose="chat",
                            prompt_sha256=prompt_sha,
                            ms=ms,
                            stop=ev_stop,
                            tokens_in=t_in,
                            tokens_out=t_out,
                            tokens_cache=t_cache + t_cw,
                            cost_uusd=None if price is None else actual_usd,
                        ),
                        turn_id=turn_id,
                    )
            return json_result if schema is not None else "".join(parts)

        if method in ("tool", "submit"):
            name = (
                str(args.get("name", "compute_submit"))
                if method == "submit"
                else str(args.get("name", method))
            )
            call_args = args.get("args", args) if method == "tool" else args
            if self.classify_approval is not None:
                need = self.classify_approval(name, call_args)
                if need is not None:
                    if approval_policy == "deny_and_report":
                        raise PermissionError(f"approval_required:{need.trigger}:{need.rule}")
                    if self.approvals is None:
                        raise PermissionError(f"approval_required:{need.trigger}:{need.rule}")
                    if self.approvals.requires_approval(
                        project_id=project_id,
                        session_id=session_id,
                        trigger=need.trigger,
                        rule=need.rule,
                        created_by_run=need.created_by_run,
                        job_in_envelope=need.job_in_envelope,
                    ):
                        aid, _ = self.approvals.request(
                            project_id=project_id,
                            session_id=session_id,
                            turn_id=turn_id,
                            trigger=need.trigger,
                            rule=need.rule,
                            summary=_sanitize_utf8(need.summary),
                            action=need.action,
                        )
                        decision, _ = await self._await_human_approval(
                            aid,
                            turn_id=turn_id,
                            auto_run_id=None,
                            trigger=need.trigger,
                            budget=budget,
                        )
                        if decision != "approved":
                            raise PermissionError(f"approval_{decision}:{need.trigger}")
                        self._verify_once_approval(aid, need.action)
            budget.check()
            if self.execute_tool is None:
                raise RuntimeError(f"no tool executor registered for {method}")
            out = await self.execute_tool(name, call_args, max(0.1, budget.seconds_left()))
            if out.status != "ok":
                raise RuntimeError(out.preview or out.status)
            return out.preview

        raise ValueError(f"unsupported cell_host_call method: {method}")

    async def _handle_batch_approvals(
        self,
        *,
        req: TurnRequest,
        project_id: str,
        turn_id: str,
        budget: Budget,
        calls: list[tuple[str, str, dict[str, Any]]],
    ) -> tuple[dict[str, str], dict[str, tuple[str, ToolNeedApproval]]]:
        """Ask for ALL approvals in a batch before starting any tool call (O16 §2.5)."""
        decisions: dict[str, str] = {}
        approved_once: dict[str, tuple[str, ToolNeedApproval]] = {}
        if self.classify_approval is None:
            return decisions, approved_once
        pending: list[tuple[str, str, str, ToolNeedApproval]] = []
        for call_id, name, args in calls:
            if name in ("auto_finish", "auto_ask"):
                continue
            need = self.classify_approval(name, args)
            if need is None:
                continue
            if req.approval_policy == "deny_and_report":
                decisions[call_id] = f"denied:approval_required:{need.trigger}:{need.rule}"
                continue
            if self.approvals is None:
                decisions[call_id] = f"denied:approval_required:{need.trigger}:{need.rule}"
                continue
            if self.approvals.requires_approval(
                project_id=project_id,
                session_id=req.session_id,
                trigger=need.trigger,
                rule=need.rule,
                created_by_run=need.created_by_run,
                job_in_envelope=need.job_in_envelope,
            ):
                aid, _ = self.approvals.request(
                    project_id=project_id,
                    session_id=req.session_id,
                    turn_id=turn_id,
                    trigger=need.trigger,
                    rule=need.rule,
                    summary=_sanitize_utf8(need.summary),
                    action=need.action,
                )
                pending.append((call_id, aid, name, need))
        for call_id, aid, _, need in pending:
            if self.approval_waiter is None:
                decisions[call_id] = f"denied:no_waiter:{need.trigger}"
                continue
            decision, _ = await self._await_human_approval(
                aid,
                turn_id=turn_id,
                auto_run_id=req.auto_run_id,
                trigger=need.trigger,
                budget=budget,
            )
            if decision != "approved":
                decisions[call_id] = f"denied:{decision}:{need.trigger}"
            else:
                approved_once[call_id] = (aid, need)
        return decisions, approved_once

    async def run_turn(self, req: TurnRequest, budget: Budget) -> TurnOutcome:
        """Execute one turn under ``budget`` with strict 1:1 tool pairing & clean cancel."""
        preloaded_items = self._maybe_compact_history(req.session_id)
        turn_id = f"t_{uuid.uuid4().hex[:16]}"
        model = req.model or self.default_model
        project_id = self._create_turn_row(req, turn_id, model)

        active = _ActiveTurn(turn_id, req.session_id)
        active.task = asyncio.current_task()
        self._active[turn_id] = active

        messages = _build_history_messages(
            self.db,
            req.session_id,
            turn_id,
            req.prompt,
            max_history_tokens=self.max_history_tokens,
            preloaded_items=preloaded_items,
        )
        effective_system = (
            _sanitize_utf8(req.system) if req.system.strip() else DEFAULT_SYSTEM_PROMPT
        )
        tool_list = [
            spec
            for name, spec in self.tool_specs.items()
            if name not in ("auto_finish", "auto_ask") or name in req.extra_tools
        ]
        pending_calls: dict[str, str] = {}
        evidence: set[str] = set()
        errors: list[str] = []
        run_ids: list[str] = []
        artifact_ids: list[str] = []
        all_text: list[str] = []
        unsaved_text: list[str] = []
        finish_result: Finish | None = None
        final_status: Literal["done", "failed", "cancelled", "interrupted"] = "done"
        stop_reason: str | None = None
        total_in = total_out = total_cache = total_cost = 0
        last_ev_stop: str = "end"
        trunc_recoveries = 0
        propagate_cancel: asyncio.CancelledError | None = None

        try:
            for _round in range(self.max_rounds):
                if active.cancel_requested:
                    final_status = "cancelled"
                    stop_reason = active.cancel_reason
                    break
                budget.check()
                self._check_llm_allowed(project_id, model)

                remaining_s = max(0.05, budget.seconds_left())
                eff_effort, eff_thinking, eff_speed = self._resolve_llm_options(req)
                llm_req = LlmRequest(
                    model=model,
                    system=effective_system,
                    messages=messages,
                    max_output_tokens=req.max_output_tokens,
                    tools=tool_list,
                    effort=eff_effort,
                    thinking=eff_thinking,
                    speed=eff_speed,
                    timeout_s=remaining_s,
                    before_attempt=lambda _pid=project_id, _m=model: self._check_llm_allowed(
                        _pid, _m
                    ),
                )
                price = self.llm.price(model)
                in_est = _estimate_in_tokens(self.llm, llm_req)
                worst_tokens = in_est + llm_req.max_output_tokens
                worst_uusd = _worst_case_cost(
                    price,
                    in_est,
                    llm_req.max_output_tokens,
                    require_price=_budget_has_spend_cap(budget),
                    model=model,
                )
                prompt_sha = sha256_bytes(canonical_json(messages))

                budget.reserve(worst_uusd, worst_tokens)
                t0 = time.monotonic()
                t_in = t_out = t_cache = t_cw = 0
                actual_uusd = 0
                ev_stop = "end"
                got_end = False
                stream_err_stop: str | None = None
                tool_parse_err: str | None = None
                round_text: list[str] = []
                stream_out_parts: list[str] = []
                round_calls: list[tuple[str, str, dict[str, Any]]] = []
                round_raw_entries: list[tuple[str, Any]] = []
                llm_blob_sha: str | None = None
                try:
                    async with asyncio.timeout(remaining_s) as llm_cm:
                        async for ev in self.llm.stream(llm_req):
                            if active.cancel_requested:
                                raise asyncio.CancelledError(active.cancel_reason)
                            if ev.kind == "thinking":
                                if ev.text:
                                    stream_out_parts.append(_sanitize_utf8(ev.text))
                                if ev.raw is not None:
                                    blk = _decode_raw_block(ev.raw)
                                    if blk is not None:
                                        round_raw_entries.append(("raw", blk))
                            elif ev.kind == "text":
                                clean_chunk = _sanitize_utf8(ev.text)
                                round_text.append(clean_chunk)
                                stream_out_parts.append(clean_chunk)
                                all_text.append(clean_chunk)
                                unsaved_text.append(clean_chunk)
                                if ev.raw is not None:
                                    blk = _decode_raw_block(ev.raw)
                                    if blk is not None:
                                        round_raw_entries.append(("raw", blk))
                                    else:
                                        round_raw_entries.append(("text", clean_chunk))
                                else:
                                    round_raw_entries.append(("text", clean_chunk))
                                if self.control is not None:
                                    self.control.live(req.session_id, turn_id, clean_chunk)
                            elif ev.kind == "tool_call" and ev.tool is not None:
                                cid = _sanitize_utf8(
                                    str(ev.tool.get("id") or f"call_{uuid.uuid4().hex[:12]}")
                                )
                                name = _sanitize_utf8(str(ev.tool.get("name", "")))
                                args = _sanitize_value(dict(ev.tool.get("args") or {}))
                                round_calls.append((cid, name, args))
                                if ev.raw is not None:
                                    blk = _decode_raw_block(ev.raw)
                                    if blk is not None:
                                        round_raw_entries.append(("raw", blk))
                                    else:
                                        round_raw_entries.append(("tool_call", (cid, name, args)))
                                else:
                                    round_raw_entries.append(("tool_call", (cid, name, args)))
                            elif ev.kind == "end":
                                got_end = True
                                t_in, t_out, t_cache, t_cw = _unpack_usage(ev.usage)
                                ev_stop = ev.stop or "end"
                                cost = _actual_cost(price, t_in, t_out, t_cache, t_cw)
                                actual_uusd = cost or 0
                except TimeoutError as exc:
                    if llm_cm.expired():
                        stream_err_stop = "budget_time"
                        raise Stop("budget_time") from exc
                    stream_err_stop = f"error:{type(exc).__name__}"
                    raise
                except asyncio.CancelledError:
                    stream_err_stop = "cancelled"
                    raise
                except Stop as exc:
                    stream_err_stop = str(exc)
                    raise
                except Exception as exc:
                    if (
                        _is_tool_parse_truncation_error(exc)
                        and trunc_recoveries < 2
                        and _round + 1 < self.max_rounds
                    ):
                        stream_err_stop = "truncated"
                        tool_parse_err = _sanitize_utf8(str(exc))
                    else:
                        stream_err_stop = f"error:{type(exc).__name__}"
                        raise
                finally:
                    if not got_end:
                        streamed_str = "".join(stream_out_parts)
                        if round_calls:
                            streamed_str += canonical_json(
                                _format_tool_calls(round_calls)
                            ).decode("utf-8")
                        t_in = in_est
                        t_out = estimate_tokens(streamed_str) if streamed_str else 0
                        t_cache = 0
                        t_cw = 0
                        actual_uusd = _actual_cost(price, t_in, t_out, 0, 0) or 0
                        ev_stop = stream_err_stop or "error"
                    budget.settle(worst_uusd, actual_uusd, t_in + t_out + t_cw)
                    ms = int((time.monotonic() - t0) * 1000)
                    total_in += t_in
                    total_out += t_out
                    total_cache += t_cache + t_cw
                    total_cost += actual_uusd
                    assistant_msg_round, raw_blocks_only = _build_assistant_round_message(
                        round_text, round_calls, round_raw_entries
                    )
                    inline_raw_bytes: bytes | None = None
                    with contextlib.suppress(Exception):
                        inline_raw_bytes, llm_blob_sha = self._prepare_raw_blocks_blob(
                            raw_blocks_only
                        )
                    with contextlib.suppress(DbError):
                        with tx(self.db):
                            if inline_raw_bytes is not None:
                                with contextlib.suppress(Exception):
                                    llm_blob_sha = put_blob(
                                        self.db,
                                        inline_raw_bytes,
                                        blob_dir=self.blob_dir,
                                    )
                            append_item(
                                self.db,
                                req.session_id,
                                "assistant",
                                LlmCall(
                                    provider=self.provider,
                                    model=model,
                                    purpose=(
                                        "auto"
                                        if req.origin == "auto"
                                        else ("subagent" if req.origin == "subagent" else "chat")
                                    ),
                                    prompt_sha256=prompt_sha,
                                    ms=ms,
                                    stop=ev_stop,
                                    tokens_in=t_in,
                                    tokens_out=t_out,
                                    tokens_cache=t_cache + t_cw,
                                    cost_uusd=None if price is None else actual_uusd,
                                ),
                                turn_id=turn_id,
                                blob_sha256=llm_blob_sha,
                            )

                last_ev_stop = ev_stop

                # N-P1-10: Recover from truncated / malformed tool-call JSON at output limit.
                if tool_parse_err is not None:
                    trunc_recoveries += 1
                    errors.append(error_signature("tool_call_truncated", tool_parse_err))
                    unsaved_text.clear()
                    with contextlib.suppress(DbError):
                        append_item(
                            self.db,
                            req.session_id,
                            "system",
                            Note(
                                code="tool_call_truncated",
                                args={"error": tool_parse_err[:300]},
                            ),
                            turn_id=turn_id,
                        )
                    recovery_msg = (
                        "Tool call error: your previous tool call arguments were cut off or "
                        f"malformed JSON ({tool_parse_err[:240]}). "
                        "Retry with smaller or chunked arguments."
                    )
                    if round_calls:
                        with tx(self.db):
                            for cid, name, args in round_calls:
                                append_item(
                                    self.db,
                                    req.session_id,
                                    "assistant",
                                    ToolCall(call_id=cid, name=name, args=args),
                                    turn_id=turn_id,
                                )
                                append_item(
                                    self.db,
                                    req.session_id,
                                    "system",
                                    ToolResult(
                                        call_id=cid, status="error", preview=recovery_msg
                                    ),
                                    turn_id=turn_id,
                                )
                        messages.append(assistant_msg_round)
                        for cid, name, _ in round_calls:
                            messages.append(
                                {
                                    "role": "tool",
                                    "call_id": cid,
                                    "name": name,
                                    "content": recovery_msg,
                                }
                            )
                    else:
                        if round_text:
                            messages.append(
                                {"role": "assistant", "content": _sanitize_utf8("".join(round_text))}
                            )
                        messages.append({"role": "user", "content": recovery_msg})
                    continue

                if ev_stop in ("refusal", "schema_failed"):
                    final_status = "failed"
                    stop_reason = ev_stop
                    break

                if not round_calls:
                    text = _sanitize_utf8("".join(round_text))
                    rendered_text, bindings = self._render_assistant_text(
                        req.session_id, text
                    )
                    if rendered_text != text:
                        # Keep final_text aligned with rendered assistant output.
                        all_text[-len(round_text) :] = [rendered_text]
                    append_item(
                        self.db,
                        req.session_id,
                        "assistant",
                        AssistantMsg(
                            bindings=bindings,
                            partial=(ev_stop in ("length", "truncated")),
                        ),
                        turn_id=turn_id,
                        text=rendered_text,
                    )
                    unsaved_text.clear()
                    if active.steer_queue:
                        steered = active.steer_queue[:]
                        active.steer_queue.clear()
                        messages.append(assistant_msg_round)
                        for s_text in steered:
                            clean_s = _sanitize_utf8(s_text)
                            append_item(
                                self.db,
                                req.session_id,
                                "user",
                                UserMsg(),
                                turn_id=turn_id,
                                text=clean_s,
                            )
                            messages.append({"role": "user", "content": clean_s})
                        continue
                    final_status = "done"
                    stop_reason = ev_stop
                    break

                # N-P1-10: Do not execute tool calls cut off at output limit (stop=length/truncated).
                if ev_stop in ("length", "truncated") and trunc_recoveries < 2 and _round + 1 < self.max_rounds:
                    trunc_recoveries += 1
                    cut_msg = (
                        f"Tool call error: response reached output limit (stop={ev_stop}); "
                        "tool call arguments may be truncated and were not executed. "
                        "Retry with smaller or chunked arguments."
                    )
                    unsaved_text.clear()
                    tool_msgs_cut: list[dict[str, Any]] = []
                    with tx(self.db):
                        for cid, name, args in round_calls:
                            append_item(
                                self.db,
                                req.session_id,
                                "assistant",
                                ToolCall(call_id=cid, name=name, args=args),
                                turn_id=turn_id,
                            )
                            append_item(
                                self.db,
                                req.session_id,
                                "system",
                                ToolResult(call_id=cid, status="error", preview=cut_msg),
                                turn_id=turn_id,
                            )
                    for cid, name, _args in round_calls:
                        errors.append(error_signature(name, cut_msg))
                        tool_msgs_cut.append(
                            {
                                "role": "tool",
                                "call_id": cid,
                                "name": name,
                                "content": cut_msg,
                            }
                        )
                    messages.append(assistant_msg_round)
                    messages.extend(tool_msgs_cut)
                    continue

                # Persist pre-tool assistant text before recording tool calls (O17a P2).
                pre_tool_text = _sanitize_utf8("".join(round_text))
                if pre_tool_text:
                    rendered_pre, pre_bindings = self._render_assistant_text(
                        req.session_id, pre_tool_text
                    )
                    if rendered_pre != pre_tool_text and round_text:
                        all_text[-len(round_text) :] = [rendered_pre]
                    append_item(
                        self.db,
                        req.session_id,
                        "assistant",
                        AssistantMsg(
                            bindings=pre_bindings,
                            partial=(ev_stop in ("length", "truncated")),
                        ),
                        turn_id=turn_id,
                        text=rendered_pre,
                    )
                    unsaved_text.clear()

                # Record every tool call first so pairing is exact even if interrupted.
                with tx(self.db):
                    for cid, name, args in round_calls:
                        append_item(
                            self.db,
                            req.session_id,
                            "assistant",
                            ToolCall(call_id=cid, name=name, args=args),
                            turn_id=turn_id,
                        )
                for cid, name, _args in round_calls:
                    pending_calls[cid] = name

                # Ask for ALL batch approvals before executing any tool call.
                denied_map, approved_once = await self._handle_batch_approvals(
                    req=req,
                    project_id=project_id,
                    turn_id=turn_id,
                    budget=budget,
                    calls=round_calls,
                )

                tool_msgs: list[dict[str, Any]] = []
                for cid, name, args in round_calls:
                    if active.cancel_requested:
                        raise asyncio.CancelledError(active.cancel_reason)
                    if cid in denied_map:
                        msg = _sanitize_utf8(denied_map[cid])
                        append_item(
                            self.db,
                            req.session_id,
                            "system",
                            ToolResult(call_id=cid, status="denied", preview=msg),
                            turn_id=turn_id,
                        )
                        pending_calls.pop(cid, None)
                        errors.append(error_signature(name, msg))
                        tool_msgs.append(
                            {"role": "tool", "call_id": cid, "name": name, "content": msg}
                        )
                        continue

                    if name == "auto_finish" and "auto_finish" in req.extra_tools:
                        met = bool(args.get("met", False))
                        summary = _sanitize_utf8(str(args.get("summary", "")))
                        findings = (
                            await self.review_fn(summary) if self.review_fn is not None else []
                        )
                        key = req.auto_run_id or turn_id
                        attempts = self._finish_attempts.get(key, 0) + 1
                        self._finish_attempts[key] = attempts
                        self._finish_attempts.move_to_end(key)
                        while len(self._finish_attempts) > 1024:
                            self._finish_attempts.popitem(last=False)
                        if findings and attempts < 3:
                            msg = _sanitize_utf8(
                                "Open review findings: " + "; ".join(findings[:5])
                            )
                            append_item(
                                self.db,
                                req.session_id,
                                "system",
                                ToolResult(call_id=cid, status="error", preview=msg),
                                turn_id=turn_id,
                            )
                            pending_calls.pop(cid, None)
                            errors.append(error_signature(name, msg))
                            tool_msgs.append(
                                {"role": "tool", "call_id": cid, "name": name, "content": msg}
                            )
                            continue
                        finish_result = Finish(
                            met=met, summary=summary, open_findings=len(findings)
                        )
                        append_item(
                            self.db,
                            req.session_id,
                            "system",
                            ToolResult(call_id=cid, status="ok", preview=summary[:500]),
                            turn_id=turn_id,
                        )
                        pending_calls.pop(cid, None)
                        errors.append("")
                        if summary:
                            all_text.append(summary)
                            unsaved_text.append(summary)
                        break

                    if name == "auto_ask" and "auto_ask" in req.extra_tools:
                        question = _sanitize_utf8(str(args.get("question", "")))
                        options = _sanitize_value(list(args.get("options", ())))
                        if req.approval_policy == "deny_and_report" or self.approvals is None:
                            msg = f"denied:question:{question}"
                            append_item(
                                self.db,
                                req.session_id,
                                "system",
                                ToolResult(call_id=cid, status="denied", preview=msg),
                                turn_id=turn_id,
                            )
                            pending_calls.pop(cid, None)
                            errors.append(error_signature(name, msg))
                            tool_msgs.append(
                                {"role": "tool", "call_id": cid, "name": name, "content": msg}
                            )
                            continue
                        aid, _ = self.approvals.request(
                            project_id=project_id,
                            session_id=req.session_id,
                            turn_id=turn_id,
                            trigger="question",
                            rule="question:auto_ask",
                            summary=question,
                            action={"question": question, "options": options},
                        )
                        decision, answer = (
                            await self._await_human_approval(
                                aid,
                                turn_id=turn_id,
                                auto_run_id=req.auto_run_id,
                                trigger="question",
                                budget=budget,
                            )
                            if self.approval_waiter is not None
                            else ("expired", None)
                        )
                        if decision == "approved" and answer is None:
                            arow = self.db.execute(
                                "SELECT answer FROM approval WHERE id = ?", (aid,)
                            ).fetchone()
                            if arow is not None and arow[0] is not None:
                                answer = str(arow[0])
                        status_tr: Literal["ok", "denied"] = (
                            "ok" if decision == "approved" else "denied"
                        )
                        content = _sanitize_utf8(
                            answer if (decision == "approved" and answer is not None) else decision
                        )
                        append_item(
                            self.db,
                            req.session_id,
                            "system",
                            ToolResult(call_id=cid, status=status_tr, preview=content),
                            turn_id=turn_id,
                        )
                        pending_calls.pop(cid, None)
                        errors.append("" if status_tr == "ok" else error_signature(name, decision))
                        tool_msgs.append(
                            {"role": "tool", "call_id": cid, "name": name, "content": content}
                        )
                        continue

                    budget.check()
                    timeout_s = max(0.05, budget.seconds_left())
                    if self.execute_tool is None:
                        out = ToolOutcome(
                            status="error",
                            preview=f"unknown tool: {name}",
                            error_name="UnknownTool",
                        )
                    else:
                        try:
                            if cid in approved_once:
                                aid_once, need_once = approved_once[cid]
                                live_need = (
                                    self.classify_approval(name, args)
                                    if self.classify_approval is not None
                                    else None
                                )
                                action_now = (
                                    live_need.action
                                    if live_need is not None
                                    else need_once.action
                                )
                                self._verify_once_approval(aid_once, action_now)
                            async with asyncio.timeout(timeout_s) as tool_cm:
                                out = await self.execute_tool(name, args, timeout_s)
                        except asyncio.CancelledError:
                            if name == "subagent" and self.on_cancel_subagents is not None:
                                with contextlib.suppress(Exception):
                                    self.on_cancel_subagents(req.session_id)
                            raise
                        except TimeoutError as exc:
                            if tool_cm.expired():
                                raise Stop("budget_time") from exc
                            out = ToolOutcome(
                                status="error",
                                preview=_sanitize_utf8(f"{type(exc).__name__}: {exc}"),
                                error_name=type(exc).__name__,
                            )
                        except ActionChangedError as exc:
                            out = ToolOutcome(
                                status="denied",
                                preview=_sanitize_utf8(exc.message),
                                error_name="action_changed",
                            )
                        except ApprovalError as exc:
                            out = ToolOutcome(
                                status="denied",
                                preview=_sanitize_utf8(exc.message),
                                error_name=exc.code,
                            )
                        except Stop:
                            raise
                        except Exception as exc:
                            out = ToolOutcome(
                                status="error",
                                preview=_sanitize_utf8(f"{type(exc).__name__}: {exc}"),
                                error_name=type(exc).__name__,
                            )
                    if active.cancel_requested:
                        raise asyncio.CancelledError(active.cancel_reason)
                    clean_preview = _sanitize_utf8(out.preview)
                    clean_sources = [_sanitize_utf8(s) for s in out.sources]
                    append_item(
                        self.db,
                        req.session_id,
                        "system",
                        ToolResult(
                            call_id=cid,
                            status=out.status,
                            preview=clean_preview,
                            sources=clean_sources,
                        ),
                        turn_id=turn_id,
                        run_id=out.run_id,
                    )
                    pending_calls.pop(cid, None)
                    if out.run_id:
                        run_ids.append(out.run_id)
                    if out.artifact_id:
                        artifact_ids.append(out.artifact_id)
                    evidence |= out.evidence
                    evidence.update(clean_sources)
                    if out.status == "ok":
                        errors.append("")
                        if clean_preview:
                            evidence.add(f"tool:{sha256_text(clean_preview)[:16]}")
                    else:
                        errors.append(
                            error_signature(
                                out.error_name or name, clean_preview or out.status
                            )
                        )
                    tool_msgs.append(
                        {
                            "role": "tool",
                            "call_id": cid,
                            "name": name,
                            "content": clean_preview,
                        }
                    )

                if finish_result is not None:
                    final_status = "done"
                    stop_reason = "auto_finish"
                    break

                # Append assistant message (with tool_calls / raw blocks) BEFORE tool results (O17a P0 #1).
                messages.append(assistant_msg_round)
                messages.extend(tool_msgs)

                # Drain steering after all tool results so tool batches remain contiguous.
                if active.steer_queue:
                    steered = active.steer_queue[:]
                    active.steer_queue.clear()
                    for s_text in steered:
                        clean_s = _sanitize_utf8(s_text)
                        append_item(
                            self.db,
                            req.session_id,
                            "user",
                            UserMsg(),
                            turn_id=turn_id,
                            text=clean_s,
                        )
                        messages.append({"role": "user", "content": clean_s})
            else:
                final_status = "failed"
                stop_reason = "max_rounds"

        except UnknownModelPriceError:
            final_status = "failed"
            stop_reason = "unknown_model_price"
        except RestrictedProjectError as exc:
            final_status = "failed"
            stop_reason = "restricted_project"
            with contextlib.suppress(DbError):
                append_item(
                    self.db,
                    req.session_id,
                    "system",
                    Note(
                        code="restricted_project",
                        args={
                            "model": model,
                            "project_id": project_id,
                            "error": str(exc),
                        },
                    ),
                    turn_id=turn_id,
                )
        except Stop as exc:
            final_status = "interrupted"
            stop_reason = str(exc)
        except asyncio.CancelledError as exc:
            final_status = "cancelled"
            stop_reason = active.cancel_reason
            if self.on_cancel_subagents is not None:
                with contextlib.suppress(Exception):
                    self.on_cancel_subagents(req.session_id)
            if req.origin == "subagent" and not active.cancel_requested:
                propagate_cancel = exc
        except CredentialStoreError as exc:
            final_status = "failed"
            raw_msg = _sanitize_utf8(str(exc)).strip()
            low = raw_msg.lower()
            if "permission" in low or "0600" in low or "0700" in low:
                hint = (
                    f"{raw_msg}. Run 'chmod 600 credentials.json' "
                    "(and 'chmod 700' on its parent directory) to fix."
                )
            else:
                hint = raw_msg or "Ensure credentials.json is a regular file with 0600 permissions."
            stop_reason = f"credential_store_error:{hint}"
            errors.append(stop_reason)
            with contextlib.suppress(DbError):
                append_item(
                    self.db,
                    req.session_id,
                    "system",
                    Note(
                        code="credential_store_error",
                        args={
                            "model": model,
                            "project_id": project_id,
                            "error": hint,
                        },
                    ),
                    turn_id=turn_id,
                )
        except Exception as exc:
            final_status = "failed"
            stop_reason = f"internal_error:{type(exc).__name__}"
        finally:
            self._active.pop(turn_id, None)
            try:
                try:
                    if pending_calls:
                        errors.extend(
                            self._flush_pending_calls(
                                req.session_id,
                                turn_id,
                                pending_calls,
                                stop_reason or final_status,
                            )
                        )
                    if unsaved_text:
                        raw_unsaved = _sanitize_utf8("".join(unsaved_text))
                        rendered_unsaved, unsaved_bindings = self._render_assistant_text(
                            req.session_id, raw_unsaved
                        )
                        append_item(
                            self.db,
                            req.session_id,
                            "assistant",
                            AssistantMsg(
                                bindings=unsaved_bindings,
                                partial=(
                                    final_status != "done"
                                    or last_ev_stop in ("length", "truncated")
                                ),
                            ),
                            turn_id=turn_id,
                            text=rendered_unsaved,
                        )
                        unsaved_text.clear()
                except Exception:
                    if final_status == "done":
                        final_status = "failed"
                        stop_reason = stop_reason or "persist_error"
            finally:
                with contextlib.suppress(Exception):
                    self._finish_turn_row(
                        session_id=req.session_id,
                        turn_id=turn_id,
                        status=final_status,
                        stop_reason=stop_reason,
                        tokens_in=total_in + active.extra_tokens_in,
                        tokens_out=total_out + active.extra_tokens_out,
                        tokens_cache=total_cache + active.extra_tokens_cache,
                        cost_uusd=total_cost + active.extra_cost_uusd,
                    )

        if propagate_cancel is not None:
            raise propagate_cancel

        final_text = _sanitize_utf8("".join(all_text))
        unverified = (
            self.unverified_fn(final_text)
            if self.unverified_fn is not None and final_text
            else ()
        )
        return TurnOutcome(
            turn_id=turn_id,
            status=final_status,
            stop_reason=stop_reason,
            evidence=frozenset(evidence),
            errors=tuple(errors),
            unverified=unverified,
            finish=finish_result,
            text=final_text,
            run_ids=tuple(run_ids),
            artifact_ids=tuple(artifact_ids),
        )
