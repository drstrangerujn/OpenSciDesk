"""openscidesk/runtime/llm/providers.py - Anthropic, OpenAI & Gemini wire codecs.

Builds provider HTTP requests (strictly without `temperature`, O16 §6.1) and
decodes incremental SSE events into normalized `LlmEvent` structs while
preserving Anthropic `thinking`+`signature` and Gemini `thoughtSignature`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from openscidesk.runtime.llm._cache import ANTHROPIC_CACHE_1H, ANTHROPIC_CACHE_5M, mark_anthropic_message_cache_breakpoints, merge_anthropic_beta_header  # noqa: F401
from openscidesk.runtime.llm.sse import SseEvent
from openscidesk.runtime.ports import LlmEvent, LlmRequest

ProviderKind = Literal["anthropic", "openai_responses", "openai_chat", "gemini", "chatgpt_plan"]
StopReason = Literal["end", "tool_use", "length", "refusal", "schema_failed", "pause_turn", "truncated"]

_THINKING_BUDGETS: dict[str, int] = {"minimal": 1024, "low": 1024, "medium": 4096, "high": 10240, "xhigh": 16384, "max": 24576}
_GEMINI_THINKING_BUDGETS: dict[str, int] = {"none": 0, "minimal": 512, "low": 1024, "medium": 4096, "high": 10240, "xhigh": 16384, "max": 24576}
_ANTHROPIC_ADAPTIVE_EFFORT: dict[str, str] = {"none": "low", "minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}
ANTHROPIC_VERSION = "2023-06-01"
_ANTHROPIC_VER_RE = re.compile(r"(opus|sonnet|haiku|fable)[-_](\d+)(?:[-._](\d+))?")
_OPENAI_REASONING_RE = re.compile(r"^(?:gpt-[5-9]|o\d(?:$|[-.]))")
_GEMINI_DROP_SCHEMA_KEYS = frozenset({"additionalProperties", "$schema", "$id", "$defs", "definitions", "$comment", "default", "examples", "const"})
_ANTHROPIC_STOP_MAP: dict[str, StopReason] = {
    "end_turn": "end", "stop_sequence": "end", "tool_use": "tool_use",
    "max_tokens": "length", "model_context_window_exceeded": "length",
    "refusal": "refusal", "pause_turn": "pause_turn", "schema_enforcement_failed": "schema_failed",
}


class ProviderStreamError(RuntimeError):
    """Raised when a provider SSE stream reports an explicit error event."""


@dataclass(frozen=True)
class BuiltHttpRequest:
    method: str; url: str; headers: dict[str, str]; body: bytes  # noqa: E702


class ProviderStreamDecoder(Protocol):
    def decode(self, ev: SseEvent) -> list[LlmEvent]: ...
    def finish(self) -> list[LlmEvent]: ...


def _raw_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

def _parse_tool_args(text: str, name: str = "") -> dict[str, Any]:
    if not (s := text.strip()):
        return {}
    try:
        parsed = json.loads(s)
    except ValueError as exc:
        raise ProviderStreamError(f"truncated or malformed tool arguments for {name!r}: {exc}") from None
    return parsed if isinstance(parsed, dict) else {"value": parsed}

def _model_base(model: str) -> str:
    return (model.split("/", 1)[1] if "/" in model else model).lower()

def _anthropic_uses_adaptive_thinking(model: str) -> bool:
    low = _model_base(model)
    if "fable" in low:
        return True
    if m := _ANTHROPIC_VER_RE.search(low):
        return int(m.group(2)) >= 5 or (m.group(1) == "opus" and int(m.group(2)) == 4 and int(m.group(3) or 0) >= 7)
    return bool((m2 := re.search(r"claude[-_](\d+)", low)) and int(m2.group(1)) >= 5)

def _anthropic_rejects_disabled_thinking(model: str) -> bool:
    if m := _ANTHROPIC_VER_RE.search(_model_base(model)):
        fam, maj, minor = m.group(1), int(m.group(2)), int(m.group(3) or 0)
        return (fam == "opus" and (maj, minor) >= (5, 6)) or (fam == "fable" and (maj, minor) >= (5, 2))
    return False

def _openai_reasoning_effort(model: str, req: LlmRequest) -> str | None:
    if not _OPENAI_REASONING_RE.match(_model_base(model)):
        return None
    if req.thinking is False:
        return "none" if req.effort == "none" else "minimal"
    return ("xhigh" if req.effort == "max" else req.effort) if req.effort is not None else None

def _openai_service_tier(req: LlmRequest) -> str | None:
    return "priority" if req.speed in ("fast", "priority") else ("flex" if req.speed == "flex" else None)

def _gemini_clean_schema(node: Any) -> Any:
    if isinstance(node, list): return [_gemini_clean_schema(x) for x in node]  # noqa: E701
    if not isinstance(node, Mapping): return node  # noqa: E701
    return {k: ({pk: _gemini_clean_schema(pv) for pk, pv in v.items()} if k == "properties" and isinstance(v, Mapping) else _gemini_clean_schema(v)) for k, v in node.items() if k not in _GEMINI_DROP_SCHEMA_KEYS}

def _extract_tool_call_fields(tc: Mapping[str, Any]) -> tuple[str, str, str]:
    fn = tc.get("function") if isinstance(tc.get("function"), Mapping) else tc
    raw_args = fn.get("arguments") if "arguments" in fn else fn.get("input", {})
    args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {}, ensure_ascii=False, separators=(",", ":"))
    return str(tc.get("call_id") or tc.get("id") or ""), str(fn.get("name", "")), args_str

def _loads_dict(args_str: str) -> dict[str, Any]:
    if not args_str.strip(): return {}  # noqa: E701
    try:
        v = json.loads(args_str)
        return v if isinstance(v, dict) else {"value": v}
    except ValueError: return {}  # noqa: E701

def _strip_suffix(base_url: str, suffix: str) -> str:
    url = base_url.rstrip("/")
    return url[: -len(suffix)] if url.endswith(suffix) else url

def _tool_specs(tools: Sequence[Mapping[str, Any]]) -> list[tuple[str, str, dict[str, Any]]]:
    return [(name, str(fn.get("description", "")), dict(fn.get("input_schema") or fn.get("parameters") or {"type": "object", "properties": {}})) for t in tools if (fn := t.get("function") if isinstance(t.get("function"), Mapping) else t) and (name := str(fn.get("name", "")))]

def _as_str(value: Any) -> str: return value if isinstance(value, str) else ("" if value is None else str(value))  # noqa: E701
def _err_msg(err: Any) -> str: return str(err.get("message", err)) if isinstance(err, dict) else str(err)  # noqa: E701
def _call_id(msg: Mapping[str, Any]) -> str: return str(msg.get("call_id") or msg.get("tool_call_id") or "")  # noqa: E701
def _base_headers(extra: Mapping[str, str] | None = None, **initial: str) -> dict[str, str]:
    return {"content-type": "application/json", "accept": "text/event-stream", **{k: v for k, v in initial.items() if v}, **(dict(extra) if extra else {})}

def _parse_sse_json(data: str, provider: str) -> dict[str, Any] | None:
    try: obj = json.loads(data)  # noqa: E701
    except ValueError as exc: raise ProviderStreamError(f"invalid {provider} SSE JSON: {exc}") from exc  # noqa: E701
    return obj if isinstance(obj, dict) else None


def _decode_item(item: Any) -> Mapping[str, Any] | None:
    if isinstance(item, (bytes, bytearray)):
        try: item = json.loads(item.decode("utf-8"))  # noqa: E701
        except ValueError: return None  # noqa: E701
    return item if isinstance(item, Mapping) else None

# --- Anthropic Messages API ---
def _anthropic_blocks(role: str, content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content.strip() else []
    if not isinstance(content, Sequence) or isinstance(content, (bytes, bytearray)):
        text = _as_str(content)
        return [{"type": "text", "text": text}] if text.strip() else []
    blocks: list[dict[str, Any]] = []
    for raw in content:
        if (item := _decode_item(raw)) is None:
            continue
        btype = str(item.get("type", ""))
        if btype == "text" and (text := _as_str(item.get("text", ""))).strip():
            blocks.append({"type": "text", "text": text})
        elif btype == "thinking":
            blk: dict[str, Any] = {"type": "thinking", "thinking": _as_str(item.get("thinking", ""))}
            if item.get("signature") is not None:
                blk["signature"] = str(item["signature"])
            blocks.append(blk)
        elif btype == "redacted_thinking":
            blocks.append({"type": "redacted_thinking", "data": str(item.get("data", ""))})
        elif btype == "tool_use":
            blocks.append({"type": "tool_use", "id": str(item.get("id", "")), "name": str(item.get("name", "")), "input": dict(item.get("input") or item.get("args") or {})})
        elif btype == "tool_result":
            blocks.append({"type": "tool_result", "tool_use_id": str(item.get("tool_use_id") or _call_id(item)), "content": _as_str(item.get("content", "")) or "(empty)"})
        elif role == "assistant" and "text" in item and (text := _as_str(item["text"])).strip():
            blocks.append({"type": "text", "text": text})
    return blocks


def sanitize_anthropic_messages(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Convert chat history to Anthropic messages with non-empty content guard."""
    out: list[dict[str, Any]] = []
    for msg in messages:
        role = str(msg.get("role", "user"))
        if role in ("system", "developer"):
            continue
        if role == "tool":
            block = {"type": "tool_result", "tool_use_id": _call_id(msg), "content": _as_str(msg.get("content", "")) or "(empty)"}
            if out and out[-1]["role"] == "user":
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
            continue
        mapped = "assistant" if role == "assistant" else "user"
        blocks = _anthropic_blocks(mapped, msg.get("content", ""))
        if mapped == "assistant" and isinstance(tcs := msg.get("tool_calls"), Sequence):
            seen_ids = {b.get("id") for b in blocks if b.get("type") == "tool_use"}
            for tc in tcs:
                if isinstance(tc, Mapping):
                    cid, name, args_str = _extract_tool_call_fields(tc)
                    if cid not in seen_ids and name:
                        blocks.append({"type": "tool_use", "id": cid, "name": name, "input": _loads_dict(args_str)})
                        seen_ids.add(cid)
        if not blocks:
            continue
        if out and out[-1]["role"] == mapped:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": mapped, "content": blocks})
    return out


def build_anthropic_request(req: LlmRequest, *, base_url: str, api_key: str, model: str, extra_headers: Mapping[str, str] | None = None, json_schema: Mapping[str, Any] | None = None, cache_ttl: Literal["5m", "1h"] = "5m") -> BuiltHttpRequest:
    url = f"{_strip_suffix(base_url, '/v1')}/v1/messages"
    cache_ctrl = ANTHROPIC_CACHE_1H if cache_ttl == "1h" else ANTHROPIC_CACHE_5M
    messages = sanitize_anthropic_messages(req.messages)
    body: dict[str, Any] = {"model": model, "max_tokens": req.max_output_tokens, "messages": messages, "stream": True}
    used_bp = 0
    if req.system:
        body["system"] = [{"type": "text", "text": req.system, "cache_control": dict(cache_ctrl)}]
        used_bp += 1
    tools = [{"name": n, "description": d, "input_schema": s} for n, d, s in _tool_specs(req.tools)]
    output_config: dict[str, Any] = {}
    if json_schema is not None:
        output_config["format"] = {"type": "json_schema", "schema": dict(json_schema)}
    if _anthropic_uses_adaptive_thinking(model):
        if req.thinking is not False and req.effort != "none":
            body["thinking"] = {"type": "adaptive"}
        elif not _anthropic_rejects_disabled_thinking(model):
            body["thinking"] = {"type": "disabled"}
        if req.effort is not None:
            output_config["effort"] = _ANTHROPIC_ADAPTIVE_EFFORT.get(req.effort, req.effort)
    elif req.thinking is False or req.effort == "none" or req.max_output_tokens < 2048:
        body["thinking"] = {"type": "disabled"}
    elif json_schema is None and req.thinking:
        reserved = min(4096, max(1024, req.max_output_tokens // 2))
        body["thinking"] = {"type": "enabled", "budget_tokens": max(1024, min(_THINKING_BUDGETS.get(req.effort or "medium", 4096), req.max_output_tokens - reserved))}
    if req.speed == "fast":
        body["speed"] = "fast"
    if output_config:
        body["output_config"] = output_config
    if tools:
        tools[-1]["cache_control"] = dict(cache_ctrl)
        body["tools"] = tools
        used_bp += 1
    mark_anthropic_message_cache_breakpoints(messages, cache_ctrl, max_breakpoints=max(0, 4 - used_bp))
    merged_extra = merge_anthropic_beta_header(extra_headers, cache_ttl=cache_ttl)
    headers = _base_headers(merged_extra, **{"anthropic-version": ANTHROPIC_VERSION, "x-api-key": api_key})
    return BuiltHttpRequest("POST", url, headers, _raw_bytes(body))


class AnthropicStreamDecoder:
    """Decode Anthropic Messages SSE stream with raw thinking+signature passthrough."""

    def __init__(self) -> None:
        self._blocks: dict[int, dict[str, Any]] = {}
        self._in_tok = self._out_tok = self._cache_read = self._cache_write = 0
        self._stop: StopReason = "end"
        self._saw_terminal = self._ended = False

    def decode(self, ev: SseEvent) -> list[LlmEvent]:
        if not ev.data.strip() or (obj := _parse_sse_json(ev.data, "anthropic")) is None:
            return []
        etype, out = str(obj.get("type") or ev.event), []
        if etype == "ping":
            return out
        if etype == "error":
            raise ProviderStreamError(f"anthropic stream error: {_err_msg(obj.get('error') or obj)}")
        if etype == "message_start":
            u = (obj.get("message") or {}).get("usage") or {}
            self._in_tok, self._cache_read, self._cache_write = int(u.get("input_tokens") or 0), int(u.get("cache_read_input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0)
            if "output_tokens" in u:
                self._out_tok = int(u["output_tokens"] or 0)
        elif etype == "content_block_start":
            idx, blk = int(obj.get("index", 0)), obj.get("content_block") or {}
            btype = str(blk.get("type", ""))
            if btype == "thinking":
                t0, s0 = _as_str(blk.get("thinking", "")), _as_str(blk.get("signature", ""))
                self._blocks[idx] = {"type": "thinking", "thinking": [t0] if t0 else [], "signature": [s0] if s0 else []}
                if t0:
                    out.append(LlmEvent(kind="thinking", text=t0))
            elif btype == "redacted_thinking":
                self._blocks[idx] = {"type": "redacted_thinking"}
                out.append(LlmEvent(kind="thinking", text="", raw=_raw_bytes(blk)))
            elif btype == "tool_use":
                init_in = blk.get("input")
                self._blocks[idx] = {"type": "tool_use", "id": str(blk.get("id", "")), "name": str(blk.get("name", "")), "json_parts": [], "init_input": init_in if isinstance(init_in, dict) and init_in else None}
            elif btype == "text":
                self._blocks[idx] = {"type": "text"}
                if t0 := _as_str(blk.get("text", "")):
                    out.append(LlmEvent(kind="text", text=t0))
        elif etype == "content_block_delta":
            idx, delta = int(obj.get("index", 0)), obj.get("delta") or {}
            dtype, blk = str(delta.get("type", "")), self._blocks.get(idx)
            if dtype == "text_delta" and (t := _as_str(delta.get("text", ""))):
                out.append(LlmEvent(kind="text", text=t))
            elif dtype == "thinking_delta" and (t := _as_str(delta.get("thinking", ""))):
                if blk is not None:
                    blk["thinking"].append(t)
                out.append(LlmEvent(kind="thinking", text=t))
            elif dtype == "signature_delta" and blk is not None:
                blk["signature"].append(_as_str(delta.get("signature", "")))
            elif dtype == "input_json_delta" and blk is not None:
                blk["json_parts"].append(_as_str(delta.get("partial_json", "")))
        elif etype == "content_block_stop" and (blk := self._blocks.pop(int(obj.get("index", 0)), None)):
            if blk["type"] == "thinking":
                raw_blk: dict[str, Any] = {"type": "thinking", "thinking": "".join(blk["thinking"])}
                if sig := "".join(blk["signature"]):
                    raw_blk["signature"] = sig
                out.append(LlmEvent(kind="thinking", text="", raw=_raw_bytes(raw_blk)))
            elif blk["type"] == "tool_use":
                raw_j = "".join(blk["json_parts"])
                args = _parse_tool_args(raw_j, blk["name"]) if raw_j.strip() else (blk["init_input"] or {})
                raw_blk = {"type": "tool_use", "id": blk["id"], "name": blk["name"], "input": args}
                out.append(LlmEvent(kind="tool_call", tool={"id": blk["id"], "name": blk["name"], "args": args}, raw=_raw_bytes(raw_blk)))
        elif etype == "message_delta":
            if (sr := (obj.get("delta") or {}).get("stop_reason")) is not None:
                self._stop = _ANTHROPIC_STOP_MAP.get(str(sr), "truncated")
            if "output_tokens" in (usage := obj.get("usage") or {}):
                self._out_tok = int(usage["output_tokens"] or 0)
        elif etype == "message_stop":
            self._saw_terminal = True
            return self.finish()
        return out

    def finish(self) -> list[LlmEvent]:
        if self._ended:
            return []
        self._ended = True
        return [LlmEvent(kind="end", usage=(self._in_tok, self._out_tok, self._cache_read, self._cache_write), stop=self._stop if self._saw_terminal else "truncated")]


# --- OpenAI Responses & Chat Completions API ---
def _emit_openai_fc(cid: str, name: str, args_str: str) -> dict[str, Any]:
    return {"type": "function_call", "call_id": cid, "name": name, "arguments": args_str}


def build_openai_responses_request(
    req: LlmRequest, *, base_url: str, api_key: str, model: str,
    extra_headers: Mapping[str, str] | None = None, json_schema: Mapping[str, Any] | None = None,
) -> BuiltHttpRequest:
    url = f"{_strip_suffix(base_url, '/v1')}/v1/responses"
    items: list[dict[str, Any]] = [{"role": "developer", "content": req.system}] if req.system else []
    for msg in req.messages:
        role = str(msg.get("role", "user"))
        if role == "tool":
            items.append({"type": "function_call_output", "call_id": _call_id(msg), "output": _as_str(msg.get("content", ""))})
        elif role == "assistant":
            content, emitted_ids = msg.get("content", ""), set()
            if isinstance(content, Sequence) and not isinstance(content, (str, bytes, bytearray)):
                text_parts: list[str] = []
                for raw in content:
                    if (blk := _decode_item(raw)) is None:
                        continue
                    btype = str(blk.get("type", ""))
                    if btype in ("function_call", "tool_use"):
                        cid, name, args_str = _extract_tool_call_fields(blk)
                        if cid:
                            emitted_ids.add(cid)
                        items.append(_emit_openai_fc(cid, name, args_str))
                    elif btype == "reasoning":
                        items.append(dict(blk))
                    elif t := _as_str(blk.get("text", "")):
                        text_parts.append(t)
                if text_parts:
                    items.append({"role": "assistant", "content": "".join(text_parts)})
            elif isinstance(content, str) and content:
                items.append({"role": "assistant", "content": content})
            for tc in msg.get("tool_calls") or ():
                if isinstance(tc, Mapping):
                    cid, name, args_str = _extract_tool_call_fields(tc)
                    if cid not in emitted_ids and name:
                        items.append(_emit_openai_fc(cid, name, args_str))
                        emitted_ids.add(cid)
        else:
            items.append({"role": "developer" if role == "system" else role, "content": msg.get("content", "")})
    body: dict[str, Any] = {"model": model, "input": items, "max_output_tokens": req.max_output_tokens, "stream": True}
    if (eff := _openai_reasoning_effort(model, req)) is not None:
        body["reasoning"] = {"effort": eff}
    if (tier := _openai_service_tier(req)) is not None:
        body["service_tier"] = tier
    if tools := [{"type": "function", "name": n, "description": d, "parameters": s} for n, d, s in _tool_specs(req.tools)]:
        body["tools"] = tools
    if json_schema is not None:
        body["text"] = {"format": {"type": "json_schema", "name": "osd_output", "strict": True, "schema": dict(json_schema)}}
    return BuiltHttpRequest("POST", url, _base_headers(extra_headers, authorization=f"Bearer {api_key}" if api_key else ""), _raw_bytes(body))


def build_openai_chat_request(
    req: LlmRequest, *, base_url: str, api_key: str, model: str,
    extra_headers: Mapping[str, str] | None = None, json_schema: Mapping[str, Any] | None = None,
) -> BuiltHttpRequest:
    url = f"{_strip_suffix(base_url, '/v1')}/v1/chat/completions"
    messages: list[dict[str, Any]] = [{"role": "developer", "content": req.system}] if req.system else []
    for msg in req.messages:
        role = str(msg.get("role", "user"))
        if role == "tool":
            messages.append({"role": "tool", "tool_call_id": _call_id(msg), "content": _as_str(msg.get("content", ""))})
        else:
            entry: dict[str, Any] = {"role": "developer" if role == "system" else role, "content": msg.get("content", "")}
            if "tool_calls" in msg:
                entry["tool_calls"] = msg["tool_calls"]
            messages.append(entry)
    body: dict[str, Any] = {"model": model, "messages": messages, "max_completion_tokens": req.max_output_tokens, "stream": True, "stream_options": {"include_usage": True}}
    if (eff := _openai_reasoning_effort(model, req)) is not None:
        body["reasoning_effort"] = eff
    if (tier := _openai_service_tier(req)) is not None:
        body["service_tier"] = tier
    if tools := [{"type": "function", "function": {"name": n, "description": d, "parameters": s}} for n, d, s in _tool_specs(req.tools)]:
        body["tools"] = tools
    if json_schema is not None:
        body["response_format"] = {"type": "json_schema", "json_schema": {"name": "osd_output", "strict": True, "schema": dict(json_schema)}}
    return BuiltHttpRequest("POST", url, _base_headers(extra_headers, authorization=f"Bearer {api_key}" if api_key else ""), _raw_bytes(body))


class OpenAIStreamDecoder:
    """Decode both OpenAI Responses API and Chat Completions SSE streams."""

    def __init__(self) -> None:
        self._chat_tools: dict[int, dict[str, Any]] = {}
        self._resp_tools: dict[str, dict[str, Any]] = {}
        self._resp_emitted: set[str] = set()
        self._usage: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._stop: StopReason = "end"
        self._saw_tool = self._saw_terminal = self._ended = False

    def _flush_chat_tools(self) -> list[LlmEvent]:
        events: list[LlmEvent] = []
        for idx in sorted(self._chat_tools):
            tc = self._chat_tools[idx]
            self._saw_tool = True
            events.append(LlmEvent(kind="tool_call", tool={"id": tc["id"], "name": tc["name"], "args": _parse_tool_args("".join(tc["args"]), tc["name"])}))
        self._chat_tools.clear()
        return events

    def decode(self, ev: SseEvent) -> list[LlmEvent]:
        data = ev.data.strip()
        if not data:
            return []
        if data == "[DONE]":
            return self.finish()
        obj = _parse_sse_json(data, "openai")
        if obj is None:
            return []
        if ev.event == "error" or obj.get("type") == "error" or (obj.get("error") and obj.get("type") in (None, "error", "response.failed")):
            raise ProviderStreamError(f"openai stream error: {_err_msg(obj.get('error') or obj)}")
        etype = str(obj.get("type") or "")
        return self._decode_responses(etype, obj) if etype.startswith("response.") else self._decode_chat(obj)

    def _decode_responses(self, etype: str, obj: dict[str, Any]) -> list[LlmEvent]:
        out: list[LlmEvent] = []
        if etype == "response.output_text.delta" and (d := _as_str(obj.get("delta", ""))):
            out.append(LlmEvent(kind="text", text=d))
        elif etype in ("response.reasoning_summary_text.delta", "response.reasoning.delta") and (d := _as_str(obj.get("delta", ""))):
            out.append(LlmEvent(kind="thinking", text=d))
        elif etype == "response.refusal.delta":
            self._stop = "refusal"
        elif etype == "response.output_item.added" and (item := obj.get("item") or {}).get("type") == "function_call":
            key = str(item.get("id") or obj.get("output_index", ""))
            self._resp_tools[key] = {"id": str(item.get("call_id") or item.get("id") or ""), "name": str(item.get("name", "")), "args": []}
        elif etype == "response.function_call_arguments.delta":
            key = str(obj.get("item_id") or obj.get("output_index", ""))
            self._resp_tools.setdefault(key, {"id": key, "name": "", "args": []})["args"].append(_as_str(obj.get("delta", "")))
        elif etype == "response.function_call_arguments.done":
            key = str(obj.get("item_id") or obj.get("output_index", ""))
            if key not in self._resp_emitted:
                tc = self._resp_tools.pop(key, {"id": key, "name": "", "args": []})
                name = str(obj.get("name") or tc["name"])
                self._resp_emitted.add(key)
                self._saw_tool = True
                out.append(LlmEvent(kind="tool_call", tool={"id": tc["id"], "name": name, "args": _parse_tool_args(_as_str(obj.get("arguments", "")) or "".join(tc["args"]), name)}))
        elif etype == "response.output_item.done":
            item = obj.get("item") or {}
            if item.get("type") == "function_call" and (key := str(item.get("id") or obj.get("output_index", ""))) not in self._resp_emitted:
                self._resp_tools.pop(key, None)
                self._resp_emitted.add(key)
                self._saw_tool = True
                name = str(item.get("name", ""))
                out.append(LlmEvent(kind="tool_call", tool={"id": str(item.get("call_id") or item.get("id") or ""), "name": name, "args": _parse_tool_args(_as_str(item.get("arguments", "")), name)}, raw=_raw_bytes(item)))
            elif item.get("type") == "reasoning":
                out.append(LlmEvent(kind="thinking", text="", raw=_raw_bytes(item)))
        elif etype in ("response.completed", "response.incomplete"):
            resp = obj.get("response") or {}
            u = resp.get("usage") or {}
            cache = int((u.get("input_tokens_details") or {}).get("cached_tokens") or 0)
            self._usage = (max(0, int(u.get("input_tokens") or 0) - cache), int(u.get("output_tokens") or 0), cache, 0)
            self._saw_terminal = True
            if etype == "response.incomplete":
                self._stop = "refusal" if (resp.get("incomplete_details") or {}).get("reason") == "content_filter" else "length"
            return self.finish()
        elif etype == "response.failed":
            raise ProviderStreamError(f"openai response failed: {_err_msg((obj.get('response') or {}).get('error') or obj)}")
        return out

    def _decode_chat(self, obj: dict[str, Any]) -> list[LlmEvent]:
        out: list[LlmEvent] = []
        if isinstance(u := obj.get("usage"), dict):
            cache = int((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
            self._usage = (max(0, int(u.get("prompt_tokens") or 0) - cache), int(u.get("completion_tokens") or 0), cache, 0)
        if not (choices := obj.get("choices") or []):
            return out
        ch, delta = choices[0] or {}, (choices[0] or {}).get("delta") or {}
        if isinstance(r := delta.get("reasoning_content") or delta.get("reasoning"), str) and r:
            out.append(LlmEvent(kind="thinking", text=r))
        if isinstance(c := delta.get("content"), str) and c:
            out.append(LlmEvent(kind="text", text=c))
        if delta.get("refusal"):
            self._stop = "refusal"
        for tc in delta.get("tool_calls") or []:
            slot = self._chat_tools.setdefault(int(tc.get("index", 0)), {"id": "", "name": "", "args": []})
            if tc.get("id"):
                slot["id"] = str(tc["id"])
            fn = tc.get("function") or {}
            if fn.get("name"):
                slot["name"] = str(fn["name"])
            if fn.get("arguments"):
                slot["args"].append(str(fn["arguments"]))
        if (fr := ch.get("finish_reason")) is not None:
            self._saw_terminal = True
            out.extend(self._flush_chat_tools())
            self._stop = "tool_use" if (fr == "tool_calls" or self._saw_tool) else ("length" if fr == "length" else ("refusal" if fr == "content_filter" else "end"))
        return out

    def finish(self) -> list[LlmEvent]:
        if self._ended:
            return []
        self._ended = True
        if not self._saw_terminal:
            self._chat_tools.clear()
            self._resp_tools.clear()
            return [LlmEvent(kind="end", usage=self._usage, stop="truncated")]
        out = self._flush_chat_tools()
        if self._saw_tool and self._stop == "end":
            self._stop = "tool_use"
        out.append(LlmEvent(kind="end", usage=self._usage, stop=self._stop))
        return out


# --- Gemini API ---
def _gemini_parts(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"text": content}] if content else []
    if not isinstance(content, Sequence) or isinstance(content, (bytes, bytearray)):
        return [{"text": t}] if (t := _as_str(content)) else []
    return [dict(item) for raw in content if (item := _decode_item(raw)) is not None and any(k in item for k in ("text", "functionCall", "functionResponse", "thoughtSignature"))]


def build_gemini_request(
    req: LlmRequest, *, base_url: str, api_key: str, model: str,
    extra_headers: Mapping[str, str] | None = None, json_schema: Mapping[str, Any] | None = None,
) -> BuiltHttpRequest:
    clean_model = model[7:] if model.startswith("models/") else model
    url = f"{_strip_suffix(base_url, '/v1beta')}/v1beta/models/{clean_model}:streamGenerateContent?alt=sse"
    contents: list[dict[str, Any]] = []
    for msg in req.messages:
        role = str(msg.get("role", "user"))
        if role in ("system", "developer"):
            continue
        if role == "tool":
            fr_part = {"functionResponse": {"name": str(msg.get("name") or msg.get("call_id") or "tool"), "response": {"result": _as_str(msg.get("content", ""))}}}
            if contents and contents[-1]["role"] == "user" and contents[-1]["parts"] and all("functionResponse" in p for p in contents[-1]["parts"]):
                contents[-1]["parts"].append(fr_part)
            else:
                contents.append({"role": "user", "parts": [fr_part]})
        else:
            parts = _gemini_parts(msg.get("content", ""))
            if role == "assistant" and isinstance(tcs := msg.get("tool_calls"), Sequence) and not any("functionCall" in p for p in parts):
                for tc in tcs:
                    if isinstance(tc, Mapping):
                        _cid, name, args_str = _extract_tool_call_fields(tc)
                        if name:
                            parts.append({"functionCall": {"name": name, "args": _loads_dict(args_str)}})
            if parts:
                contents.append({"role": "model" if role == "assistant" else "user", "parts": parts})
    gen_cfg: dict[str, Any] = {"maxOutputTokens": req.max_output_tokens}
    gen_cfg["thinkingConfig"] = (
        {"thinkingBudget": 0}
        if (not req.thinking or req.effort == "none")
        else ({"includeThoughts": True, "thinkingBudget": _GEMINI_THINKING_BUDGETS.get(req.effort, 4096)} if req.effort is not None else {"includeThoughts": True})
    )
    if json_schema is not None:
        gen_cfg.update({"responseMimeType": "application/json", "responseSchema": _gemini_clean_schema(json_schema)})
    body: dict[str, Any] = {"contents": contents, "generationConfig": gen_cfg}
    if req.system:
        body["systemInstruction"] = {"parts": [{"text": req.system}]}
    if decls := [{"name": n, "description": d, "parameters": s} for n, d, s in _tool_specs(req.tools)]:
        body["tools"] = [{"functionDeclarations": decls}]
    return BuiltHttpRequest("POST", url, _base_headers(extra_headers, **{"x-goog-api-key": api_key}), _raw_bytes(body))


_GEMINI_REFUSAL = frozenset({"SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"})
_GEMINI_SCHEMA_FAIL = frozenset({"MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL"})


class GeminiStreamDecoder:
    """Decode Gemini `:streamGenerateContent?alt=sse` with thoughtSignature passthrough."""

    def __init__(self) -> None:
        self._usage: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._stop: StopReason = "end"
        self._saw_tool = self._saw_terminal = self._ended = False
        self._call_seq = 0

    def decode(self, ev: SseEvent) -> list[LlmEvent]:
        if not ev.data.strip() or (obj := _parse_sse_json(ev.data, "gemini")) is None:
            return []
        if isinstance(err := obj.get("error"), dict):
            raise ProviderStreamError(f"gemini stream error: {err.get('message', '')}")
        if isinstance(um := obj.get("usageMetadata"), dict):
            out_tok = int(um.get("candidatesTokenCount") or 0) + int(um.get("thoughtsTokenCount") or 0)
            cache = int(um.get("cachedContentTokenCount") or 0)
            self._usage = (max(0, int(um.get("promptTokenCount") or 0) - cache), out_tok, cache, 0)
        if not (candidates := obj.get("candidates") or []):
            return []
        cand, out = candidates[0] or {}, []
        for part in (cand.get("content") or {}).get("parts") or []:
            if not isinstance(part, dict):
                continue
            has_sig = "thoughtSignature" in part or "thought_signature" in part
            raw_part = _raw_bytes(part) if (has_sig or part.get("thought") or "functionCall" in part) else None
            if part.get("thought"):
                out.append(LlmEvent(kind="thinking", text=_as_str(part.get("text", "")), raw=raw_part))
            elif isinstance(fc := part.get("functionCall"), dict):
                self._call_seq += 1
                self._saw_tool = True
                args = fc.get("args")
                out.append(LlmEvent(kind="tool_call", tool={"id": str(fc.get("id") or f"call_{self._call_seq}"), "name": str(fc.get("name", "")), "args": dict(args) if isinstance(args, Mapping) else {}}, raw=raw_part))
            elif "text" in part and ((text := _as_str(part.get("text", ""))) or has_sig):
                out.append(LlmEvent(kind="text", text=text, raw=raw_part))
            elif has_sig:
                out.append(LlmEvent(kind="thinking", text="", raw=raw_part))
        if (fr := cand.get("finishReason")) is not None:
            self._saw_terminal = True
            self._stop = "length" if fr == "MAX_TOKENS" else ("refusal" if fr in _GEMINI_REFUSAL else ("schema_failed" if fr in _GEMINI_SCHEMA_FAIL else (("tool_use" if self._saw_tool else "end") if fr == "STOP" else "truncated")))
        return out

    def finish(self) -> list[LlmEvent]:
        if self._ended:
            return []
        self._ended = True
        if not self._saw_terminal:
            return [LlmEvent(kind="end", usage=self._usage, stop="truncated")]
        if self._saw_tool and self._stop == "end":
            self._stop = "tool_use"
        return [LlmEvent(kind="end", usage=self._usage, stop=self._stop)]


_BUILDERS = {"anthropic": build_anthropic_request, "openai_responses": build_openai_responses_request, "openai_chat": build_openai_chat_request, "gemini": build_gemini_request, "chatgpt_plan": build_openai_responses_request}
_DECODERS = {"anthropic": AnthropicStreamDecoder, "openai_responses": OpenAIStreamDecoder, "openai_chat": OpenAIStreamDecoder, "gemini": GeminiStreamDecoder, "chatgpt_plan": OpenAIStreamDecoder}


def build_provider_request(
    kind: ProviderKind, req: LlmRequest, *, base_url: str, api_key: str, model: str,
    extra_headers: Mapping[str, str] | None = None, json_schema: Mapping[str, Any] | None = None,
) -> BuiltHttpRequest:
    if (builder := _BUILDERS.get(kind)) is None:
        raise ValueError(f"unsupported provider kind: {kind!r}")
    return builder(req, base_url=base_url, api_key=api_key, model=model, extra_headers=extra_headers, json_schema=json_schema)


def make_stream_decoder(kind: ProviderKind) -> ProviderStreamDecoder:
    if (cls := _DECODERS.get(kind)) is None:
        raise ValueError(f"unsupported provider kind: {kind!r}")
    return cls()
