"""Gemini generateContent provider adapter."""

from __future__ import annotations

import re
from typing import Any

from ..messages import _gemini_contents
from ..models import LLMError, ReplyBlockedError
from ..tooling import _apply_gemini_tools, _assistant_message, _normalized_tool_call
from ..transport import apply_opencode_headers

#: Finish reasons that leave an ordinary, if empty, reply: thinking used up the
#: output limit, the model had nothing to add, or it garbled a tool call. The
#: turn loop asks again, and explains itself when it gives up.
_EMPTY_REPLY_REASONS = frozenset({"MAX_TOKENS", "STOP", "MALFORMED_FUNCTION_CALL"})


def _candidate(body: Any) -> dict:
    """The first candidate with a ``content.parts`` list, empty if it had none."""

    candidates = body.get("candidates") if isinstance(body, dict) else None
    first = candidates[0] if isinstance(candidates, list) and candidates else {}
    if not isinstance(first, dict):
        raise LLMError("Gemini returned a reply without a readable candidate")
    content = first.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    if isinstance(parts, list) and all(isinstance(part, dict) for part in parts):
        return first
    reason = first.get("finishReason")
    if parts is None and reason in _EMPTY_REPLY_REASONS:
        return {**first, "content": {"role": "model", "parts": []}}
    if not reason and isinstance(body, dict):
        feedback = body.get("promptFeedback")
        reason = feedback.get("blockReason") if isinstance(feedback, dict) else None
    if parts is None and reason and re.fullmatch(r"[A-Z_]{1,60}", str(reason)):
        raise ReplyBlockedError(
            f"Gemini withheld its reply (reason: {reason}). Rephrase the request "
            "or choose another model."
        )
    raise LLMError("Gemini returned a reply without any content")


def _chat_gemini(
    messages,
    cfg,
    base,
    model,
    max_tokens,
    temperature,
    stop,
    on_delta=None,
    *,
    tools=None,
    tool_choice=None,
    parallel_tool_calls=None,
    post_json,
) -> dict:
    trimmed = base.rstrip("/")
    url = (
        f"{trimmed}/models/{model}:generateContent"
        if trimmed.endswith("/v1beta")
        else f"{trimmed}/v1beta/models/{model}:generateContent"
    )
    system_txt, contents = _gemini_contents(messages, model=model)
    payload: dict[str, Any] = {
        "contents": contents,
        "generationConfig": {
            "maxOutputTokens": max_tokens or cfg.max_tokens,
            "temperature": cfg.temperature if temperature is None else temperature,
        },
    }
    if system_txt:
        payload["systemInstruction"] = {"parts": [{"text": system_txt}]}
    if stop:
        payload["generationConfig"]["stopSequences"] = stop
    _apply_gemini_tools(payload, tools or [], tool_choice, parallel_tool_calls)
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": cfg.api_key,
    }
    apply_opencode_headers(base, headers, cfg)
    body = post_json(url, payload, headers, cfg.timeout_s)
    cand = _candidate(body)
    raw_content = cand["content"]
    parts = raw_content["parts"]
    text = "".join(str(p.get("text") or "") for p in parts)
    calls: list[dict] = []
    for ordinal, part in enumerate(p for p in parts if p.get("functionCall")):
        function = part["functionCall"]
        meta = {k: v for k, v in part.items() if k != "functionCall"}
        calls.append(
            _normalized_tool_call(
                provider="gemini",
                ordinal=ordinal,
                name=function.get("name"),
                arguments=function.get("args", {}),
                wire_id=function.get("id"),
                provider_meta=meta,
            )
        )
    provider_finish = cand.get("finishReason")
    # Gemini refuses a history turn without parts.
    wire_state = {"gemini_content": raw_content} if parts else {}
    return {
        "content": text,
        "reasoning": None,
        "usage": body.get("usageMetadata", {}),
        "finish_reason": "tool_calls" if calls else provider_finish,
        "provider_finish_reason": provider_finish,
        "tool_calls": calls,
        "assistant_message": _assistant_message(text, calls, wire_state),
        "wire_state": wire_state,
        "raw": body,
    }
