"""A saved API key stays with the profiles and the server it was saved for."""

from __future__ import annotations

import pytest

from openai4s.config import Config
from openai4s.llm.registry import provider_specs
from openai4s.server import model_profiles
from openai4s.server.model_profiles import ModelProfileService
from openai4s.store import Store

A, B = "https://a.example/v1", "https://b.example/v1"


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI4S_SECRET_STORE", "plaintext")
    for name in ("OPENAI4S_LLM_API_KEY", "OPENAI4S_CLAUDE_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    store = Store(tmp_path / "db.sqlite")
    yield ModelProfileService(store, Config(data_dir=tmp_path), providers=provider_specs)
    store.close()


def _batch(service, *models):
    service.create_batch(
        {"provider": "claude", "base_url": A, "api_key": "first", "models": list(models)}
    )
    return [p["id"] for p in service.store.list_model_profiles()]


def _keys(service):
    return [
        service.resolve_key(p)
        for p in service.store.list_model_profiles()
        if not p.get("deleted_at")
    ]


@pytest.mark.parametrize("position", [0, 1, 2])
def test_a_new_key_for_one_profile_of_a_batch_leaves_the_others(service, position):
    ids = _batch(service, "m1", "m2", "m3")

    service.edit(ids[position], {"base_url": B, "api_key": "second"})

    expected = ["first"] * 3
    expected[position] = "second"
    assert _keys(service) == expected


def test_the_same_profile_can_be_given_a_new_key_again_and_again(service):
    ids = _batch(service, "m1", "m2")
    for key in ("second", "third", "fourth"):
        service.edit(ids[0], {"api_key": key})
        assert _keys(service) == [key, "first"]
    service.edit(ids[0], {"clear_api_key": True})
    assert _keys(service) == ["", "first"]


def test_a_single_profile_rotates_key_to_new_ref_and_forgets_old(service):
    (only,) = _batch(service, "m1")
    before = service.store.list_model_profiles()[0]["api_key"]
    service.edit(only, {"api_key": "second"})
    after = service.store.list_model_profiles()[0]["api_key"]
    assert after != before
    assert service.store.secrets.get(before) in (None, "")
    assert _keys(service) == ["second"]


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("", "first"),
        (A, "first"),
        ("https://A.example:443/v1/", "first"),
        ("https://a.example/anthropic", "first"),
        (B, ""),
        ("https://a.example:8443/v1", ""),
        ("http://a.example/v1", ""),
        ("https://a.example.evil.test/v1", ""),
        ("https://a.example@b.example/v1", ""),
        ("https://[a.example/v1", ""),
    ],
)
def test_model_discovery_uses_the_saved_key_at_its_own_server_only(
    service, monkeypatch, url, key
):
    (profile_id,) = _batch(service, "m1")
    sent = []

    class Fetcher:
        def fetch(self, **request):
            sent.append(request["api_key"])
            return {"models": []}

    monkeypatch.setattr(model_profiles, "EndpointModelFetcher", Fetcher)

    service.discover_models({"profile_id": profile_id, "base_url": url})

    assert sent == [key]


def test_another_protocol_does_not_get_the_key_at_its_default_server(
    service, monkeypatch
):
    service.create(
        {"name": "n", "provider": "claude", "api_key": "first", "model": "m"}
    )
    (profile,) = service.store.list_model_profiles()
    sent = []

    class Fetcher:
        def fetch(self, **request):
            sent.append(request["api_key"])
            return {"models": []}

    monkeypatch.setattr(model_profiles, "EndpointModelFetcher", Fetcher)

    service.discover_models({"profile_id": profile["id"], "provider": "gemini"})
    service.discover_models({"profile_id": profile["id"], "provider": "claude"})

    assert sent == ["", "first"]
