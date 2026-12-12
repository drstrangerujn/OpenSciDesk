"""Regression tests for OpenCode Go/Zen one-click sync, transport headers/URLs, and group batch-delete."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from openai4s.config import Config, LLMConfig
from openai4s.llm import provider_specs
from openai4s.llm.providers.anthropic import _chat_anthropic
from openai4s.llm.providers.gemini import _chat_gemini
from openai4s.llm.providers.openai import _chat_openai
from openai4s.llm.transport import apply_opencode_headers, is_opencode_endpoint
from openai4s.server.errors import GatewayError
from openai4s.server.model_profiles import ModelProfileService
from openai4s.store import Store
from openscidesk import router as osd_router
from openscidesk.dual_slot import opencode as opencode_mod
from openscidesk.dual_slot.profiles import ModelSlotConfig


class _Handler:
    def __init__(self, body=None, identity=None):
        self.body = dict(body or {})
        self.sent: list[tuple[dict, int]] = []
        self._team_identity = identity

    def _body(self):
        return self.body

    def _json(self, payload, status=200):
        self.sent.append((payload, status))


def _sample_go_catalog() -> list[dict]:
    return [
        {
            "id": "deepseek-v4.1-flash",
            "type": "chat",
            "api": {"chat-completions": {"base_url": "https://opencode.ai/inference/go/openai/v1"}},
        },
        {
            "id": "gpt-6-luna",
            "type": "chat",
            "api": {"responses": {"base_url": "https://opencode.ai/inference/go/openai/v1"}},
        },
        {
            "id": "claude-haiku-5-5",
            "type": "chat",
            "api": {"messages": {"base_url": "https://opencode.ai/inference/go/anthropic/v1"}},
        },
        {
            "id": "gemini-4-argon",
            "type": "chat",
            "api": {"generate-content": {"base_url": "https://opencode.ai/inference/go/google/v1beta"}},
        },
        {
            "id": "beam-free",
            "type": "chat",
            "api": {"chat-completions": {"base_url": "https://opencode.ai/inference/go/openai/v1"}},
        },
        {
            "id": "text-embedding-3-small",
            "type": "embedding",
            "api": {"embeddings": {"base_url": "https://opencode.ai/inference/go/openai/v1"}},
        },
        {
            "id": "jev-1.14",
            "type": "decision",
            "api": {"systemone": {"base_url": "https://opencode.ai/inference/go/systemone/v1"}},
        },
        {
            "id": "evil-offhost",
            "type": "chat",
            "api": {"chat-completions": {"base_url": "https://evil.example/v1"}},
        },
    ]


def test_opencode_plan_entries_routes_protocols_and_filters_non_chat_and_free():
    planned = opencode_mod.plan_opencode_entries(
        _sample_go_catalog(), plan="go", include_free=False
    )
    by_model = {e["model"]: e for e in planned["entries"]}
    assert set(by_model) == {
        "deepseek-v4.1-flash",
        "gpt-6-luna",
        "claude-haiku-5-5",
        "gemini-4-argon",
    }
    assert by_model["deepseek-v4.1-flash"]["provider"] == "chatgpt"
    assert by_model["gpt-6-luna"]["provider"] == "openai_responses"
    assert by_model["claude-haiku-5-5"]["provider"] == "claude"
    assert by_model["gemini-4-argon"]["provider"] == "gemini"
    assert by_model["deepseek-v4.1-flash"]["name"] == "OpenCode Go · deepseek-v4.1-flash"
    assert planned["excluded_free_count"] == 1
    assert planned["excluded_non_chat_count"] == 3  # embedding + decision + offhost
    assert planned["protocol_counts"] == {
        "chatgpt": 1,
        "openai_responses": 1,
        "claude": 1,
        "gemini": 1,
    }

    with_free = opencode_mod.plan_opencode_entries(
        _sample_go_catalog(), plan="go", include_free=True
    )
    assert any(e["model"] == "beam-free" for e in with_free["entries"])
    assert with_free["excluded_free_count"] == 0


def test_opencode_sync_route_creates_reuses_rotates_and_enforces_admin(tmp_path, monkeypatch):
    store = Store(tmp_path / "osd.db")
    cfg = Config(data_dir=tmp_path)
    monkeypatch.setattr(
        opencode_mod,
        "fetch_opencode_catalog",
        lambda plan, api_key="": _sample_go_catalog(),
    )
    try:
        # Non-admin member in team mode is rejected.
        member = SimpleNamespace(is_admin=False, user_id="u1")
        h_deny = _Handler({"plan": "go", "api_key": "oc-key-1"}, identity=member)
        with pytest.raises(GatewayError) as deny_exc:
            osd_router.handle(h_deny, "POST", "/osd/models/opencode/sync", {}, cfg, store, None)
        assert deny_exc.value.code == 403

        # Missing API key on initial sync fails cleanly with 400.
        h_missing = _Handler({"plan": "go"})
        assert osd_router.handle(h_missing, "POST", "/osd/models/opencode/sync", {}, cfg, store, None)
        assert h_missing.sent[-1][1] == 400

        # Initial one-click Go sync creates all 4 protocol profiles under ONE shared secret ref.
        h1 = _Handler({"plan": "go", "api_key": "oc-secret-v1"})
        assert osd_router.handle(h1, "POST", "/osd/models/opencode/sync", {}, cfg, store, None)
        body1, status1 = h1.sent[-1]
        assert status1 == 200 and body1["ok"] is True
        assert body1["created_count"] == 4
        assert body1["skipped_count"] == 0
        assert body1["excluded_free_count"] == 1
        assert "oc-secret-v1" not in str(body1)

        live = [p for p in store.list_model_profiles() if not p.get("deleted_at")]
        assert len(live) == 4
        refs_v1 = {p["api_key"] for p in live}
        assert len(refs_v1) == 1  # single shared broker secret ref
        old_ref = next(iter(refs_v1))

        # Re-sync with blank key reuses saved key and skips duplicates.
        h2 = _Handler({"plan": "go"})
        assert osd_router.handle(h2, "POST", "/osd/models/opencode/sync", {}, cfg, store, None)
        body2, status2 = h2.sent[-1]
        assert status2 == 200 and body2["created_count"] == 0 and body2["skipped_count"] == 4

        # Re-sync with a new key rotates across all existing profiles and deletes old secret.
        h3 = _Handler({"plan": "go", "api_key": "oc-secret-v2"})
        assert osd_router.handle(h3, "POST", "/osd/models/opencode/sync", {}, cfg, store, None)
        body3, status3 = h3.sent[-1]
        assert status3 == 200 and body3["updated_count"] == 4
        live_after = [p for p in store.list_model_profiles() if not p.get("deleted_at")]
        refs_v2 = {p["api_key"] for p in live_after}
        assert len(refs_v2) == 1 and next(iter(refs_v2)) != old_ref
        assert store.secrets.get(old_ref) is None
    finally:
        store.close()


def test_batch_delete_profiles_removes_group_secrets_and_clears_active_and_slots(tmp_path):
    store = Store(tmp_path / "osd.db")
    cfg = Config(data_dir=tmp_path)
    svc = ModelProfileService(store, cfg, providers=provider_specs)
    try:
        batch = svc.create_batch(
            {
                "name_prefix": "CommandCode",
                "provider": "chatgpt",
                "base_url": "https://api.commandcode.ai/provider/v1",
                "api_key": "cc-shared-key",
                "models": ["m-1", "m-2", "m-3"],
            }
        )
        ids = [row["id"] for row in batch["created"]]
        assert len(ids) == 3
        raw_rows = [p for p in store.list_model_profiles() if not p.get("deleted_at")]
        shared_ref = raw_rows[0]["api_key"]
        assert store.secrets.get(shared_ref) == "cc-shared-key"

        # Activate one profile and bind dual slots to two of them.
        svc.activate(ids[0])
        ModelSlotConfig(
            author_profile_id=ids[0],
            reviewer_profile_id=ids[1],
            review_mode="auto_fix",
            max_repair_rounds=5,
        ).save(store, cfg.data_dir)

        # Non-admin member cannot batch delete.
        h_deny = _Handler({"profile_ids": ids}, identity=SimpleNamespace(is_admin=False))
        with pytest.raises(GatewayError) as deny_exc:
            osd_router.handle(h_deny, "POST", "/osd/models/profiles/batch-delete", {}, cfg, store, None)
        assert deny_exc.value.code == 403

        # Admin batch deletes the entire group atomically.
        h = _Handler({"profile_ids": ids})
        assert osd_router.handle(h, "POST", "/osd/models/profiles/batch-delete", {}, cfg, store, None)
        body, status = h.sent[-1]
        assert status == 200 and body["ok"] is True
        assert body["deleted_count"] == 3
        assert body["cleared_active"] is True
        assert set(body["cleared_slots"]) == {"author_profile_id", "reviewer_profile_id"}

        # All tombstoned, shared secret destroyed, active cleared, slots reset.
        assert [p for p in store.list_model_profiles() if not p.get("deleted_at")] == []
        assert store.secrets.get(shared_ref) is None
        assert store.get_setting("active_model_profile") == ""
        reloaded = ModelSlotConfig.load(store, cfg.data_dir)
        assert reloaded.author_profile_id == ""
        assert reloaded.reviewer_profile_id == ""
    finally:
        store.close()


def test_anthropic_gemini_urls_and_opencode_transport_headers():
    assert is_opencode_endpoint("https://opencode.ai/inference/go/openai/v1") is True
    assert is_opencode_endpoint("https://api.openai.com/v1") is False

    h_oc = apply_opencode_headers(
        "https://opencode.ai/inference/go/openai/v1",
        {"Content-Type": "application/json"},
        SimpleNamespace(prompt_cache_key="sess-42"),
    )
    assert h_oc["x-opencode-session"] == "sess-42"
    assert h_oc["x-opencode-client"] == "openscidesk"
    assert "Mozilla/5.0" in h_oc["User-Agent"]

    h_other = apply_opencode_headers("https://api.openai.com/v1", {"Content-Type": "application/json"})
    assert "x-opencode-session" not in h_other

    # Anthropic avoids double /v1/v1/messages and sends OpenCode headers.
    captured_anth: list[tuple[str, dict]] = []

    def fake_anth_post(url, payload, headers, timeout):
        captured_anth.append((url, dict(headers)))
        return {"content": [{"type": "text", "text": "ok"}], "usage": {}, "stop_reason": "end_turn"}

    cfg_anth = LLMConfig(provider="claude", model="claude-haiku-5-5", api_key="k")
    _chat_anthropic(
        [{"role": "user", "content": "hi"}],
        cfg_anth,
        "https://opencode.ai/inference/go/anthropic/v1",
        "claude-haiku-5-5",
        64,
        0.0,
        None,
        post_json=fake_anth_post,
        post_sse=None,
    )
    assert captured_anth[0][0] == "https://opencode.ai/inference/go/anthropic/v1/messages"
    assert captured_anth[0][1]["x-opencode-session"] == "openscidesk"
    assert "Mozilla/5.0" in captured_anth[0][1]["User-Agent"]

    # Standard Anthropic base without /v1 still appends /v1/messages.
    _chat_anthropic(
        [{"role": "user", "content": "hi"}],
        cfg_anth,
        "https://api.anthropic.com",
        "claude-haiku-5-5",
        64,
        0.0,
        None,
        post_json=fake_anth_post,
        post_sse=None,
    )
    assert captured_anth[1][0] == "https://api.anthropic.com/v1/messages"
    assert "x-opencode-session" not in captured_anth[1][1]

    # Gemini avoids double /v1beta/v1beta and sends OpenCode headers.
    captured_gem: list[tuple[str, dict]] = []

    def fake_gem_post(url, payload, headers, timeout):
        captured_gem.append((url, dict(headers)))
        return {
            "candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
            "usageMetadata": {},
        }

    cfg_gem = LLMConfig(provider="gemini", model="gemini-4-argon", api_key="k")
    _chat_gemini(
        [{"role": "user", "content": "hi"}],
        cfg_gem,
        "https://opencode.ai/inference/go/google/v1beta",
        "gemini-4-argon",
        64,
        0.0,
        None,
        post_json=fake_gem_post,
    )
    assert (
        captured_gem[0][0]
        == "https://opencode.ai/inference/go/google/v1beta/models/gemini-4-argon:generateContent"
    )
    assert captured_gem[0][1]["x-opencode-session"] == "openscidesk"
    assert "Mozilla/5.0" in captured_gem[0][1]["User-Agent"]

    # OpenAI Chat attaches x-opencode-session on opencode.ai endpoints.
    captured_oa: list[tuple[str, dict]] = []

    def fake_oa_post(url, payload, headers, timeout):
        captured_oa.append((url, dict(headers)))
        return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}}

    cfg_oa = LLMConfig(provider="chatgpt", model="deepseek-v4.1-flash", api_key="k")
    _chat_openai(
        [{"role": "user", "content": "hi"}],
        cfg_oa,
        "https://opencode.ai/inference/go/openai/v1",
        "deepseek-v4.1-flash",
        64,
        0.0,
        None,
        post_json=fake_oa_post,
        post_sse=None,
    )
    assert captured_oa[0][0] == "https://opencode.ai/inference/go/openai/v1/chat/completions"
    assert captured_oa[0][1]["x-opencode-session"] == "openscidesk"
