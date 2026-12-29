"""Gemini may answer without any text: thinking used up the token limit, or the
reply was blocked. Neither is an unknown response format."""

from __future__ import annotations

import pytest

from openai4s.config import LLMConfig
from openai4s.llm.client import chat
from openai4s.llm.messages import _gemini_contents
from openai4s.llm.models import LLMError

USAGE = {"promptTokenCount": 9, "thoughtsTokenCount": 64, "totalTokenCount": 73}


def _ask(body):
    cfg = LLMConfig(provider="gemini", api_key="k", model="gemini-2.5-pro")
    return chat(
        [{"role": "user", "content": "hi"}],
        cfg,
        post_json=lambda *args, **kwargs: {"usageMetadata": USAGE, **body},
        post_sse=None,
    )


@pytest.mark.parametrize("content", [{"role": "model"}, None, {"parts": []}])
def test_thinking_that_used_the_whole_limit_gives_an_empty_reply(content):
    candidate = {"finishReason": "MAX_TOKENS", "index": 0}
    if content is not None:
        candidate["content"] = content
    reply = _ask({"candidates": [candidate]})
    assert reply["content"] == ""
    assert reply["finish_reason"] == "MAX_TOKENS"
    assert reply["usage"]["input_tokens"] == 9


def test_an_empty_reply_is_left_out_of_the_next_request():
    reply = _ask({"candidates": [{"finishReason": "MAX_TOKENS"}]})
    _, contents = _gemini_contents(
        [
            {"role": "user", "content": "hi"},
            reply["assistant_message"],
            {"role": "user", "content": "go on"},
        ]
    )
    assert [turn["role"] for turn in contents] == ["user", "user"]
    assert all(turn["parts"] for turn in contents)


@pytest.mark.parametrize(
    "body",
    [
        {"candidates": [{"finishReason": "SAFETY", "content": {"role": "model"}}]},
        {"promptFeedback": {"blockReason": "SAFETY"}},
    ],
)
def test_a_blocked_reply_names_the_reason(body):
    with pytest.raises(LLMError) as caught:
        _ask(body)
    assert "SAFETY" in str(caught.value)
    assert "promptTokenCount" not in str(caught.value)
    assert caught.value.usage["input_tokens"] == 9

    from openai4s.server.gateway import SessionRunner

    shown = SessionRunner._friendly_error(caught.value, language="en")
    assert "SAFETY" in shown and "API key" not in shown


@pytest.mark.parametrize("body", [{}, {"candidates": []}, {"candidates": ["x"]}])
def test_an_unreadable_response_is_an_error_without_the_body(body):
    with pytest.raises(LLMError) as caught:
        _ask(body)
    assert "promptTokenCount" not in str(caught.value)


def test_an_ordinary_reply_is_unchanged():
    content = {"role": "model", "parts": [{"text": "Hel"}, {"text": "lo"}]}
    reply = _ask({"candidates": [{"content": content, "finishReason": "STOP"}]})
    assert reply["content"] == "Hello"
    assert reply["wire_state"] == {"gemini_content": content}
