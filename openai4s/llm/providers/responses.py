"""OpenAI Responses provider adapter."""

from __future__ import annotations

import os
from typing import Any

from ..chatgpt_plan import (
    PLAN_BASE,
    PLAN_PROVIDER,
    PlanAccessError,
    authorized_plan_model,
    clear_plan_catalog,
)
from ..messages import _responses_input
from ..models import LLMError
from ..tooling import _apply_responses_tools, _assistant_message, _normalized_tool_call
from ..transport import _BROWSER_UA
from ..usage import RawUsage


_PLAN_FAILURES = {
    "subscription_sharing_usage_limit_exceeded": "plan_usage_limit",
    "subscription_sharing_usage_unavailable": "plan_usage_unavailable",
}


def _chat_responses(
    messages,
    cfg,
    base,
    model,
    max_tokens,
    temperature,
    stop,
    on_delta=None,
    *,
    post_sse,
    tools=None,
    tool_choice=None,
    parallel_tool_calls=None,
) -> dict:
    """OpenAI Responses API (Codex `wire_api = responses`). Streams SSE:
    text arrives as `response.output_text.delta` events; usage on
    `response.completed`. System messages become `instructions`."""
    plan = cfg.provider == PLAN_PROVIDER
    namespace = "openscidesk" if plan else None
    if plan and base != PLAN_BASE:
        raise LLMError("ChatGPT plan access requires the official Responses endpoint")
    token = (
        authorized_plan_model(
            getattr(cfg, "oauth_data_dir", None),
            model,
            team_mode=getattr(cfg, "plan_team_mode", False),
        )
        if plan
        else cfg.api_key
    )
    url = f"{base.rstrip('/')}/responses"
    instructions, input_items = _responses_input(messages, namespace=namespace)
    if not input_items:
        input_items.append(
            {"role": "user", "content": [{"type": "input_text", "text": ""}]}
        )
    # The composer's explicit per-session level wins over the environment and
    # over the reviewer/default fallback, exactly as in the Chat Completions
    # adapter, so the two OpenAI wires cannot disagree about one selection.
    effort = (
        getattr(cfg, "reasoning_effort", None)
        or os.environ.get("OPENAI4S_LLM_REASONING_EFFORT")
        or ("low" if getattr(cfg, "review_profile_id", None) else "high")
    )
    payload: dict[str, Any] = {
        "model": model,
        "input": input_items,
        "include": ["reasoning.encrypted_content"],
        "store": False,
        "stream": True,
    }
    if not plan:
        payload["reasoning"] = {"effort": effort}
        if max_tokens is not None:
            payload["max_output_tokens"] = max_tokens
    elif getattr(cfg, "reasoning_effort", None):
        # A plan turn carries an effort only when the session explicitly chose
        # one; otherwise the subscription's own default governs the turn.
        payload["reasoning"] = {"effort": cfg.reasoning_effort}
    service_tier = getattr(cfg, "service_tier", None)
    if service_tier:
        payload["service_tier"] = service_tier
    if instructions:
        payload["instructions"] = instructions
    _apply_responses_tools(
        payload, tools or [], tool_choice, parallel_tool_calls, namespace=namespace
    )
    headers = {
        "Content-Type": "application/json",
        "User-Agent": os.environ.get("OPENAI4S_LLM_USER_AGENT", _BROWSER_UA),
        "Accept": "text/event-stream",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    text_parts: list[str] = []
    state: dict[str, Any] = {
        "usage": {},
        "error": None,
        "output": {},
        "completed_output": None,
        "response": None,
        "terminal": False,
    }

    def remember_item(index: Any, item: dict) -> None:
        try:
            key = int(index)
        except (TypeError, ValueError):
            key = len(state["output"])
        state["output"][key] = item

    def _on_event(evt: dict) -> bool | None:
        t = evt.get("type")
        if t == "response.output_text.delta":
            d = evt.get("delta") or ""
            if d:
                text_parts.append(d)
                if on_delta:
                    try:
                        on_delta(d)
                    except LLMError:
                        raise
                    except Exception:  # noqa: BLE001 - a UI callback must not kill the stream
                        pass
        elif t in ("response.output_item.added", "response.output_item.done"):
            item = evt.get("item") or {}
            remember_item(evt.get("output_index"), item)
            if item.get("type") == "message" and not text_parts:
                for part in item.get("content") or []:
                    if part.get("text"):
                        text_parts.append(part["text"])
        elif t in {
            "response.function_call_arguments.delta",
            "response.custom_tool_call_input.delta",
        }:
            custom = t == "response.custom_tool_call_input.delta"
            field = "input" if custom else "arguments"
            index = evt.get("output_index")
            try:
                key = int(index)
            except (TypeError, ValueError):
                key = len(state["output"])
            item = state["output"].setdefault(
                key,
                {
                    "type": "custom_tool_call" if custom else "function_call",
                    "id": evt.get("item_id"),
                    "call_id": evt.get("call_id"),
                    "name": evt.get("name", ""),
                    field: "",
                },
            )
            item[field] = (item.get(field) or "") + (evt.get("delta") or "")
        elif t in {
            "response.function_call_arguments.done",
            "response.custom_tool_call_input.done",
        }:
            custom = t == "response.custom_tool_call_input.done"
            field = "input" if custom else "arguments"
            index = evt.get("output_index")
            try:
                key = int(index)
            except (TypeError, ValueError):
                key = len(state["output"])
            item = state["output"].setdefault(
                key, {"type": "custom_tool_call" if custom else "function_call"}
            )
            for field, source in (
                ("id", "item_id"),
                ("call_id", "call_id"),
                ("name", "name"),
                ("namespace", "namespace"),
                (field, field),
            ):
                if evt.get(source) is not None:
                    item[field] = evt[source]
        elif t == "response.completed":
            response = evt.get("response") or {}
            state["response"] = response
            state["terminal"] = True
            if isinstance(response.get("output"), list):
                state["completed_output"] = response["output"]
            u = response.get("usage") or {}
            # Preserve the native detail objects here; the provider-neutral
            # client maps them after the wire call.  Flattening at this layer
            # would discard cached/reasoning counters before normalization.
            # Stated, not inherited: every sibling branch below builds a
            # RawUsage with an explicit `final`.
            state["usage"] = RawUsage(u, final=True)
            return True
        elif t == "response.incomplete":
            response = evt.get("response") or {}
            details = response.get("incomplete_details") or {}
            reason = details.get("reason") or "unknown reason"
            state["usage"] = RawUsage(response.get("usage"), final=True)
            state["error"] = f"response incomplete: {reason}"
            return True
        elif t in ("response.failed", "response.error", "error"):
            resp = evt.get("response") or evt
            state["usage"] = RawUsage(
                resp.get("usage") if isinstance(resp, dict) else None,
                final=t == "response.failed",
            )
            err = (resp.get("error") or {}) if isinstance(resp, dict) else {}
            # a flat `error` event carries `message` at the top level, while
            # response.failed nests it under response.error
            code = err.get("code") or evt.get("code")
            if plan:
                state["error"] = _PLAN_FAILURES.get(
                    str(code), "ChatGPT plan inference failed"
                )
            else:
                state["error"] = (
                    err.get("message") or evt.get("message") or str(evt)[:400]
                )
            return True

    # Idle timeout stays distinct from the logical call's shared total deadline.
    timeout = cfg.timeout_s
    try:
        post_sse(url, payload, headers, timeout, _on_event)
        if plan and state["error"] in _PLAN_FAILURES.values():
            raise PlanAccessError(state["error"])
        if state["error"]:
            raise LLMError(f"responses API error: {state['error']}")
        if not state["terminal"]:
            raise LLMError("Responses stream ended before response.completed")
    except LLMError as error:
        code = getattr(error, "error_code", None)
        state_code = _PLAN_FAILURES.get(code) if plan else None
        if plan and state_code is None and getattr(error, "status", None) in (401, 403):
            clear_plan_catalog()
            state_code = "reauthorization_required"
        if state_code:
            error = PlanAccessError(state_code)
        error.usage = (
            state["usage"]
            if isinstance(state["usage"], RawUsage)
            else RawUsage(state["usage"], final=state["terminal"])
        )
        raise error from None
    output = state["completed_output"]
    if not isinstance(output, list):
        output = [state["output"][i] for i in sorted(state["output"])]
    if not text_parts:
        for item in output:
            if item.get("type") != "message":
                continue
            for part in item.get("content") or ():
                if part.get("text"):
                    text_parts.append(part["text"])
    calls: list[dict] = []
    for ordinal, item in enumerate(
        item
        for item in output
        if item.get("type") == "function_call"
        or (plan and item.get("type") == "custom_tool_call")
    ):
        provider_meta = {
            key: value
            for key, value in item.items()
            if key not in ("type", "call_id", "name", "arguments", "id")
        }
        if item.get("id") is not None:
            provider_meta["item_id"] = item["id"]
        arguments = item.get("arguments", "")
        name = item.get("name")
        if plan and item.get("namespace") not in (None, "", namespace):
            raise LLMError("ChatGPT plan returned an unknown tool namespace")
        if item.get("type") == "custom_tool_call":
            tool_input = item.get("input", "")
            provider_meta.update(tool_type="custom", input=tool_input)
            arguments = {"input": tool_input}
        calls.append(
            _normalized_tool_call(
                provider="responses",
                ordinal=ordinal,
                name=name,
                arguments=arguments,
                wire_id=item.get("call_id"),
                provider_meta=provider_meta,
            )
        )
    content = "".join(text_parts)
    response = state["response"] or {}
    provider_finish = response.get("status") or "completed"
    wire_state = {"responses_output": output}
    return {
        "content": content,
        "reasoning": None,
        "usage": state["usage"],
        "finish_reason": "tool_calls" if calls else "stop",
        "provider_finish_reason": provider_finish,
        "tool_calls": calls,
        "assistant_message": _assistant_message(content, calls, wire_state),
        "wire_state": wire_state,
        "raw": None,
    }
