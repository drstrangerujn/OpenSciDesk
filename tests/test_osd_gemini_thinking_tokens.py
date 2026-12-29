"""Gemini counts thinking apart from the answer and bills it as output."""

from __future__ import annotations

import pytest

from openai4s.llm.capabilities import (
    CostMetadata,
    calculate_usage_cost_usd,
    normalize_usage,
)
from openai4s.llm.usage import measured_usage

# The counters of a real shape: total = prompt + candidates + thoughts.
RAW = {
    "promptTokenCount": 100,
    "candidatesTokenCount": 50,
    "thoughtsTokenCount": 850,
    "totalTokenCount": 1000,
}


def test_thinking_is_part_of_the_output():
    usage = normalize_usage(RAW, "gemini")
    assert usage["output_tokens"] == usage["completion_tokens"] == 900
    assert usage["reasoning_tokens"] == 850
    assert usage["input_tokens"] + usage["output_tokens"] == usage["total_tokens"]
    assert measured_usage(usage)["output_tokens"] == 900
    # Normalizing again must not add it a second time.
    assert normalize_usage(usage, "gemini")["output_tokens"] == 900
    assert normalize_usage(dict(usage), "gemini")["output_tokens"] == 900


def test_thinking_is_priced():
    cost = CostMetadata(input_per_million=1.0, output_per_million=10.0)
    charged = calculate_usage_cost_usd(normalize_usage(RAW, "gemini"), cost)
    assert charged == pytest.approx((100 * 1 + 900 * 10) / 1e6)


def test_a_reply_that_was_all_thinking_is_still_measured():
    raw = {k: v for k, v in RAW.items() if k != "candidatesTokenCount"}
    assert measured_usage(normalize_usage(raw, "gemini"))["output_tokens"] == 850


def test_replies_without_thinking_and_other_providers_are_unchanged():
    plain = {"promptTokenCount": 7, "candidatesTokenCount": 3, "totalTokenCount": 10}
    assert normalize_usage(plain, "gemini")["output_tokens"] == 3
    openai = {
        "prompt_tokens": 7,
        "completion_tokens": 30,
        "completion_tokens_details": {"reasoning_tokens": 20},
    }
    assert normalize_usage(openai, "chatgpt")["output_tokens"] == 30


def test_an_unusable_count_leaves_the_output_unknown():
    usage = normalize_usage({**RAW, "thoughtsTokenCount": "many"}, "gemini")
    assert "output_tokens" not in measured_usage(usage)
