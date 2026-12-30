"""The one place that answers "which model will this install actually use?".

The daemon's process config is only the base. What a turn really sends is that
config plus the Customize → Models settings held in the store, plus whatever
model the session itself selected. Two callers need that answer — the runtime
that sends the request, and `doctor`, which exists to tell a user whether
sending will work — and they had two separate implementations of it.

Only one of them was right. `doctor` read `cfg.llm` alone, so an installation
whose model was configured entirely through the UI (the documented path: the
daemon boots with no key) was diagnosed `model FAIL` while working perfectly.
Diagnostics that disagree with the runtime are worse than no diagnostics: they
send people to fix something that is not broken.

So the resolution lives here, once, and both call it.
"""

from __future__ import annotations

import dataclasses
import ipaddress
import json
import os
from typing import Any
from urllib.parse import urlsplit

from openai4s.endpoint_identity import normalize_endpoint

#: The settings Customize → Models writes. `llm_api_key` is deliberately absent:
#: after migration that row holds a broker reference rather than a key, so it
#: must be read through `get_secret_setting`, never `get_setting`.
_PLAIN_SETTINGS = ("llm_model", "llm_base_url", "llm_provider")


def is_loopback_endpoint(base_url: Any) -> bool:
    """Whether a base URL points at a server on this machine.

    Ollama, LM Studio, vLLM and llama.cpp all speak the OpenAI-compatible wire
    on loopback and all of them authenticate by being unreachable from anywhere
    else. Demanding an API key from them is demanding a credential that does
    not exist, which is why `doctor` reported a working local setup as a
    failure.

    Loopback specifically, not "local-looking": a hostname that merely resolves
    to 127.0.0.1 today is not a stable authorisation story, so only literal
    loopback addresses count.
    """
    text = str(base_url or "").strip()
    if not text:
        return False
    try:
        host = urlsplit(text).hostname or ""
    except ValueError:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def keyless_endpoint(provider: str, model: str, base_url: str) -> bool:
    """Whether a request to this endpoint is sent with no key at all.

    The rule `chat()` applies (`ModelCapabilities.local_endpoint`: loopback,
    private, link-local, `.local`), falling back to literal loopback when the
    protocol is unknown. One implementation for everything that decides a
    credential -- a model profile, a pinned revision, a delegated child -- so a
    local server is never handed a cloud key by one of them alone.
    """
    try:
        from openai4s.llm.capabilities import get_model_capabilities

        return bool(
            get_model_capabilities(
                provider,
                str(model or "").strip() or None,
                base_url=str(base_url or "").strip() or None,
            ).local_endpoint
        )
    except Exception:  # noqa: BLE001 - unknown protocol: the loopback rule
        return is_loopback_endpoint(base_url)


def store_overrides(store: Any, *, include_secret: bool = True) -> dict[str, str]:
    """The Customize → Models settings, read defensively.

    A store that cannot be read yields no overrides rather than an exception:
    both callers are on paths that must still produce an answer. When backed by
    a SQLite connection, read the active profile fields in one snapshot query so
    a concurrent switch cannot pair a new endpoint with an old API key.
    """
    if store is None:
        return {}
    values: dict[str, str] = {}
    conn = getattr(store, "_conn", None)
    lock = getattr(store, "_lock", None)
    if conn is not None and lock is not None:
        keys = (*_PLAIN_SETTINGS, "llm_api_key") if include_secret else _PLAIN_SETTINGS
        try:
            placeholders = ",".join("?" for _ in keys)
            with lock:
                rows = conn.execute(
                    f"SELECT key, value FROM settings WHERE key IN ({placeholders})",
                    keys,
                ).fetchall()
            raw = {row["key"]: row["value"] for row in rows}
        except Exception:  # noqa: BLE001 - an unreadable store means no overrides
            return {}
        for key in _PLAIN_SETTINGS:
            value = raw.get(key)
            if value:
                values[key] = str(value)
        if include_secret:
            raw_secret = raw.get("llm_api_key")
            if raw_secret:
                try:
                    from openai4s.security.secret_broker import is_ref

                    text = str(raw_secret)
                    if is_ref(text):
                        resolved = str(store.secrets.get(text) or "")
                    else:
                        resolved = text
                    if resolved:
                        values["llm_api_key"] = resolved
                except Exception:  # noqa: BLE001 - diagnostics may lack secret backend
                    pass
            else:
                secret = _store_api_key(store)
                if secret:
                    values["llm_api_key"] = secret
        return values
    try:
        for key in _PLAIN_SETTINGS:
            value = store.get_setting(key)
            if value:
                values[key] = str(value)
    except Exception:  # noqa: BLE001 - an unreadable store means no overrides
        return {}
    if include_secret:
        secret = _store_api_key(store)
        if secret:
            values["llm_api_key"] = secret
    return values


def _store_api_key(store: Any) -> str:
    try:
        # A raw settings read would return the broker reference, not the key.
        return str(store.get_secret_setting("llm_api_key") or "")
    except Exception:  # noqa: BLE001 - settings may be unavailable during diagnostics
        return ""


def _unmirrored_plan_author(store: Any) -> tuple[str, str] | None:
    """Recover a saved subscription author from before the core mirror existed."""
    from .chatgpt_plan import PLAN_PROVIDERS

    if store is None:
        return None
    try:
        if store.get_setting("active_model_profile"):
            return None
        slots = json.loads(store.get_setting("osd.model_slots") or "{}")
        pid = slots.get("author_profile_id") or ""
        rows = json.loads(store.get_setting("osd.model_profiles") or "[]")
        for row in [*rows, *store.list_model_profiles()]:
            if (
                isinstance(row, dict)
                and row.get("id") == pid
                and not row.get("deleted_at")
            ):
                provider, model = row.get("provider"), row.get("model")
                return (
                    (provider, model) if provider in PLAN_PROVIDERS and model else None
                )
        provider, _, model = pid.partition(":")
        if provider in PLAN_PROVIDERS and model:
            return provider, model
    except (AttributeError, TypeError, ValueError):
        pass
    return None


def resolve_llm_config(
    base: Any, store: Any = None, *, model_override: str | None = None
) -> Any:
    """base config + Customize → Models overrides + the session's chosen model.

    When the PROVIDER is overridden the base provider's concrete base_url,
    model and key must NOT be inherited, or requests go to the wrong endpoint
    under the wrong credential. Clearing them lets ``LLMConfig.__post_init__``
    re-resolve the new provider's own defaults.
    """
    from openai4s.server.model_profiles import clean_api_key

    settings = store_overrides(store, include_secret=False)
    chosen = model_override or settings.get("llm_model")
    provider = settings.get("llm_provider")
    recovered = _unmirrored_plan_author(store) if not provider else None
    if recovered is not None:
        provider, chosen = recovered
    switched = bool(provider and provider != getattr(base, "provider", None))
    target = provider or base.provider
    from .chatgpt_plan import PLAN_PROVIDERS

    if target in PLAN_PROVIDERS:
        # ModelId changes are explicit and keep the plan credential isolated
        # from every saved and environment API key.
        selected_model = chosen or ("" if switched else base.model)
        resolved = dataclasses.replace(
            base,
            provider=target,
            base_url=settings.get("llm_base_url")
            or ("" if switched else base.base_url),
            model=selected_model,
            api_key="",
        )
        # A saved empty plan selection must not inherit the launch model of
        # an unrelated API-key provider.
        resolved.model = selected_model
        return resolved
    over: dict[str, Any] = {}
    api_key = clean_api_key(_store_api_key(store))
    if api_key:
        over["api_key"] = api_key
    if settings.get("llm_base_url"):
        over["base_url"] = settings["llm_base_url"]
    if chosen:
        over["model"] = chosen
    if not over and not switched:
        return base

    from openai4s.config import provider_env_api_key
    from openai4s.llm.registry import provider_specs

    spec = provider_specs().get(target, {})
    prefix = "OPENAI4S_" + target.upper().replace("-", "_")
    own_endpoint = os.environ.get(prefix + "_BASE_URL") or spec.get("base_url", "")
    if switched:
        # Global launch overrides belong to the original provider. Resolve a
        # newly selected provider against its own settings and registry.
        over["provider"] = target
        over.setdefault("base_url", own_endpoint)
        over.setdefault(
            "model", os.environ.get(prefix + "_MODEL") or spec.get("model", "")
        )
        over.setdefault("api_key", "")
    resolved = dataclasses.replace(base, **over)
    endpoint = normalize_endpoint(resolved.base_url)
    if not api_key and (switched or endpoint != normalize_endpoint(base.base_url)):
        # __post_init__ may pick up the generic launch key when the explicit
        # field is blank. Only an exact configured destination may inherit.
        resolved.api_key = ""
        if endpoint == normalize_endpoint(own_endpoint) and not keyless_endpoint(
            target, resolved.model, endpoint
        ):
            resolved.api_key = provider_env_api_key(target)
    return resolved


__all__ = [
    "is_loopback_endpoint",
    "keyless_endpoint",
    "resolve_llm_config",
    "store_overrides",
]
