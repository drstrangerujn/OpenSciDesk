"""Offline Ollama model and native tool-call contracts."""

import pytest

from openai4s import llm
from openai4s.config import LLMConfig

pytestmark = pytest.mark.stubbed_backend
SECRET = "ollama-synthetic-credential-for-offline-tests"


def test_ollama_defaults_native_key_tools_and_replay(monkeypatch):
    for key in ("OPENAI4S_LLM_API_KEY", "OPENAI4S_LLM_BASE_URL", "OPENAI4S_LLM_MODEL", "OPENAI4S_OLLAMA_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OLLAMA_API_KEY", SECRET)
    cfg = LLMConfig(provider="ollama")
    captured = []

    def post(url, payload, headers, _timeout):
        captured.append((url, payload, headers))
        return {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call-1",
                                "type": "function",
                                "function": {
                                    "name": "web_search",
                                    "arguments": '{"query":"science"}',
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 8, "completion_tokens": 4},
        }

    monkeypatch.setattr(llm.transport, "post_json", post)
    tool = {
        "name": "web_search",
        "description": "Search",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    }
    reply = llm.chat(
        [{"role": "user", "content": "search"}], cfg, tools=[tool], tool_choice="auto"
    )
    url, payload, headers = captured[0]
    assert cfg.api_key == SECRET
    assert cfg.model == "gemma4:31b"
    assert url == "https://ollama.com/v1/chat/completions"
    assert headers["Authorization"] == f"Bearer {SECRET}"
    assert "tool_choice" not in payload and "parallel_tool_calls" not in payload
    assert payload["tools"][0]["function"]["name"] == "web_search"
    assert reply["tool_calls"][0]["name"] == "web_search"
    llm.chat(
        [
            reply["assistant_message"],
            {"role": "tool", "tool_call_id": "call-1", "content": "evidence"},
        ],
        cfg,
    )
    assert captured[1][1]["messages"][0]["tool_calls"][0]["id"] == "call-1"

    llm.chat(
        [{"role": "user", "content": "no tools"}], cfg, tools=[tool], tool_choice="none"
    )
    assert "tools" not in captured[-1][1]
    with pytest.raises(llm.LLMError, match="forced tool_choice"):
        llm.chat([], cfg, tools=[tool], tool_choice="web_search")

    cfg.base_url = "http://127.0.0.1:11434/v1"
    cfg.model = "gemma4:e2b"
    llm.chat([{"role": "user", "content": "local"}], cfg)
    assert "Authorization" not in captured[-1][2]
