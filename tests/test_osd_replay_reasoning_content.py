"""Thinking models get their earlier ``reasoning_content`` back.

A local server stands in for the provider and applies the rule DeepSeek
documents: a request with ``tools`` whose history lacks the reasoning of an
earlier assistant message is answered with a 400.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from openai4s.agent.ledger import _sanitize_reply
from openai4s.agent.models import ModelReply
from openai4s.config import LLMConfig
from openai4s.llm import chat

TOOLS = [
    {
        "name": "get_date",
        "description": "today",
        "input_schema": {"type": "object", "properties": {}},
    }
]


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(request)
        earlier = [m for m in request["messages"] if m["role"] == "assistant"]
        if self.server.strict and request.get("tools"):
            if any(not m.get("reasoning_content") for m in earlier):
                body = b'{"error":{"message":"The reasoning_content must be passed back"}}'
                return self._send(400, "application/json", body)
        step = len(earlier) + 1
        message = {"content": f"step {step}"}
        if self.server.thinks:
            message["reasoning_content"] = f"thought {step}"
        if step == 1:
            message["tool_calls"] = [
                {
                    "index": 0,
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_date", "arguments": "{}"},
                }
            ]
        if not request.get("stream"):
            reply = {"choices": [{"message": message, "finish_reason": "stop"}]}
            return self._send(200, "application/json", json.dumps(reply).encode())
        reasoning = message.pop("reasoning_content", "")
        deltas = [{"reasoning_content": part} for part in (reasoning[:3], reasoning[3:]) if part]
        events = [{"choices": [{"delta": d}]} for d in (*deltas, message)]
        events.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        events.append({"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
        self._send(
            200,
            "text/event-stream",
            b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events),
        )

    def _send(self, status, kind, body):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def provider():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    server.requests, server.strict, server.thinks = [], True, True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def _config(provider, model):
    return LLMConfig(
        provider="chatgpt",
        base_url=f"http://127.0.0.1:{provider.server_port}/v1",
        model=model,
        api_key="not-a-key",
    )


def _three_steps(provider, model, *, stream):
    """A tool call, its answer, and a follow-up question, as the agent sends them."""
    config = _config(provider, model)
    options = {"tools": TOOLS, "on_delta": (lambda _text: None) if stream else None}
    messages = [{"role": "user", "content": "What day is it?"}]
    for follow_up in (
        {"role": "tool", "tool_call_id": "call_1", "content": "Monday"},
        {"role": "user", "content": "And tomorrow?"},
        None,
    ):
        reply = ModelReply.from_mapping(chat(messages, config, **options))
        stored, _wire_state = _sanitize_reply(reply)
        messages.append(json.loads(json.dumps(stored)))
        if follow_up:
            messages.append(follow_up)
    return [m for m in provider.requests[-1]["messages"] if m["role"] == "assistant"]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("model", ["deepseek-v4-pro", "moonshotai/Kimi-K2.6"])
def test_the_reasoning_of_every_earlier_step_is_sent_back(provider, model, stream):
    history = _three_steps(provider, model, stream=stream)

    assert [m["reasoning_content"] for m in history] == ["thought 1", "thought 2"]
    assert history[0]["tool_calls"][0]["function"]["name"] == "get_date"


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("thinks", [True, False])
def test_other_models_are_sent_what_they_were_sent_before(provider, stream, thinks):
    provider.strict, provider.thinks = False, thinks

    history = _three_steps(provider, "glm-5.3", stream=stream)

    assert all(set(m) <= {"role", "content", "tool_calls"} for m in history)


def test_a_thinking_model_that_did_not_think_gets_no_empty_field(provider):
    provider.strict, provider.thinks = False, False

    history = _three_steps(provider, "kimi-k2.6", stream=True)

    assert not any("reasoning_content" in m for m in history)


def test_reasoning_does_not_follow_the_session_to_another_model(provider):
    earlier = {
        "role": "assistant",
        "content": "x",
        "wire_state": {"openai_message": {"reasoning_content": "thought"}},
    }
    provider.strict = False

    for model in ("gpt-5.4", "deepseek-v4-pro"):
        chat(
            [{"role": "user", "content": "a"}, earlier, {"role": "user", "content": "b"}],
            _config(provider, model),
        )

    sent = [request["messages"][1] for request in provider.requests]
    assert "reasoning_content" not in sent[0]
    assert sent[1]["reasoning_content"] == "thought"
