"""Anthropic Messages provider adapter."""

from __future__ import annotations

import json
import os
import re
from typing import Any

from ..messages import _anthropic_messages
from ..models import LLMError, TransportError, status_is_retryable
from ..tooling import _apply_anthropic_tools, _assistant_message, _normalized_tool_call
from ..transport import apply_opencode_headers, bind_call_context, streaming_refused
from ..usage import RawUsage

_ANTHROPIC_VERSION = "2023-06-01"
_EPHEMERAL_CACHE = {"type": "ephemeral"}
_PROMPT_CACHE_MIN_SYSTEM_CHARS = 2048
_UNCACHEABLE_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})


def _anthropic_prompt_cache_enabled() -> bool:
    return os.environ.get("OPENAI4S_ANTHROPIC_PROMPT_CACHE", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _apply_anthropic_prompt_cache(payload: dict[str, Any]) -> bool:
    """Attach up to 3 ephemeral cache breakpoints without mutating caller objects."""
    if not _anthropic_prompt_cache_enabled():
        return False
    system_val = payload.get("system")
    system_len = len(system_val) if isinstance(system_val, str) else 0
    tools = payload.get("tools")
    tool_count = len(tools) if isinstance(tools, list) else 0
    conv = payload.get("messages")
    conv_len = len(conv) if isinstance(conv, list) else 0
    if (
        system_len < _PROMPT_CACHE_MIN_SYSTEM_CHARS
        and tool_count < 2
    ):
        conv_chars = sum(
            len(json.dumps(m.get("content", ""), ensure_ascii=False))
            for m in (conv if isinstance(conv, list) else ())
            if isinstance(m, dict)
        )
        if conv_len < 3 or conv_chars < _PROMPT_CACHE_MIN_SYSTEM_CHARS:
            return False

    applied = False
    if isinstance(tools, list) and tools and (
        tool_count >= 2 or system_len >= _PROMPT_CACHE_MIN_SYSTEM_CHARS
    ):
        tools_copy = list(tools)
        tools_copy[-1] = {**tools_copy[-1], "cache_control": dict(_EPHEMERAL_CACHE)}
        payload["tools"] = tools_copy
        applied = True

    if isinstance(system_val, str) and system_len >= _PROMPT_CACHE_MIN_SYSTEM_CHARS:
        payload["system"] = [
            {
                "type": "text",
                "text": system_val,
                "cache_control": dict(_EPHEMERAL_CACHE),
            }
        ]
        applied = True

    if isinstance(conv, list) and conv_len >= 3:
        for idx in range(conv_len - 1, -1, -1):
            msg = conv[idx]
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, str) and content:
                conv_copy = list(conv)
                conv_copy[idx] = {
                    **msg,
                    "content": [
                        {
                            "type": "text",
                            "text": content,
                            "cache_control": dict(_EPHEMERAL_CACHE),
                        }
                    ],
                }
                payload["messages"] = conv_copy
                applied = True
                break
            if isinstance(content, list):
                target_b = None
                for b_idx in range(len(content) - 1, -1, -1):
                    blk = content[b_idx]
                    if (
                        isinstance(blk, dict)
                        and blk.get("type") not in _UNCACHEABLE_BLOCK_TYPES
                    ):
                        target_b = b_idx
                        break
                if target_b is not None:
                    content_copy = list(content)
                    content_copy[target_b] = {
                        **content_copy[target_b],
                        "cache_control": dict(_EPHEMERAL_CACHE),
                    }
                    conv_copy = list(conv)
                    conv_copy[idx] = {**msg, "content": content_copy}
                    payload["messages"] = conv_copy
                    applied = True
                    break
    return applied


def _strip_anthropic_prompt_cache(payload: dict[str, Any]) -> None:
    """Remove all ``cache_control`` markers added by ``_apply_anthropic_prompt_cache``."""
    tools = payload.get("tools")
    if isinstance(tools, list):
        payload["tools"] = [
            {k: v for k, v in item.items() if k != "cache_control"}
            if isinstance(item, dict)
            else item
            for item in tools
        ]
    system_val = payload.get("system")
    if (
        isinstance(system_val, list)
        and len(system_val) == 1
        and isinstance(system_val[0], dict)
        and system_val[0].get("type") == "text"
        and "cache_control" in system_val[0]
    ):
        payload["system"] = system_val[0].get("text", "")
    elif isinstance(system_val, list):
        payload["system"] = [
            {k: v for k, v in blk.items() if k != "cache_control"}
            if isinstance(blk, dict)
            else blk
            for blk in system_val
        ]
    conv = payload.get("messages")
    if isinstance(conv, list):
        new_conv = []
        for msg in conv:
            if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                new_content = [
                    {k: v for k, v in blk.items() if k != "cache_control"}
                    if isinstance(blk, dict)
                    else blk
                    for blk in msg["content"]
                ]
                if (
                    len(new_content) == 1
                    and isinstance(new_content[0], dict)
                    and new_content[0].get("type") == "text"
                    and set(new_content[0]) == {"type", "text"}
                ):
                    new_conv.append({**msg, "content": new_content[0]["text"]})
                else:
                    new_conv.append({**msg, "content": new_content})
            else:
                new_conv.append(msg)
        payload["messages"] = new_conv


def _cache_control_refused(exc: TransportError) -> bool:
    if exc.status != 400 or exc.output_committed:
        return False
    detail = f"{getattr(exc, 'body', '') or ''} {exc}".lower()
    return "cache_control" in detail


def _thinking_binding_refused(exc: TransportError) -> bool:
    if exc.status != 400 or exc.output_committed:
        return False
    detail = f"{getattr(exc, 'body', '') or ''} {exc}".lower()
    return "bound to a different conversation" in detail


def _strip_anthropic_thinking_blocks(payload: dict[str, Any]) -> bool:
    """Drop replayed thinking blocks from assistant turns without mutating caller lists."""
    conv = payload.get("messages")
    if not isinstance(conv, list):
        return False
    changed = False
    new_conv: list[dict[str, Any]] = []
    for msg in conv:
        if (
            isinstance(msg, dict)
            and msg.get("role") == "assistant"
            and isinstance(msg.get("content"), list)
        ):
            filtered = [
                blk
                for blk in msg["content"]
                if not (
                    isinstance(blk, dict)
                    and blk.get("type") in _UNCACHEABLE_BLOCK_TYPES
                )
            ]
            if len(filtered) != len(msg["content"]):
                changed = True
                if filtered:
                    new_conv.append({**msg, "content": filtered})
                continue
        new_conv.append(msg)
    if changed:
        payload["messages"] = new_conv
    return changed


def _chat_anthropic(
    messages,
    cfg,
    base,
    model,
    max_tokens,
    temperature,
    stop,
    on_delta=None,
    on_reasoning=None,
    *,
    tools=None,
    tool_choice=None,
    parallel_tool_calls=None,
    post_json,
    post_sse,
) -> dict:
    trimmed = base.rstrip("/")
    url = f"{trimmed}/messages" if trimmed.endswith("/v1") else f"{trimmed}/v1/messages"
    # Anthropic takes a top-level `system` string, not a system message.
    system_txt, conv = _anthropic_messages(messages)
    payload: dict[str, Any] = {
        "model": model,
        "messages": conv,
        "max_tokens": max_tokens or cfg.max_tokens,
    }
    if not _sampling_removed(model):
        payload["temperature"] = cfg.temperature if temperature is None else temperature
    if system_txt:
        payload["system"] = system_txt
    if stop:
        payload["stop_sequences"] = stop
    _apply_anthropic_tools(payload, tools or [], tool_choice, parallel_tool_calls)
    cache_applied = _apply_anthropic_prompt_cache(payload)
    headers = {
        "Content-Type": "application/json",
        "x-api-key": cfg.api_key,
        "anthropic-version": _ANTHROPIC_VERSION,
    }
    apply_opencode_headers(base, headers, cfg)
    want_stream = on_delta is not None and os.environ.get(
        "OPENAI4S_LLM_STREAM", "1"
    ) not in ("0", "false", "no", "off")
    thinking_stripped = False
    retried_stream = False
    if want_stream:
        while True:
            try:
                stream_post = (
                    bind_call_context(post_sse, max_attempts=1)
                    if retried_stream
                    else post_sse
                )
                return _chat_anthropic_stream(
                    url,
                    dict(payload),
                    headers,
                    cfg,
                    on_delta,
                    on_reasoning=on_reasoning,
                    post_sse=stream_post,
                )
            except TransportError as exc:
                if cache_applied and _cache_control_refused(exc):
                    _strip_anthropic_prompt_cache(payload)
                    cache_applied = False
                    retried_stream = True
                    continue
                if not thinking_stripped and _thinking_binding_refused(exc):
                    if _strip_anthropic_thinking_blocks(payload):
                        thinking_stripped = True
                        retried_stream = True
                        continue
                raise
            except _StreamStartError:
                post_json = bind_call_context(post_json, max_attempts=1)
                break
    while True:
        try:
            body = post_json(url, payload, headers, cfg.timeout_s)
            break
        except TransportError as exc:
            if cache_applied and _cache_control_refused(exc):
                _strip_anthropic_prompt_cache(payload)
                cache_applied = False
                post_json = bind_call_context(post_json, max_attempts=1)
                continue
            if not thinking_stripped and _thinking_binding_refused(exc):
                if _strip_anthropic_thinking_blocks(payload):
                    thinking_stripped = True
                    post_json = bind_call_context(post_json, max_attempts=1)
                    continue
            raise
    try:
        blocks = body["content"]
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    except (KeyError, TypeError) as e:
        raise LLMError(f"Unexpected Anthropic-wire response: {body}") from e
    calls: list[dict] = []
    for ordinal, block in enumerate(b for b in blocks if b.get("type") == "tool_use"):
        calls.append(
            _normalized_tool_call(
                provider="anthropic",
                ordinal=ordinal,
                name=block.get("name"),
                arguments=block.get("input", {}),
                wire_id=block.get("id"),
                provider_meta={"block": block},
            )
        )
    reasoning_blocks = [
        b.get("thinking", "")
        for b in blocks
        if b.get("type") == "thinking" and b.get("thinking")
    ]
    provider_finish = body.get("stop_reason")
    wire_state = {"anthropic_content": blocks}
    return {
        "content": text,
        "reasoning": "\n".join(reasoning_blocks) or None,
        "usage": body.get("usage", {}),
        "finish_reason": "tool_calls" if calls else provider_finish,
        "provider_finish_reason": provider_finish,
        "tool_calls": calls,
        "assistant_message": _assistant_message(text, calls, wire_state),
        "wire_state": wire_state,
        "raw": body,
    }


# `claude-<family>-<major>[-<minor>]`, anywhere in the id so platform prefixes
# (`anthropic.claude-opus-5-5`) still match. The minor is one or two digits so
# a date suffix (`claude-sonnet-4-20250514`) is not read as a version.
_CLAUDE_MODEL = re.compile(r"claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?!\d)")


def _sampling_removed(model: Any) -> bool:
    """Opus 4.7+ and Claude 5-generation models 400 on any `temperature`."""
    match = _CLAUDE_MODEL.search(str(model or "").lower())
    if match is None:
        return False
    family, major, minor = match[1], int(match[2]), int(match[3] or 0)
    return major >= 5 or (family == "opus" and major == 4 and minor >= 7)


class _StreamStartError(Exception):
    """An endpoint explicitly refused streaming before semantic output."""


def _chat_anthropic_stream(
    url, payload, headers, cfg, on_delta, *, on_reasoning=None, post_sse
) -> dict:
    payload["stream"] = True
    headers = {**headers, "Accept": "text/event-stream"}
    state: dict[str, Any] = {
        "blocks": {},
        "usage": {},
        "finish": None,
        "terminal": False,
        "usage_final": False,
        "output_committed": False,
    }

    def _block(index: int) -> dict[str, Any]:
        return state["blocks"].setdefault(index, {"type": "text", "text": []})

    def _emit(piece: str) -> None:
        if not piece:
            return
        try:
            on_delta(piece)
        except LLMError:
            raise
        except Exception:  # noqa: BLE001 - a UI callback must not kill the stream
            pass

    def _on_event(evt: dict) -> bool | None:
        event_type = evt.get("type")
        if event_type == "error" or evt.get("error"):
            error = evt.get("error")
            detail = error.get("message") if isinstance(error, dict) else error
            code = (
                error.get("type") or error.get("code")
                if isinstance(error, dict)
                else None
            )
            status = (
                {"overloaded_error": 503, "rate_limit_error": 429}.get(code)
                if isinstance(code, str)
                else None
            )
            raise TransportError(
                f"Anthropic stream error: {detail or evt}",
                provider=cfg.provider,
                operation="post_sse",
                status=status,
                error_code=code if isinstance(code, str) else None,
                retryable=status_is_retryable(status),
                output_committed=bool(state["output_committed"]),
            )
        if event_type == "ping":
            return
        if event_type == "message_start":
            message = evt.get("message") or {}
            state["usage"].update(message.get("usage") or {})
            state["output_committed"] |= bool(message.get("usage"))
            return
        if event_type == "content_block_start":
            # Even an initially empty block establishes an ordered content
            # identity. Replaying it would retain state from a prior attempt.
            state["output_committed"] = True
            index = int(evt.get("index", 0))
            raw = evt.get("content_block") or {}
            kind = raw.get("type")
            if kind == "tool_use":
                state["blocks"][index] = {
                    "type": "tool_use",
                    "id": raw.get("id"),
                    "name": raw.get("name"),
                    "input_json": [],
                }
            elif kind == "thinking":
                initial = raw.get("thinking") or ""
                state["blocks"][index] = {
                    "type": "thinking",
                    "thinking": [initial],
                }
                if initial and on_reasoning:
                    try:
                        on_reasoning(initial)
                    except LLMError:
                        raise
                    except Exception:  # noqa: BLE001
                        pass
            elif kind in (None, "text"):
                initial = raw.get("text") or ""
                state["blocks"][index] = {"type": "text", "text": [initial]}
                _emit(initial)
            else:
                # Anything else — `redacted_thinking`, a server-tool block, a
                # type added after this was written — is carried through
                # unchanged. The reply's `wire_state` becomes the next turn's
                # assistant content verbatim (see `_anthropic_messages`), so
                # coercing an unrecognized block into `{"type": "text",
                # "text": ""}` is not a lossy render: it is a request Anthropic
                # rejects, one turn after the turn that produced it. The
                # blocking path keeps these blocks intact; so must this one.
                state["blocks"][index] = dict(raw)
            return
        if event_type == "content_block_delta":
            state["output_committed"] = True
            index = int(evt.get("index", 0))
            delta = evt.get("delta") or {}
            kind = delta.get("type")
            block = _block(index)
            if kind == "text_delta":
                piece = delta.get("text") or ""
                block.setdefault("text", []).append(piece)
                _emit(piece)
            elif kind == "input_json_delta":
                block.setdefault("input_json", []).append(
                    delta.get("partial_json") or ""
                )
            elif kind == "thinking_delta":
                piece = delta.get("thinking") or ""
                block.setdefault("thinking", []).append(piece)
                if piece and on_reasoning:
                    try:
                        on_reasoning(piece)
                    except LLMError:
                        raise
                    except Exception:  # noqa: BLE001
                        pass
            elif kind == "signature_delta" and delta.get("signature"):
                block["signature"] = delta["signature"]
            return
        if event_type == "message_delta":
            state["output_committed"] = True
            delta = evt.get("delta") or {}
            if delta.get("stop_reason") is not None:
                state["finish"] = delta["stop_reason"]
            state["usage"].update(evt.get("usage") or {})
            # Latched, like every other flag here: `message_delta` repeats, and
            # a later one without `usage` used to clear a measurement an
            # earlier one had legitimately established.
            state["usage_final"] |= (
                bool(evt.get("usage")) and delta.get("stop_reason") is not None
            )
            return
        if event_type == "message_stop":
            state["output_committed"] = True
            state["terminal"] = True
            return True

    timeout = cfg.timeout_s
    try:
        post_sse(url, payload, headers, timeout, _on_event)
    except LLMError as exc:
        exc.usage = RawUsage(state["usage"], final=state["usage_final"])
        if isinstance(exc, TransportError):
            exc.output_committed |= bool(state["output_committed"])
        if (
            isinstance(exc, TransportError)
            and not state["output_committed"]
            and streaming_refused(exc)
        ):
            raise _StreamStartError() from exc
        raise
    if not state["terminal"]:
        error = LLMError("Anthropic stream ended before message_stop")
        error.usage = RawUsage(state["usage"], final=state["usage_final"])
        raise error

    blocks: list[dict[str, Any]] = []
    # Arguments to normalize, per tool_use block, paired with that block's
    # position in `blocks`. They live beside the wire block and never inside
    # it: the block is replayed to Anthropic verbatim, so it may carry only
    # fields the Messages API accepts.
    tool_arguments: list[tuple[int, Any]] = []
    for index in sorted(state["blocks"]):
        acc = dict(state["blocks"][index])
        kind = acc.get("type")
        if kind == "tool_use":
            raw_input = "".join(acc.pop("input_json", []))
            try:
                parsed = json.loads(raw_input) if raw_input else {}
            except ValueError:
                parsed = None
            # `input` is an object on this wire. Fragments that never formed
            # valid JSON still reach the normalized call — which carries a
            # `parse_error` field for exactly this — while the wire block keeps
            # a shape the next request can actually carry.
            acc["input"] = parsed if isinstance(parsed, dict) else {}
            tool_arguments.append(
                (len(blocks), acc["input"] if isinstance(parsed, dict) else raw_input)
            )
        elif kind == "thinking":
            acc["thinking"] = "".join(acc.get("thinking", []))
        elif kind == "text":
            # A delta that arrived without its `content_block_start` lands on
            # the default text accumulator; drop the stray key rather than
            # replaying it as part of the block.
            acc.pop("input_json", None)
            acc["text"] = "".join(acc.get("text", []))
        blocks.append(acc)

    text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    calls: list[dict] = []
    for ordinal, (position, arguments) in enumerate(tool_arguments):
        block = blocks[position]
        calls.append(
            _normalized_tool_call(
                provider="anthropic",
                ordinal=ordinal,
                name=block.get("name"),
                arguments=arguments,
                wire_id=block.get("id"),
                provider_meta={"block": block},
            )
        )
    reasoning_blocks = [
        b.get("thinking", "")
        for b in blocks
        if b.get("type") == "thinking" and b.get("thinking")
    ]
    # Parity with the OpenAI stream's `or "stop"`: a reply whose finish reason
    # is None is indistinguishable from one the loop never finished reading.
    provider_finish = state["finish"] or "end_turn"
    wire_state = {"anthropic_content": blocks}
    return {
        "content": text,
        "reasoning": "\n".join(reasoning_blocks) or None,
        "usage": RawUsage(state["usage"], final=state["usage_final"]),
        "finish_reason": "tool_calls" if calls else provider_finish,
        "provider_finish_reason": provider_finish,
        "tool_calls": calls,
        "assistant_message": _assistant_message(text, calls, wire_state),
        "wire_state": wire_state,
        "raw": None,
    }
