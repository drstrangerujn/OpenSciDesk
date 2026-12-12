"""OpenAI Responses provider adapter."""

from __future__ import annotations

import json
import os
import re
from typing import Any

from ..chatgpt_plan import (
    PLAN_BASE,
    PLAN_PROVIDER,
    PlanAccessError,
    authorized_plan_model,
    clear_plan_catalog,
    plan_catalog_meta,
)
from ..messages import _responses_input
from ..models import LLMError, TransportError
from ..tooling import _apply_responses_tools, _assistant_message, _normalized_tool_call
from ..transport import _BROWSER_UA, apply_opencode_headers, bind_call_context
from ..usage import RawUsage
from .openai import _official_openai_host


_PLAN_FAILURES = {
    "subscription_sharing_usage_limit_exceeded": "plan_usage_limit",
    "subscription_sharing_usage_unavailable": "plan_usage_unavailable",
}

_CJK_RUN_RE = re.compile(
    "[\u1100-\u11ff\u3000-\u303f\u3040-\u30ff\u3100-\u312f\u3130-\u318f"
    "\u31a0-\u31bf\u3400-\u4dbf\u4e00-\u9fff\ua960-\ua97f\uac00-\ud7af"
    "\ud7b0-\ud7ff\uf900-\ufaff\uff00-\uffef\U00020000-\U0003ffff]+"
)


def _count_stream_chars(text: str) -> tuple[int, int]:
    cjk = sum(match.end() - match.start() for match in _CJK_RUN_RE.finditer(text))
    return cjk, len(text) - cjk


def _stream_tokens(cjk: int, other: int) -> int:
    return cjk + ((other + 3) // 4)


def _trim_delta_to_budget(
    text: str, cur_cjk: int, cur_other: int, cap: int
) -> tuple[str, int, int, bool]:
    """Fit as much of ``text`` within ``cap`` output tokens as possible."""
    if not text:
        return "", cur_cjk, cur_other, False
    d_cjk, d_other = _count_stream_chars(text)
    next_cjk, next_other = cur_cjk + d_cjk, cur_other + d_other
    if _stream_tokens(next_cjk, next_other) <= cap:
        return text, next_cjk, next_other, False
    out_chars: list[str] = []
    cjk, other = cur_cjk, cur_other
    for ch in text:
        step_cjk = 1 if _CJK_RUN_RE.match(ch) else 0
        step_other = 0 if step_cjk else 1
        if _stream_tokens(cjk + step_cjk, other + step_other) > cap:
            return "".join(out_chars), cjk, other, True
        out_chars.append(ch)
        cjk += step_cjk
        other += step_other
    return "".join(out_chars), cjk, other, False


def _summary_refused(error: TransportError) -> bool:
    if error.status != 400 or error.output_committed:
        return False
    try:
        body = json.loads(error.body or "")
    except (ValueError, TypeError):
        body = error.body
    detail = body.get("error", body) if isinstance(body, dict) else body
    if isinstance(detail, dict):
        param = str(detail.get("param") or "").strip().lower()
        if param in ("reasoning.summary", "summary"):
            return True
        if param and param != "reasoning":
            return False
        detail = detail.get("message") or detail.get("detail")
    if not isinstance(detail, str):
        return False
    subject = r"(?:reasoning[. ]summar(?:y|ies)|summary)"
    return bool(
        re.search(
            rf"(?:unsupported|unknown|unrecognized) (?:parameter[:\s]+)?[`'\"]?{subject}\b"
            rf"|\b{subject}\b.{{0,48}}(?:not supported|unsupported)",
            detail,
            re.IGNORECASE,
        )
    )


def _chat_responses(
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
    else:
        # ChatGPT Plan Responses API forbids `max_output_tokens` on the wire; when
        # `max_tokens` is positive, _chat_responses enforces it client-side by
        # aborting SSE streams at the output budget and flagging hidden-reasoning overruns.
        if getattr(cfg, "reasoning_effort", None):
            # A plan turn carries an effort only when the session explicitly chose
            # one; otherwise the subscription's own default governs the turn.
            payload["reasoning"] = {"effort": cfg.reasoning_effort}
        elif getattr(cfg, "review_profile_id", None):
            # Independent reviewer calls on a ChatGPT subscription prefer a low
            # reasoning effort when the catalog advertises support, saving
            # subscription quota without risking HTTP 400 on fixed-effort models.
            meta = plan_catalog_meta(token).get(model, {})
            supported = {
                str(item.get("effort") or "").strip().lower()
                for item in (meta.get("supported_reasoning_levels") or ())
                if isinstance(item, dict)
            }
            for preferred in ("low", "minimal", "medium"):
                if preferred in supported:
                    payload["reasoning"] = {"effort": preferred}
                    break
    official = _official_openai_host(base, allow_chatgpt=True)
    if getattr(cfg, "prompt_cache_key", None) and (plan or official):
        payload["prompt_cache_key"] = cfg.prompt_cache_key
    if (
        not getattr(cfg, "review_profile_id", None)
        and (plan or official or "reasoning" in payload)
    ) and os.environ.get(
        "OPENAI4S_LLM_REASONING_SUMMARY", "auto"
    ).strip().lower() not in ("0", "false", "no", "off"):
        payload.setdefault("reasoning", {})["summary"] = "auto"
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
    if not plan:
        apply_opencode_headers(base, headers, cfg)
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    plan_output_cap = (
        max_tokens
        if (
            plan
            and isinstance(max_tokens, int)
            and not isinstance(max_tokens, bool)
            and max_tokens > 0
        )
        else None
    )
    stream_cjk = 0
    stream_other = 0
    state: dict[str, Any] = {
        "usage": {},
        "error": None,
        "output": {},
        "completed_output": None,
        "response": None,
        "terminal": False,
        "output_budget_capped": False,
    }

    def remember_item(index: Any, item: dict) -> None:
        try:
            key = int(index)
        except (TypeError, ValueError):
            key = len(state["output"])
        state["output"][key] = item

    received_event = False

    def _on_event(evt: dict) -> bool | None:
        nonlocal received_event, stream_cjk, stream_other
        if state["output_budget_capped"]:
            return True
        received_event = True
        t = evt.get("type")
        if t == "response.output_text.delta":
            d = evt.get("delta") or ""
            if d:
                if plan_output_cap is not None:
                    d, stream_cjk, stream_other, exceeded = _trim_delta_to_budget(
                        d, stream_cjk, stream_other, plan_output_cap
                    )
                else:
                    exceeded = False
                if d:
                    text_parts.append(d)
                    if on_delta:
                        try:
                            on_delta(d)
                        except LLMError:
                            raise
                        except Exception:  # noqa: BLE001 - a UI callback must not kill the stream
                            pass
                if exceeded:
                    state["output_budget_capped"] = True
                    state["terminal"] = True
                    return True
        elif t in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
            d = evt.get("delta") or ""
            if d:
                if plan_output_cap is not None:
                    d, stream_cjk, stream_other, exceeded = _trim_delta_to_budget(
                        d, stream_cjk, stream_other, plan_output_cap
                    )
                else:
                    exceeded = False
                if d:
                    reasoning_parts.append(d)
                    if on_reasoning:
                        try:
                            on_reasoning(d)
                        except LLMError:
                            raise
                        except Exception:  # noqa: BLE001 - a UI callback must not kill the stream
                            pass
                if exceeded:
                    state["output_budget_capped"] = True
                    state["terminal"] = True
                    return True
        elif t in ("response.output_item.added", "response.output_item.done"):
            item = evt.get("item") or {}
            index = evt.get("output_index")
            try:
                key = int(index)
            except (TypeError, ValueError):
                key = len(state["output"])
            existing = state["output"].get(key)
            if plan_output_cap is not None:
                itype = item.get("type")
                if itype in ("function_call", "custom_tool_call"):
                    arg_field = "input" if itype == "custom_tool_call" else "arguments"
                    prev_len = (
                        len(str(existing.get(arg_field) or ""))
                        if isinstance(existing, dict)
                        else 0
                    )
                    full_val = str(item.get(arg_field) or "")
                    if len(full_val) > prev_len:
                        d_cjk, d_other = _count_stream_chars(full_val[prev_len:])
                        if (
                            _stream_tokens(stream_cjk + d_cjk, stream_other + d_other)
                            > plan_output_cap
                        ):
                            state["output_budget_capped"] = True
                            state["terminal"] = True
                            return True
                        stream_cjk += d_cjk
                        stream_other += d_other
                elif itype == "reasoning" and not reasoning_parts:
                    for part in item.get("summary") or ():
                        if isinstance(part, dict) and part.get("text"):
                            r_text, stream_cjk, stream_other, exceeded = (
                                _trim_delta_to_budget(
                                    str(part["text"]),
                                    stream_cjk,
                                    stream_other,
                                    plan_output_cap,
                                )
                            )
                            if r_text:
                                reasoning_parts.append(r_text)
                            if exceeded:
                                state["output_budget_capped"] = True
                                state["terminal"] = True
                                return True
            remember_item(index, item)
            if item.get("type") == "message" and not text_parts:
                for part in item.get("content") or []:
                    if part.get("text"):
                        part_text = str(part["text"])
                        if plan_output_cap is not None:
                            part_text, stream_cjk, stream_other, exceeded = (
                                _trim_delta_to_budget(
                                    part_text, stream_cjk, stream_other, plan_output_cap
                                )
                            )
                        else:
                            exceeded = False
                        if part_text:
                            text_parts.append(part_text)
                        if exceeded:
                            state["output_budget_capped"] = True
                            state["terminal"] = True
                            return True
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
            chunk = evt.get("delta") or ""
            if plan_output_cap is not None and chunk:
                d_cjk, d_other = _count_stream_chars(chunk)
                if _stream_tokens(stream_cjk + d_cjk, stream_other + d_other) > plan_output_cap:
                    state["output_budget_capped"] = True
                    state["terminal"] = True
                    return True
                stream_cjk += d_cjk
                stream_other += d_other
            item[field] = (item.get(field) or "") + chunk
        elif t in {
            "response.function_call_arguments.done",
            "response.custom_tool_call_input.done",
        }:
            custom = t == "response.custom_tool_call_input.done"
            arg_field = "input" if custom else "arguments"
            index = evt.get("output_index")
            try:
                key = int(index)
            except (TypeError, ValueError):
                key = len(state["output"])
            item = state["output"].setdefault(
                key, {"type": "custom_tool_call" if custom else "function_call"}
            )
            if plan_output_cap is not None and not item.get(arg_field) and evt.get(arg_field):
                d_cjk, d_other = _count_stream_chars(str(evt[arg_field]))
                if _stream_tokens(stream_cjk + d_cjk, stream_other + d_other) > plan_output_cap:
                    state["output_budget_capped"] = True
                    state["terminal"] = True
                    return True
                stream_cjk += d_cjk
                stream_other += d_other
            for target_field, source in (
                ("id", "item_id"),
                ("call_id", "call_id"),
                ("name", "name"),
                ("namespace", "namespace"),
                (arg_field, arg_field),
            ):
                if evt.get(source) is not None:
                    item[target_field] = evt[source]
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
        try:
            post_sse(url, payload, headers, timeout, _on_event)
        except TransportError as error:
            if (
                "summary" not in payload.get("reasoning", {})
                or received_event
                or not _summary_refused(error)
            ):
                raise
            fallback = dict(payload)
            reasoning = dict(fallback.pop("reasoning"))
            del reasoning["summary"]
            if reasoning:
                fallback["reasoning"] = reasoning
            retry = bind_call_context(post_sse, max_attempts=1)
            retry(url, fallback, headers, timeout, _on_event)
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
                    part_text = str(part["text"])
                    if plan_output_cap is not None:
                        part_text, stream_cjk, stream_other, exceeded = (
                            _trim_delta_to_budget(
                                part_text, stream_cjk, stream_other, plan_output_cap
                            )
                        )
                        if part_text:
                            text_parts.append(part_text)
                        if exceeded:
                            state["output_budget_capped"] = True
                            break
                    else:
                        text_parts.append(part["text"])
            if state["output_budget_capped"]:
                break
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
    if not reasoning_parts:
        for item in output:
            if item.get("type") != "reasoning":
                continue
            for part in item.get("summary") or ():
                if isinstance(part, dict) and part.get("text"):
                    part_text = str(part["text"])
                    if plan_output_cap is not None:
                        part_text, stream_cjk, stream_other, exceeded = (
                            _trim_delta_to_budget(
                                part_text, stream_cjk, stream_other, plan_output_cap
                            )
                        )
                        if part_text:
                            reasoning_parts.append(part_text)
                        if exceeded:
                            state["output_budget_capped"] = True
                            break
                    else:
                        reasoning_parts.append(part_text)
            if state["output_budget_capped"]:
                break
    content = "".join(text_parts)
    response = state["response"] or {}
    provider_finish = response.get("status") or "completed"
    if plan_output_cap is not None and not state["output_budget_capped"]:
        tot_cjk, tot_other = _count_stream_chars(content)
        if reasoning_parts:
            r_cjk, r_other = _count_stream_chars("".join(reasoning_parts))
            tot_cjk += r_cjk
            tot_other += r_other
        for call in calls:
            raw_arg = call.get("raw_arguments")
            if not isinstance(raw_arg, str) or not raw_arg:
                raw_arg = json.dumps(call.get("arguments") or "", ensure_ascii=False)
            c_cjk, c_other = _count_stream_chars(raw_arg)
            tot_cjk += c_cjk
            tot_other += c_other
        if _stream_tokens(tot_cjk, tot_other) > plan_output_cap:
            state["output_budget_capped"] = True
            content, _, _, _ = _trim_delta_to_budget(content, 0, 0, plan_output_cap)
    finish_reason = "tool_calls" if calls else "stop"
    if state["output_budget_capped"]:
        calls = []
        finish_reason = "token_limit"
        provider_finish = "max_output_tokens"
    elif plan_output_cap is not None and not getattr(cfg, "review_profile_id", None):
        usage_map = state["usage"]
        measured_out = (
            usage_map.get("output_tokens", usage_map.get("completion_tokens"))
            if isinstance(usage_map, dict)
            else None
        )
        if type(measured_out) is int and measured_out > plan_output_cap:
            calls = []
            finish_reason = "token_limit"
    wire_state = {"responses_output": output}
    return {
        "content": content,
        "reasoning": "".join(reasoning_parts) or None,
        "usage": state["usage"],
        "finish_reason": finish_reason,
        "provider_finish_reason": provider_finish,
        "tool_calls": calls,
        "assistant_message": _assistant_message(content, calls, wire_state),
        "wire_state": wire_state,
        "raw": None,
    }
