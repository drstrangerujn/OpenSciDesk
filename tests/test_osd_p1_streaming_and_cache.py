"""Phase 1 P1-2 tests: incremental prose flush, reasoning_chunk streaming, and stable system prompt."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from openai4s.agent.engine import AgentEngine
from openai4s.agent.events import ReasoningDelta, TurnStarted
from openai4s.agent.models import ExecutionOutcome, ModelReply
from openai4s.agent.runtime import ChatModel
from openai4s.config import Config, LLMConfig
from openai4s.llm import chat as facade_chat
from openai4s.llm.models import TransportError
from openai4s.llm.providers.anthropic import _chat_anthropic
from openai4s.llm.providers.openai import _chat_openai
from openai4s.llm.providers.responses import _chat_responses
from openai4s.server import gateway as gateway_mod
from openai4s.server.agent_run import ProseStreamer, WebEventSink
from openai4s.store import Store
from openscidesk.migration.evidence_memory import EvidenceMemory
from openscidesk.prompt_synthesis import (
    build_session_context_addendum,
    build_turn_memory_addendum,
)


def test_prose_streamer_flushes_non_fence_partial_tokens_without_newline():
    sent: list[dict] = []
    streamer = ProseStreamer(sent.append, "frame-1", before_first_action=True)

    streamer.feed("Hello ")
    streamer.feed("world")
    assert "".join(e["chunk"] for e in sent) == "Hello world"

    sent.clear()
    streamer.feed("!\n```python\nprint(1)\n```\nTrailing ignored")
    assert "".join(e["chunk"] for e in sent) == "!\n"
    sent.clear()
    streamer.finalize()
    assert sent == []


def test_prose_streamer_waits_only_for_ambiguous_backtick_prefixes():
    sent: list[dict] = []
    streamer = ProseStreamer(sent.append, "frame-1")

    streamer.feed("  ``")
    assert sent == []
    streamer.feed("inline`` code")
    assert "".join(e["chunk"] for e in sent) == "  ``inline`` code"


def test_providers_emit_live_reasoning_deltas_across_all_wires():
    cfg = LLMConfig(provider="openai", api_key="k", model="gpt-5.2")

    # 1. OpenAI Chat Completions stream
    openai_reasoning: list[str] = []
    openai_text: list[str] = []

    def fake_openai_sse(url, payload, headers, timeout, on_event):
        on_event({"choices": [{"delta": {"reasoning_content": "think-1 "}}]})
        on_event({"choices": [{"delta": {"reasoning": "think-2"}}]})
        on_event({"choices": [{"delta": {"content": "answer"}, "finish_reason": "stop"}], "usage": {"total_tokens": 3}})

    res_oa = _chat_openai(
        [{"role": "user", "content": "hi"}],
        cfg,
        "https://api.openai.com/v1",
        "gpt-5.2",
        100,
        None,
        None,
        on_delta=openai_text.append,
        on_reasoning=openai_reasoning.append,
        post_json=lambda *a, **k: {},
        post_sse=fake_openai_sse,
    )
    assert openai_reasoning == ["think-1 ", "think-2"]
    assert res_oa["reasoning"] == "think-1 think-2"
    assert res_oa["content"] == "answer"

    # 2. Responses API stream
    resp_reasoning: list[str] = []
    resp_text: list[str] = []

    def fake_resp_sse(url, payload, headers, timeout, on_event):
        on_event({"type": "response.reasoning_summary_text.delta", "delta": "plan-a "})
        on_event({"type": "response.output_text.delta", "delta": "done"})
        on_event({"type": "response.completed", "response": {"status": "completed", "output": [], "usage": {"total_tokens": 5}}})

    res_rp = _chat_responses(
        [{"role": "user", "content": "hi"}],
        cfg,
        "https://api.openai.com/v1",
        "gpt-5.2",
        100,
        None,
        None,
        on_delta=resp_text.append,
        on_reasoning=resp_reasoning.append,
        post_sse=fake_resp_sse,
    )
    assert resp_reasoning == ["plan-a "]
    assert res_rp["reasoning"] == "plan-a "
    assert res_rp["content"] == "done"

    # 3. Anthropic Messages stream
    ant_reasoning: list[str] = []
    ant_text: list[str] = []

    def fake_ant_sse(url, payload, headers, timeout, on_event):
        on_event({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "step-1 "}})
        on_event({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "step-2"}})
        on_event({"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}})
        on_event({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "ok"}})
        on_event({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}})
        on_event({"type": "message_stop"})

    ant_cfg = LLMConfig(provider="claude", api_key="k", model="claude-sonnet-4-20250514")
    res_an = _chat_anthropic(
        [{"role": "user", "content": "hi"}],
        ant_cfg,
        "https://api.anthropic.com",
        "claude-sonnet-4-20250514",
        100,
        None,
        None,
        on_delta=ant_text.append,
        on_reasoning=ant_reasoning.append,
        post_json=lambda *a, **k: {},
        post_sse=fake_ant_sse,
    )
    assert ant_reasoning == ["step-1 ", "step-2"]
    assert res_an["reasoning"] == "step-1 step-2"
    assert res_an["content"] == "ok"


def test_chat_model_and_web_event_sink_project_reasoning_ephemerally():
    sent: list[dict] = []
    visible: list[dict] = []
    sink = WebEventSink(sent.append, "frame-r", visible, lambda _u: None)

    def chat_with_reasoning(messages, cfg, *, on_delta=None, on_reasoning=None, **_kw):
        assert callable(on_delta) and callable(on_reasoning)
        on_reasoning("checking assumptions... ")
        on_delta("Final answer.")
        return {"content": "Final answer.", "reasoning": "checking assumptions... ", "usage": {}}

    class _NoExec:
        def execute(self, action, reply, state):
            return ExecutionOutcome(stop_reason="stop", completion={"ok": True})

    engine = AgentEngine(
        ChatModel(LLMConfig(provider="deepseek", api_key="k"), chat_with_reasoning, stream=True),
        _NoExec(),
        event_sink=sink,
        max_turns=2,
    )
    engine.run([{"role": "user", "content": "hi"}])

    reasoning_events = [e for e in sent if e.get("type") == "reasoning_chunk"]
    text_events = [e for e in sent if e.get("type") == "text_chunk"]
    assert [e["chunk"] for e in reasoning_events] == ["checking assumptions... "]
    assert "".join(e["chunk"] for e in text_events) == "Final answer."
    assert [b["text"] for b in visible] == ["Final answer."]


def test_messages_zero_stays_byte_stable_across_turns_with_memory_recall(
    monkeypatch, tmp_path
):
    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="k", model="deepseek-chat"),
        max_turns=3,
    )
    runner = gateway_mod.SessionRunner(cfg, SimpleNamespace(emitter=lambda _fid: lambda _e: None))
    pid = runner.store.create_project(name="Cache Project")["project_id"]
    sid = runner.store.new_frame(kind="turn", name="Cache Sess", project_id=pid)

    mem = EvidenceMemory(tmp_path)
    mem.add_memory(project_id=pid, body="marker-alpha normalized TPM", evidence_tier="observed")
    mem.add_memory(project_id=pid, body="marker-beta DESeq2 FDR < 0.05", evidence_tier="observed")

    seen_cache_keys: list[str | None] = []
    seen_system_prompts: list[str] = []
    seen_user_prompts: list[str] = []

    def fake_chat(messages, llm_cfg, on_delta=None, **_kw):
        idx = len(seen_system_prompts) + 1
        seen_cache_keys.append(llm_cfg.prompt_cache_key)
        seen_system_prompts.append(str(messages[0]["content"]))
        seen_user_prompts.append(str(messages[-1]["content"]))
        call = {
            "id": f"fin-{idx}",
            "wire_id": f"fin-{idx}",
            "name": "finalize_response",
            "ordinal": 0,
            "raw_arguments": '{"summary":"noted","completion_bullets":["noted"]}',
            "arguments": {"summary": "noted", "completion_bullets": ["noted"]},
            "parse_error": None,
            "provider_meta": {"provider": "test"},
        }
        return {
            "content": "",
            "usage": {"input_tokens": 10, "output_tokens": 5},
            "tool_calls": [call],
            "assistant_message": {"role": "assistant", "content": "", "tool_calls": [call]},
        }

    monkeypatch.setattr(gateway_mod, "chat", fake_chat)
    monkeypatch.setattr(runner, "_spawn_title_summary", lambda *args, **kwargs: None)

    r1 = runner.run_message(sid, "default", "Check marker-alpha")
    r2 = runner.run_message(sid, "default", "Check marker-beta")
    assert r1["status"] == "completed" and r2["status"] == "completed"
    assert len(seen_cache_keys) == 2
    expected_digest = hashlib.sha256(f"{sid}|{seen_system_prompts[0]}".encode()).hexdigest()
    assert seen_cache_keys == [f"osd-{expected_digest[:24]}"] * 2
    assert len(seen_system_prompts) == 2
    assert seen_system_prompts[0] == seen_system_prompts[1]
    assert "marker-alpha" not in seen_system_prompts[0]
    assert "marker-beta" not in seen_system_prompts[1]
    assert "marker-alpha" in seen_user_prompts[0]
    assert "marker-beta" in seen_user_prompts[1]
    # Persisted DB user messages must stay clean without injected recall wrapper
    stored_users = [
        m["content"] for m in runner.store.list_messages(sid) if m["role"] == "user"
    ]
    assert stored_users == ["Check marker-alpha", "Check marker-beta"]
    runner.close()


@pytest.mark.stubbed_backend
@pytest.mark.parametrize("wire", ["chat", "stream_chat", "responses"])
@pytest.mark.parametrize(
    "base,chat_key,responses_key",
    [
        ("https://openai.com/v1", False, False),
        ("https://sub.openai.com/v1", False, False),
        ("https://api.openai.com/v1", True, True),
        ("https://chatgpt.com/v1", False, True),
        ("https://sub.chatgpt.com/v1", False, False),
        ("https://api.chatgpt.com/v1", False, False),
        ("https://fakeopenai.com/v1", False, False),
        ("https://openai.com.proxy.test/chatgpt.com", False, False),
        ("https://api.openai.com@proxy.test/v1", False, False),
    ],
)
def test_cache_key_on_official_wire_hosts(monkeypatch, wire, base, chat_key, responses_key):
    cfg = LLMConfig(prompt_cache_key="frame-key")
    captured = []

    def post_json(url, payload, headers, timeout):
        captured.append(payload)
        return {"choices": [{"message": {"content": "ok"}}]}

    def post_sse(url, payload, headers, timeout, on_event):
        captured.append(payload)
        if wire == "responses":
            on_event({"type": "response.completed", "response": {"output": []}})
        else:
            on_event({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]})

    monkeypatch.setenv("OPENAI4S_LLM_STREAM", "1")
    args = ([], cfg, base, "model", 100, None, None)
    if wire == "responses":
        _chat_responses(*args, post_sse=post_sse)
        expected = responses_key
    else:
        on_delta = (lambda _piece: None) if wire == "stream_chat" else None
        _chat_openai(*args, post_json=post_json, post_sse=post_sse, on_delta=on_delta)
        expected = chat_key
    (payload,) = captured
    if expected:
        assert payload["prompt_cache_key"] == "frame-key"
    else:
        assert "prompt_cache_key" not in payload


@pytest.mark.stubbed_backend
@pytest.mark.parametrize("value", ["0", "False", "no", " OFF "])
def test_responses_summary_opt_out_retains_effort(monkeypatch, value):
    monkeypatch.setenv("OPENAI4S_LLM_REASONING_SUMMARY", value)
    cfg = LLMConfig(reasoning_effort="medium")

    def post(url, payload, headers, timeout, on_event):
        assert payload["reasoning"] == {"effort": "medium"}
        assert "prompt_cache_key" not in payload
        on_event({"type": "response.completed"})

    _chat_responses([], cfg, "https://api.openai.com/v1", "model", 100, None, None, post_sse=post)


@pytest.mark.stubbed_backend
@pytest.mark.parametrize(
    "status,param,partial,second_refusal,attempts",
    [
        (400, "reasoning.summary", False, False, 2),
        (400, "reasoning.summary", False, True, 2),
        (400, "reasoning.summary", True, False, 1),
        (400, "tools", False, False, 1),
        (403, "reasoning.summary", False, False, 1),
    ],
)
def test_responses_summary_fallback(monkeypatch, status, param, partial, second_refusal, attempts):
    monkeypatch.delenv("OPENAI4S_LLM_REASONING_SUMMARY", raising=False)
    cfg = LLMConfig(reasoning_effort="low", prompt_cache_key="frame-key")
    captured = []
    deltas = []

    def post(url, payload, headers, timeout, on_event, *, max_attempts=None):
        captured.append(payload)
        if len(captured) == 1 or second_refusal:
            if partial:
                on_event({"type": "response.output_text.delta", "delta": "partial"})
            raise TransportError(
                "invalid parameter",
                status=status,
                body=json.dumps({"error": {"code": "unsupported_parameter", "param": param}}),
            )
        assert max_attempts == 1
        on_event({"type": "response.completed"})

    def run():
        return _chat_responses(
            [], cfg, "https://api.openai.com/v1", "model", 100, None, None,
            on_delta=deltas.append, post_sse=post,
        )

    if attempts == 1 or second_refusal:
        with pytest.raises(TransportError):
            run()
    else:
        assert run()["finish_reason"] == "stop"
    assert len(captured) == attempts
    assert deltas == (["partial"] if partial else [])
    first = captured[0]
    assert first["reasoning"] == {"effort": "low", "summary": "auto"}
    if attempts == 2:
        assert captured[1] == {**first, "reasoning": {"effort": "low"}}


@pytest.mark.stubbed_backend
@pytest.mark.parametrize(
    "body",
    [
        '{"error": {"param": "summary", "code": "unsupported_parameter"}}',
        "Reasoning summaries are not supported by this model",
        '{"detail": "Unsupported parameter: reasoning.summary"}',
    ],
)
def test_plan_summary_refusal_removes_empty_reasoning(monkeypatch, body):
    from openai4s.llm.providers import responses

    monkeypatch.delenv("OPENAI4S_LLM_REASONING_SUMMARY", raising=False)
    monkeypatch.setattr(responses, "authorized_plan_model", lambda *a, **kw: "test-token")
    cfg = LLMConfig(provider=responses.PLAN_PROVIDER, prompt_cache_key="frame-key")
    captured = []

    def post(url, payload, headers, timeout, on_event):
        captured.append(payload)
        if len(captured) == 1:
            raise TransportError("summary refused", status=400, body=body)
        on_event({"type": "response.completed"})

    _chat_responses([], cfg, responses.PLAN_BASE, "model", 100, None, None, post_sse=post)
    first, second = captured
    assert first["reasoning"] == {"summary": "auto"}
    assert second == {key: value for key, value in first.items() if key != "reasoning"}
    assert second["prompt_cache_key"] == "frame-key"


def test_anthropic_prompt_cache_breakpoints_and_fallback(monkeypatch):
    monkeypatch.delenv("OPENAI4S_ANTHROPIC_PROMPT_CACHE", raising=False)
    cfg = LLMConfig(provider="claude", api_key="k", model="claude-sonnet-4-5")
    big_sys = "S" * 2400
    tools = [
        {"name": "t1", "description": "one", "input_schema": {"type": "object", "properties": {}}, "strict": False},
        {"name": "t2", "description": "two", "input_schema": {"type": "object", "properties": {}}, "strict": False},
    ]
    thinking_block = {"type": "thinking", "thinking": "hmm"}
    text_block = {"type": "text", "text": "answer"}
    orig_blocks = [text_block, thinking_block]
    msgs = [
        {"role": "system", "content": big_sys},
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "", "wire_state": {"anthropic_content": orig_blocks}},
        {"role": "user", "content": "q2"},
    ]
    captured = []

    def post_json(url, payload, headers, timeout):
        captured.append(json.loads(json.dumps(payload)))
        return {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "usage": {}}

    _chat_anthropic(
        msgs, cfg, "https://api.anthropic.com", cfg.model, 100, None, None,
        tools=tools, post_json=post_json, post_sse=lambda *a, **k: None,
    )
    sent = captured[0]
    assert sent["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in sent["tools"][0]
    assert sent["system"] == [{"type": "text", "text": big_sys, "cache_control": {"type": "ephemeral"}}]
    assert sent["messages"][-1]["content"] == [{"type": "text", "text": "q2", "cache_control": {"type": "ephemeral"}}]
    assert "cache_control" not in text_block and "cache_control" not in thinking_block

    # Conversation trailing assistant block skips thinking and never mutates wire_state
    msgs_think = [
        {"role": "system", "content": big_sys},
        {"role": "user", "content": "q1"},
        {"role": "user", "content": "q1b"},
        {"role": "assistant", "content": "", "wire_state": {"anthropic_content": orig_blocks}},
    ]
    captured.clear()
    _chat_anthropic(
        msgs_think, cfg, "https://api.anthropic.com", cfg.model, 100, None, None,
        tools=tools, post_json=post_json, post_sse=lambda *a, **k: None,
    )
    assert captured[0]["messages"][-1]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in captured[0]["messages"][-1]["content"][1]
    assert "cache_control" not in text_block

    # Env opt-out disables breakpoints cleanly
    monkeypatch.setenv("OPENAI4S_ANTHROPIC_PROMPT_CACHE", "0")
    captured.clear()
    _chat_anthropic(
        msgs, cfg, "https://api.anthropic.com", cfg.model, 100, None, None,
        tools=tools, post_json=post_json, post_sse=lambda *a, **k: None,
    )
    assert captured[0]["system"] == big_sys
    assert "cache_control" not in captured[0]["tools"][-1]

    # HTTP 400 cache_control refusal strips markers and retries once (blocking + streaming)
    monkeypatch.setenv("OPENAI4S_ANTHROPIC_PROMPT_CACHE", "1")
    attempts = []

    def refuse_once(url, payload, headers, timeout, *, max_attempts=None):
        attempts.append(json.loads(json.dumps(payload)))
        if len(attempts) == 1:
            raise TransportError(
                "bad request",
                status=400,
                body='{"error":{"message":"Extra inputs are not permitted: cache_control"}}',
            )
        assert max_attempts == 1
        return {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "usage": {}}

    res = _chat_anthropic(
        msgs, cfg, "https://api.anthropic.com", cfg.model, 100, None, None,
        tools=tools, post_json=refuse_once, post_sse=lambda *a, **k: None,
    )
    assert res["content"] == "ok"
    assert len(attempts) == 2
    assert isinstance(attempts[0]["system"], list)
    assert attempts[1]["system"] == big_sys
    assert "cache_control" not in attempts[1]["tools"][-1]
    assert attempts[1]["messages"][-1]["content"] == "q2"

    sse_attempts = []

    def refuse_sse_once(url, payload, headers, timeout, on_event, *, max_attempts=None):
        sse_attempts.append(json.loads(json.dumps(payload)))
        if len(sse_attempts) == 1:
            raise TransportError(
                "bad request",
                status=400,
                body='{"error":{"message":"unsupported cache_control"}}',
            )
        assert max_attempts == 1
        on_event({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": "ok"}})
        on_event({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}})
        on_event({"type": "message_stop"})

    res_s = _chat_anthropic(
        msgs, cfg, "https://api.anthropic.com", cfg.model, 100, None, None,
        tools=tools, on_delta=lambda _x: None, post_json=post_json, post_sse=refuse_sse_once,
    )
    assert res_s["content"] == "ok"
    assert len(sse_attempts) == 2
    assert sse_attempts[1]["system"] == big_sys
    assert "cache_control" not in sse_attempts[1]["tools"][-1]
