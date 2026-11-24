"""Saving several models of one endpoint in one act.

The multi-model form fills the URL and credential once, fetches the endpoint's
real list, and saves a checked subset in one click. The batch has to be one
transaction: a browser that loops the single-create route and loses the
connection halfway through leaves half the models saved, and the retry cannot
tell unsaved from saved-but-unanswered, so it duplicates the first half.
"""

from __future__ import annotations

import pytest

from openai4s.config import Config, LLMConfig
from openai4s.llm import provider_specs
from openai4s.server.endpoint_models import MAX_LISTED_MODELS
from openai4s.server.model_profiles import (
    ModelProfileError,
    ModelProfileService,
    resolve_profile_key,
)
from openai4s.store import get_store


def _service(tmp_path):
    cfg = Config(
        data_dir=tmp_path / "data",
        llm=LLMConfig(provider="deepseek", api_key="test-key"),
    )
    store = get_store(cfg.db_path)
    return store, ModelProfileService(store, cfg, providers=provider_specs)


def _live_keys(store):
    return {
        (
            str(p.get("provider") or "").strip().lower(),
            str(p.get("base_url") or ""),
            str(p.get("model") or "").strip(),
        )
        for p in store.list_model_profiles()
        if not p.get("deleted_at")
    }


def test_batch_creates_one_profile_per_model_sharing_endpoint_and_key(tmp_path):
    store, service = _service(tmp_path)
    answer = service.create_batch(
        {
            "provider": "chatgpt",
            "base_url": "https://relay.example/v1/",
            "api_key": "sk-batch-0000000001",
            "models": ["m-a", "m-b", "m-c"],
        }
    )
    assert answer["created_count"] == 3
    assert answer["skipped"] == []
    rows = [p for p in store.list_model_profiles() if not p.get("deleted_at")]
    assert {(p["provider"], p["base_url"], p["model"]) for p in rows} == {
        ("chatgpt", "https://relay.example/v1", "m-a"),
        ("chatgpt", "https://relay.example/v1", "m-b"),
        ("chatgpt", "https://relay.example/v1", "m-c"),
    }
    # One credential entered once serves every created profile -- through a
    # broker reference, never as plaintext in the blob.
    for row in rows:
        assert resolve_profile_key(store, row) == "sk-batch-0000000001"
        from openai4s.security.secret_broker import is_ref

        assert is_ref(row["api_key"])
    assert answer["created"][0]["has_api_key"] is True


def test_batch_names_profiles_after_the_model_unless_a_prefix_is_given(tmp_path):
    store, service = _service(tmp_path)
    plain = service.create_batch(
        {
            "provider": "chatgpt",
            "base_url": "https://relay.example/v1",
            "models": ["m-a", "m-b"],
        }
    )
    assert [row["name"] for row in plain["created"]] == ["m-a", "m-b"]
    prefixed = service.create_batch(
        {
            "provider": "chatgpt",
            "base_url": "https://other.example/v1",
            "name_prefix": "relay",
            "models": ["m-a"],
        }
    )
    assert [row["name"] for row in prefixed["created"]] == ["relay · m-a"]


def test_batch_skips_models_already_configured_and_reports_them(tmp_path):
    """Re-importing the same endpoint's list must not duplicate profiles.

    A retry after a lost answer -- or a user re-running discovery and saving
    everything again -- meets a store that already holds what the first save
    wrote. Skips are reported per model, with the existing profile's id, so
    the UI can say what was kept instead of silently writing twice.
    """
    store, service = _service(tmp_path)
    body = {
        "provider": "chatgpt",
        "base_url": "https://relay.example/v1",
        "models": ["m-a", "m-b"],
    }
    first = service.create_batch(body)
    assert first["created_count"] == 2
    second = service.create_batch({**body, "models": ["m-b", "m-c"]})
    assert second["created_count"] == 1
    assert [row["model"] for row in second["created"]] == ["m-c"]
    assert second["skipped"] == [
        {"model": "m-b", "profile_id": first["created"][1]["id"], "reason": "already_configured"}
    ]
    live = [p for p in store.list_model_profiles() if not p.get("deleted_at")]
    assert sorted(p["model"] for p in live) == ["m-a", "m-b", "m-c"]


def test_batch_deduplicates_ids_repeated_inside_one_request(tmp_path):
    """One checkbox per id sends one ask; a repeated ask is the same ask."""
    store, service = _service(tmp_path)
    answer = service.create_batch(
        {
            "provider": "chatgpt",
            "base_url": "https://relay.example/v1",
            "models": ["m-a", " m-a ", "m-a", "m-b"],
        }
    )
    assert answer["created_count"] == 2
    assert answer["skipped_count"] == 0
    live = [p for p in store.list_model_profiles() if not p.get("deleted_at")]
    assert sorted(p["model"] for p in live) == ["m-a", "m-b"]


def test_batch_same_protocol_different_endpoints_stay_distinct(tmp_path):
    """`chatgpt` is a transport, not a vendor: the same protocol pointed at
    the official endpoint and at a private relay are two configurations, and a
    model saved under one must not satisfy the other's dedupe check."""
    store, service = _service(tmp_path)
    service.create_batch(
        {
            "provider": "chatgpt",
            "base_url": "https://api.openai.example/v1",
            "api_key": "sk-official-0000001",
            "models": ["m-a"],
        }
    )
    answer = service.create_batch(
        {
            "provider": "chatgpt",
            "base_url": "https://relay.example/v1",
            "api_key": "sk-relay-00000001",
            "models": ["m-a"],
        }
    )
    assert answer["created_count"] == 1
    assert answer["skipped"] == []
    keys = _live_keys(store)
    assert keys == {
        ("chatgpt", "https://api.openai.example/v1", "m-a"),
        ("chatgpt", "https://relay.example/v1", "m-a"),
    }


def test_batch_empty_selection_is_refused_before_anything_is_written(tmp_path):
    store, service = _service(tmp_path)
    for models in ([], ["", "   "], None):
        with pytest.raises(ModelProfileError):
            service.create_batch(
                {
                    "provider": "chatgpt",
                    "base_url": "https://relay.example/v1",
                    "models": models,
                }
            )
    assert store.list_model_profiles() == []


def test_batch_rejects_wrong_protocol_and_oversized_requests(tmp_path):
    store, service = _service(tmp_path)
    with pytest.raises(ModelProfileError):
        service.create_batch(
            {
                "provider": "not-a-protocol",
                "base_url": "https://relay.example/v1",
                "models": ["m-a"],
            }
        )
    with pytest.raises(ModelProfileError, match="too many"):
        service.create_batch(
            {
                "provider": "chatgpt",
                "base_url": "https://relay.example/v1",
                "models": [f"m-{i:05d}" for i in range(MAX_LISTED_MODELS + 1)],
            }
        )
    with pytest.raises(ModelProfileError, match="too long"):
        service.create_batch(
            {
                "provider": "chatgpt",
                "base_url": "https://relay.example/v1",
                "models": ["m" * 600],
            }
        )
    assert store.list_model_profiles() == []


def test_batch_failure_leaves_no_partial_profiles(tmp_path):
    """The load-bearing property: one transaction or none of it.

    A keychain that refuses the write aborts the whole batch. The ref handed
    out is orphaned (no row names it), which is bounded and unreachable; what
    must never happen is a store holding some of the profiles while the UI was
    told the save failed -- a retry would then duplicate them. With the shared
    credential there is exactly one secret write per batch, so the abort point
    is the credential store itself.
    """
    store, service = _service(tmp_path)
    real_put = store.secrets.put

    def locked_put(scope, profile_id, key):
        raise RuntimeError("keychain locked")

    store.secrets.put = locked_put
    with pytest.raises(RuntimeError):
        service.create_batch(
            {
                "provider": "chatgpt",
                "base_url": "https://relay.example/v1",
                "api_key": "sk-batch-0000000002",
                "models": ["m-a", "m-b", "m-c", "m-d"],
            }
        )
    assert store.list_model_profiles() == []

    # The retry the user then makes starts clean and saves everything.
    store.secrets.put = real_put
    answer = service.create_batch(
        {
            "provider": "chatgpt",
            "base_url": "https://relay.example/v1",
            "api_key": "sk-batch-0000000002",
            "models": ["m-a", "m-b", "m-c", "m-d"],
        }
    )
    assert answer["created_count"] == 4
    assert answer["skipped_count"] == 0


def test_batch_writes_one_credential_and_shares_it_across_profiles(tmp_path):
    """One key entered once is one secret, not one secret per model.

    Every created profile holds the SAME broker reference, so the keychain
    holds the credential once. Sharing is rollback-safe through
    `_forget_key`'s derived refcount: the secret survives while any live
    profile still names it.
    """
    store, service = _service(tmp_path)
    puts: list[str] = []
    real_put = store.secrets.put

    def counting_put(scope, profile_id, key):
        puts.append(profile_id)
        return real_put(scope, profile_id, key)

    store.secrets.put = counting_put
    answer = service.create_batch(
        {
            "provider": "chatgpt",
            "base_url": "https://relay.example/v1",
            "api_key": "sk-shared-00000001",
            "models": ["m-a", "m-b", "m-c"],
        }
    )
    assert len(puts) == 1
    rows = [p for p in store.list_model_profiles() if not p.get("deleted_at")]
    refs = {row["api_key"] for row in rows}
    assert len(refs) == 1
    for row in rows:
        assert resolve_profile_key(store, row) == "sk-shared-00000001"
    assert all(row["has_api_key"] for row in answer["created"])


def test_shared_credential_survives_sibling_delete_and_dies_with_the_last(tmp_path):
    """Rollback safety: one model's delete must not strand its siblings."""
    store, service = _service(tmp_path)
    answer = service.create_batch(
        {
            "provider": "chatgpt",
            "base_url": "https://relay.example/v1",
            "api_key": "sk-shared-00000002",
            "models": ["m-a", "m-b"],
        }
    )
    first_id, second_id = answer["created"][0]["id"], answer["created"][1]["id"]
    rows = {p["id"]: p for p in store.list_model_profiles() if not p.get("deleted_at")}
    shared_ref = str(rows[first_id]["api_key"])

    service.delete(first_id)
    survivor = next(p for p in store.list_model_profiles() if p["id"] == second_id)
    assert resolve_profile_key(store, survivor) == "sk-shared-00000002"
    # The secret itself is still readable through the shared ref.
    assert store.secrets.get(shared_ref) == "sk-shared-00000002"

    # Re-keying the survivor leaves the old ref without holders: destroyed.
    service.edit(second_id, {"api_key": "sk-shared-00000003"})
    survivor = next(p for p in store.list_model_profiles() if p["id"] == second_id)
    assert resolve_profile_key(store, survivor) == "sk-shared-00000003"
    assert store.secrets.get(shared_ref) is None

    # Deleting the last holder removes the last ref's secret too.
    last_ref = str(survivor["api_key"])
    service.delete(second_id)
    assert store.secrets.get(last_ref) is None


def test_batch_accepts_a_full_listing(tmp_path):
    """The batch bound moves with the discovery bound: a full-list import of
    600 ids (past the old 500) saves 600, not a silent slice."""
    store, service = _service(tmp_path)
    models = [f"m-{i:04d}" for i in range(600)]
    answer = service.create_batch(
        {
            "provider": "chatgpt",
            "base_url": "https://relay.example/v1",
            "api_key": "sk-bulk-000000001",
            "models": models,
        }
    )
    assert answer["created_count"] == 600
    live = [p for p in store.list_model_profiles() if not p.get("deleted_at")]
    assert len(live) == 600
    assert len({p["api_key"] for p in live}) == 1


def test_batch_skips_only_against_live_rows_so_a_deleted_model_can_return(tmp_path):
    store, service = _service(tmp_path)
    first = service.create_batch(
        {
            "provider": "chatgpt",
            "base_url": "https://relay.example/v1",
            "models": ["m-a"],
        }
    )
    service.delete(first["created"][0]["id"])
    again = service.create_batch(
        {
            "provider": "chatgpt",
            "base_url": "https://relay.example/v1",
            "models": ["m-a"],
        }
    )
    assert again["created_count"] == 1
    assert again["skipped"] == []
