"""openscidesk/runtime/llm/_cache.py - Anthropic prompt cache control helpers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

ANTHROPIC_CACHE_5M: dict[str, str] = {"type": "ephemeral"}
ANTHROPIC_CACHE_1H: dict[str, str] = {"type": "ephemeral", "ttl": "1h"}
ANTHROPIC_EXTENDED_CACHE_BETA = "extended-cache-ttl-2025-04-11"
_ANTHROPIC_CACHEABLE_BLOCK_TYPES = frozenset(
    {"text", "tool_use", "tool_result", "image", "document"}
)


def mark_anthropic_message_cache_breakpoints(
    messages: list[dict[str, Any]],
    cache_ctrl: Mapping[str, str],
    max_breakpoints: int,
) -> None:
    """Place up to `max_breakpoints` rolling cache markers on non-thinking blocks."""
    if max_breakpoints <= 0 or not messages:
        return

    def _find_last_cacheable(start_idx: int) -> tuple[int, dict[str, Any]] | None:
        for msg_idx in range(start_idx, -1, -1):
            content = messages[msg_idx].get("content")
            if not isinstance(content, list):
                continue
            for blk in reversed(content):
                if (
                    isinstance(blk, dict)
                    and blk.get("type") in _ANTHROPIC_CACHEABLE_BLOCK_TYPES
                ):
                    return msg_idx, blk
        return None

    last = _find_last_cacheable(len(messages) - 1)
    if last is None:
        return
    last_msg_idx, last_blk = last
    last_blk["cache_control"] = dict(cache_ctrl)

    if max_breakpoints >= 2 and last_msg_idx >= 2:
        prev = _find_last_cacheable(last_msg_idx - 2)
        if prev is not None and prev[1] is not last_blk:
            prev[1]["cache_control"] = dict(cache_ctrl)


def merge_anthropic_beta_header(
    extra_headers: Mapping[str, str] | None, *, cache_ttl: str
) -> dict[str, str]:
    """Copy headers and append extended-cache-ttl beta only when cache_ttl == '1h'."""
    merged = dict(extra_headers) if extra_headers else {}
    if cache_ttl != "1h":
        return merged
    beta_key = next((k for k in merged if k.lower() == "anthropic-beta"), None)
    existing = merged.pop(beta_key, "") if beta_key is not None else ""
    parts = [p.strip() for p in existing.split(",") if p.strip()]
    if ANTHROPIC_EXTENDED_CACHE_BETA not in parts:
        parts.append(ANTHROPIC_EXTENDED_CACHE_BETA)
    merged["anthropic-beta"] = ",".join(parts)
    return merged
