"""Half an emoji in a model reply must not stop the turn."""

from __future__ import annotations

import json
import sqlite3

import pytest

from openai4s.config import LLMConfig
from openai4s.llm.client import chat

HIGH, LOW = "\ud83e", "\uddec"  # the two halves of the DNA emoji
DNA = "\U0001f9ec"


def _reply(message):
    cfg = LLMConfig(provider="chatgpt", api_key="k", model="m")
    body = {"choices": [{"message": message, "finish_reason": "stop"}]}
    return chat(
        [{"role": "user", "content": "hi"}],
        cfg,
        post_json=lambda *args, **kwargs: json.loads(json.dumps(body)),
        post_sse=None,
    )


def _storable(value):
    text = json.dumps(value, ensure_ascii=False, default=str)
    return sqlite3.connect(":memory:").execute("SELECT ?", (text,)).fetchone()[0]


def test_half_an_emoji_at_the_end_is_replaced():
    reply = _reply({"content": "result " + HIGH})
    assert reply["content"] == "result \ufffd"
    assert reply["assistant_message"]["content"] == "result \ufffd"
    _storable(reply)


def test_tool_arguments_are_storable():
    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "note", "arguments": json.dumps({"text": "a" + HIGH})},
    }
    reply = _reply({"content": None, "tool_calls": [call]})
    assert reply["tool_calls"][0]["arguments"] == {"text": "a\ufffd"}
    _storable(reply)


def _stream(pieces):
    cfg = LLMConfig(provider="chatgpt", api_key="k", model="m")
    shown = []

    def post_sse(url, payload, headers, timeout, on_event, **kwargs):
        for piece in pieces:
            on_event({"choices": [{"delta": {"content": piece}}]})
        on_event({"choices": [{"delta": {}, "finish_reason": "stop"}]})

    reply = chat(
        [{"role": "user", "content": "hi"}],
        cfg,
        on_delta=shown.append,
        post_json=None,
        post_sse=post_sse,
    )
    return reply, shown


@pytest.mark.parametrize(
    "pieces, text",
    [
        (["a ", HIGH, LOW, " b"], f"a {DNA} b"),
        (["a " + HIGH, LOW + " b"], f"a {DNA} b"),
        (["a ", LOW, "b"], "a \ufffdb"),
        (["plain ", "text"], "plain text"),
    ],
)
def test_an_emoji_cut_between_two_stream_events(pieces, text):
    reply, shown = _stream(pieces)
    assert "".join(shown) == reply["content"] == text
    for piece in shown:  # each one becomes a WebSocket frame
        piece.encode("utf-8")


def test_measured_usage_keeps_its_type():
    from openai4s.llm.usage import UsageMetrics

    assert isinstance(_reply({"content": "x"})["usage"], UsageMetrics)
