"""HTTP API for vendor presets, model profiles, and dual-slot settings."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from pathlib import Path
from threading import RLock
from typing import Any

from openai4s.config import Config, LLMConfig, is_placeholder_api_key
from openai4s.llm import provider_specs
from openai4s.llm.chatgpt_plan import (
    LEGACY_PLAN_PROVIDER,
    PLAN_BASE,
    PLAN_MESSAGES,
    PLAN_PROVIDER,
    PLAN_PROVIDERS,
    PlanAccessError,
    clear_plan_catalog,
    local_plan_status,
    plan_catalog,
    plan_token,
)
from openai4s.llm.resolve import (
    is_loopback_endpoint,
    keyless_endpoint,
    resolve_llm_config,
)
from openai4s.security.secret_broker import SecretBrokerError
from openai4s.server.endpoint_models import EndpointModelError, EndpointModelFetcher
from openai4s.server.errors import GatewayError
from openai4s.server.model_profiles import (
    CREDENTIAL_LOCAL,
    ModelProfileError,
    ModelProfileService,
    clean_api_key,
    resolve_profile_key,
)

from .profiles import (
    SLOTS_SETTING,
    ModelProfile,
    VENDOR_PRESETS,
    ModelSlotConfig,
    _is_fast_model,
    compare_models,
    discover_endpoint_models,
    effective_max_repair_rounds,
    is_chatgpt_plan_only,
    parse_profile,
    preset_profiles,
    probe_model_profile,
    resolve_reviewer_selection,
)

_PROFILES_SETTING = "osd.model_profiles"
_SETTINGS_LOCK = RLock()
_CORE_TO_OSD_WIRE = {
    "chatgpt": ("openai", "openai"),
    "openai_responses": ("openai_responses", "responses"),
    "claude": ("anthropic_compat", "anthropic"),
    "ollama": ("ollama_local", "openai"),
    PLAN_PROVIDER: (PLAN_PROVIDER, PLAN_PROVIDER),
    LEGACY_PLAN_PROVIDER: (PLAN_PROVIDER, PLAN_PROVIDER),
    "gemini": ("gemini", "gemini"),
    "deepseek": ("deepseek", "openai"),
    "glm": ("glm", "openai"),
    "openrouter": ("openrouter", "openai"),
}


def _runtime_profile(cfg: Config, store: Any) -> ModelProfile | None:
    live = resolve_llm_config(cfg.llm, store)
    if live.provider not in _CORE_TO_OSD_WIRE or not live.model or not live.base_url:
        return None
    provider, wire = _CORE_TO_OSD_WIRE[live.provider]
    if provider == PLAN_PROVIDER:
        return None
    profile = ModelProfile(
        "",
        provider,
        live.base_url,
        live.model,
        wire,
        _is_fast_model(live.model),
        live.api_key,
        uses_runtime_config=True,
    )
    try:
        return replace(profile, id=f"runtime:{profile.fingerprint}")
    except ValueError:
        return None


def _check_runtime_availability(profile: ModelProfile) -> ModelProfile:
    provider = (
        "ollama" if profile.provider == "ollama_local" else profile.runtime_provider
    )
    if not keyless_endpoint(provider, profile.model, profile.base_url):
        return profile
    # An explicitly saved local profile is user-owned. For a model inferred
    # from daemon settings, verify the loopback service actually lists it.
    # The fetcher bypasses proxies and rejects redirects. No credential leaves
    # the process for this check.
    if is_loopback_endpoint(profile.base_url):
        try:
            listing = EndpointModelFetcher(timeout_s=0.5).fetch(
                provider=provider, base_url=profile.base_url, api_key=""
            )
            if profile.model in listing["models"]:
                return replace(profile, api_key="", keyless=True)
        except EndpointModelError:
            pass
    return replace(profile, api_key="")


def load_profiles(
    store: Any, cfg: Config | None = None, *, slots: ModelSlotConfig | None = None
) -> dict[str, ModelProfile]:
    """Load configured models and retain resolvable legacy slot bindings."""
    if store is None:
        return {}
    cfg = cfg or Config(data_dir=Path(store.db_path).parent)
    data_dir = cfg.data_dir
    slots = slots or ModelSlotConfig.load(store)
    bound = {slots.author_profile_id, slots.reviewer_profile_id}
    active_id = store.get_setting("active_model_profile") or ""
    status = _plan_status(cfg)
    model_labels = {row["slug"]: row["display_name"] for row in status["models"]}

    def plan_profile(
        pid: str, model: str, *, legacy: bool = False, revision=None
    ) -> ModelProfile:
        state = status["state"]
        if state == "ready" and model not in model_labels:
            state = "model_unavailable"
        if state == "login_required" and legacy:
            state = "reauthorization_required"
        return ModelProfile(
            pid,
            PLAN_PROVIDER,
            PLAN_BASE,
            model,
            PLAN_PROVIDER,
            _is_fast_model(model),
            data_dir=data_dir,
            revision=revision,
            plan_state=state,
            display_name=model_labels.get(model),
        )

    profiles: dict[str, ModelProfile] = {}
    raw = store.get_setting(_PROFILES_SETTING)
    for row in json.loads(raw) if raw else []:
        if not isinstance(row, dict):
            continue
        provider = row.get("provider")
        if provider in PLAN_PROVIDERS and row.get("model") and row.get("id"):
            profile = plan_profile(
                row["id"], row["model"], legacy=provider == LEGACY_PLAN_PROVIDER
            )
        elif provider in VENDOR_PRESETS:
            profile = replace(
                parse_profile(row, api_key=resolve_profile_key(store, row)),
                data_dir=data_dir,
            )
        else:
            continue
        profiles[profile.id] = profile

    service = ModelProfileService(store, cfg, providers=provider_specs)
    specs = provider_specs()
    for item in store.list_model_profiles():
        if item.get("deleted_at"):
            continue
        pid = str(item.get("id") or "").strip()
        core_provider = str(item.get("provider") or "").strip().lower()
        spec = specs.get(core_provider, {})
        model = str(item.get("model") or spec.get("model") or "").strip()
        if not pid or not model or core_provider not in _CORE_TO_OSD_WIRE:
            continue
        provider, wire = _CORE_TO_OSD_WIRE[core_provider]
        revision = item.get("revision")
        revision = revision if type(revision) is int and revision > 0 else None
        if provider == PLAN_PROVIDER:
            profiles[pid] = plan_profile(
                pid,
                model,
                legacy=core_provider == LEGACY_PLAN_PROVIDER,
                revision=revision,
            )
            continue
        base = (
            str(item.get("base_url") or "")
            or LLMConfig(provider=core_provider, model=model, api_key="unused").base_url
        )
        credential = service.credential(item)
        profiles[pid] = ModelProfile(
            pid,
            provider,
            base,
            model,
            wire,
            _is_fast_model(model),
            credential.api_key,
            keyless=credential.source == CREDENTIAL_LOCAL,
            data_dir=data_dir,
            revision=revision,
        )

    # The effective daemon model is one concrete configuration. A vendor key
    # alone supplies no evidence that all models in its suggestions are enabled.
    live = _runtime_profile(cfg, store)
    if live and (
        live.id in bound
        or not any(
            row.available and row.fingerprint == live.fingerprint
            for row in profiles.values()
        )
    ):
        profiles.setdefault(live.id, _check_runtime_availability(live))

    for pid in bound:
        if pid and ":" in pid:
            provider, model = pid.split(":", 1)
            if provider in PLAN_PROVIDERS and model:
                profiles.setdefault(
                    pid,
                    plan_profile(pid, model, legacy=provider == LEGACY_PLAN_PROVIDER),
                )
    existing_models = {
        profile.model
        for profile in profiles.values()
        if profile.provider == PLAN_PROVIDER
    }
    for slug in model_labels:
        if slug not in existing_models:
            pid = f"{PLAN_PROVIDER}:{slug}"
            profiles[pid] = plan_profile(pid, slug)
    for profile in preset_profiles().values():
        if profile.id in bound:
            profiles.setdefault(profile.id, replace(profile, data_dir=data_dir))
    return {
        pid: profile
        for pid, profile in profiles.items()
        if pid in bound
        or pid == active_id
        or profile.provider == PLAN_PROVIDER
        or profile.available
    }


def _plan_status(cfg: Config, *, refresh: bool = False) -> dict:
    if cfg.team_mode:
        return {"state": "team_disabled", "available": False, "models": []}
    state, account = local_plan_status(cfg.data_dir)
    if state != "connected":
        return {"state": state, "available": False, "models": []}
    try:
        token = plan_token(cfg.data_dir)
        models = plan_catalog(token, refresh=refresh)
    except PlanAccessError as exc:
        return {"state": exc.state, "available": False, "models": []}
    return {
        "state": "ready",
        "available": bool(models),
        "account_id": account,
        "models": [{"slug": slug, "display_name": name} for slug, name in models],
    }


def _require_admin(handler: Any) -> None:
    identity = getattr(handler, "_team_identity", None)
    if identity is not None and not identity.is_admin:
        raise GatewayError(403, "only an administrator may manage model profiles")


def _save_profile(store: Any, body: dict, cfg: Config) -> ModelProfile:
    if store is None:
        raise GatewayError(503, "model profile persistence requires a Store")
    profile = replace(
        parse_profile(body, api_key=_api_key(body)), data_dir=cfg.data_dir
    )
    if profile.provider == PLAN_PROVIDER:
        state = ModelProfileService(
            store, cfg, providers=provider_specs
        ).plan_model_state(profile.model)
        if state != "ready":
            raise GatewayError(409, PLAN_MESSAGES[state], "chatgpt_plan_" + state)
        profile = replace(profile, plan_state=state)
    with _SETTINGS_LOCK:
        records = json.loads(store.get_setting(_PROFILES_SETTING) or "[]")
        if any(
            row.get("id") == profile.id
            for row in [*records, *store.list_model_profiles()]
        ):
            raise GatewayError(409, "profile ID already exists")
        row = {
            key: value
            for key, value in profile.public().items()
            if key in {"id", "provider", "base_url", "model"}
        }
        if profile.api_key:
            name = hashlib.sha256(profile.id.encode()).hexdigest()
            row["api_key"] = store.secrets.put("osd-model", name, profile.api_key)
        records.append(row)
        try:
            store.set_setting(_PROFILES_SETTING, json.dumps(records))
        except Exception:
            if "api_key" in row:
                store.secrets.delete(row["api_key"])
            raise
    return profile


def _batch_delete_profiles(store: Any, body: dict, cfg: Config) -> dict[str, Any]:
    if store is None:
        raise GatewayError(503, "model profile persistence requires a Store")
    profile_ids = body.get("profile_ids")
    if not isinstance(profile_ids, list) or not profile_ids:
        raise ValueError("profile_ids must be a non-empty list")
    cleaned_ids: list[str] = []
    for raw in profile_ids:
        pid = str(raw or "").strip() if isinstance(raw, str) else ""
        if pid and pid not in cleaned_ids:
            cleaned_ids.append(pid)
    if not cleaned_ids:
        raise ValueError("profile_ids must be a non-empty list")

    service = ModelProfileService(store, cfg, providers=provider_specs)
    try:
        core_result = service.delete_batch(cleaned_ids)
    except ModelProfileError as exc:
        raise ValueError(str(exc)) from None

    deleted_set = set(core_result["deleted_ids"])
    # Also prune any legacy `osd.model_profiles` entries matching the deleted ids.
    with _SETTINGS_LOCK:
        raw_legacy = store.get_setting(_PROFILES_SETTING)
        if raw_legacy:
            try:
                legacy_rows = json.loads(raw_legacy)
            except ValueError:
                legacy_rows = []
            if isinstance(legacy_rows, list):
                kept = []
                removed_legacy = []
                for row in legacy_rows:
                    rid = str(row.get("id") or "") if isinstance(row, dict) else ""
                    if rid and rid in set(cleaned_ids):
                        removed_legacy.append(row)
                        deleted_set.add(rid)
                    else:
                        kept.append(row)
                if removed_legacy:
                    store.set_setting(_PROFILES_SETTING, json.dumps(kept))
                    for row in removed_legacy:
                        secret_ref = str(row.get("api_key") or "")
                        if secret_ref:
                            try:
                                store.secrets.delete(secret_ref)
                            except Exception:  # noqa: BLE001
                                pass

        cleared_slots: list[str] = []
        slots = ModelSlotConfig.load(store, cfg.data_dir)
        next_author = slots.author_profile_id
        next_reviewer = slots.reviewer_profile_id
        if next_author and next_author in deleted_set:
            next_author = ""
            cleared_slots.append("author_profile_id")
        if next_reviewer and next_reviewer in deleted_set:
            next_reviewer = ""
            cleared_slots.append("reviewer_profile_id")
        if cleared_slots:
            updated_slots = replace(
                slots,
                author_profile_id=next_author,
                reviewer_profile_id=next_reviewer,
            )
            updated_slots.save(store, cfg.data_dir)
            profiles = load_profiles(store, cfg, slots=updated_slots)
            author = default_author(updated_slots, profiles, store, cfg)
            resolved = resolve_reviewer_selection(
                updated_slots, profiles, author_profile=author
            )
            reviewer = resolved["profile"]
            store.set_setting("reviewer_model", reviewer.model if reviewer else "")

    return {
        "ok": True,
        "deleted_ids": sorted(deleted_set),
        "deleted_count": len(deleted_set),
        "cleared_active": bool(core_result["cleared_active"]),
        "cleared_slots": cleared_slots,
    }


def default_author(
    slots: ModelSlotConfig, profiles: dict[str, ModelProfile], store: Any, cfg: Config
) -> ModelProfile | None:
    """Identify the daemon author when no explicit author slot has been saved."""
    if slots.author_profile_id or not profiles:
        return profiles.get(slots.author_profile_id)
    active_id = store.get_setting("active_model_profile") if store is not None else None
    if active_id in profiles:
        return profiles[active_id]
    live = resolve_llm_config(cfg.llm, store)
    provider, _ = _CORE_TO_OSD_WIRE.get(live.provider, (None, None))
    return next(
        (
            p
            for p in profiles.values()
            if p.provider == provider
            and p.model == live.model
            and (p.available or provider == PLAN_PROVIDER)
            and p.base_url.rstrip("/") == live.base_url.rstrip("/")
        ),
        None,
    )


def _slot_payload(
    slots: ModelSlotConfig, profiles: dict[str, ModelProfile], store, cfg
) -> dict:
    author = default_author(slots, profiles, store, cfg)
    resolved = resolve_reviewer_selection(slots, profiles, author_profile=author)
    reviewer = resolved["profile"]
    explicit_slots = bool(store is not None and store.get_setting(SLOTS_SETTING) is not None)
    return {
        "ok": True,
        "slots": asdict(slots),
        "author": author.public() if author else None,
        "reviewer": reviewer.public() if reviewer else None,
        # The persisted slot keeps "" for automatic selection; the effective
        # choice is reported separately so the UI can distinguish requested
        # from actual without losing the automatic preference.
        "requested_reviewer_profile_id": resolved["requested_profile_id"],
        "effective_reviewer_profile_id": resolved["profile_id"],
        "reviewer_selection": resolved["selection"],
        "reviewer_selection_reason": resolved["reason"],
        "reviewer_same_identity": resolved["same_identity"],
        "plan_only": is_chatgpt_plan_only(profiles),
        "effective_max_repair_rounds": effective_max_repair_rounds(
            slots, profiles, explicit_slots=explicit_slots
        ),
    }


def _maybe_auto_activate_plan_model(store: Any, cfg: Config) -> str | None:
    """Activate the top ChatGPT plan model when no usable model is active yet."""
    if store is None:
        return None
    clear_plan_catalog()
    status = _plan_status(cfg, refresh=True)
    models = status.get("models") or []
    if status.get("state") != "ready" or not models:
        return None
    slots = ModelSlotConfig.load(store, cfg.data_dir)
    profiles = load_profiles(store, cfg, slots=slots)
    if slots.author_profile_id:
        bound_author = profiles.get(slots.author_profile_id)
        if bound_author is not None and bound_author.available:
            return None
    active_id = str(store.get_setting("active_model_profile") or "").strip()
    if active_id and active_id in profiles and profiles[active_id].available:
        return None
    if any(p.available and p.provider not in PLAN_PROVIDERS for p in profiles.values()):
        return None
    live = resolve_llm_config(cfg.llm, store)
    if live.provider not in PLAN_PROVIDERS and not is_placeholder_api_key(live.api_key):
        return None

    top_slug = str(models[0]["slug"])
    target_id = f"{PLAN_PROVIDER}:{top_slug}"
    try:
        ModelProfileService(store, cfg, providers=provider_specs).activate(target_id)
    except Exception:  # noqa: BLE001 — lightweight test stores may lack full profile tables
        store.set_setting("llm_provider", PLAN_PROVIDER)
        store.set_setting("llm_base_url", PLAN_BASE)
        store.set_setting("llm_model", top_slug)
        store.set_setting("active_model_profile", target_id)
    return target_id


def _api_key(body: dict) -> str:
    key = body.get("api_key", "")
    if not isinstance(key, str):
        raise ValueError("api_key must be a string")
    return clean_api_key(key)


def _require_profile(
    profiles: dict[str, ModelProfile], profile_id: Any
) -> ModelProfile:
    if not isinstance(profile_id, str) or profile_id not in profiles:
        raise ValueError("unknown model profile ID")
    return profiles[profile_id]


def _put_slots(handler: Any, body: dict, cfg: Any, store: Any) -> None:
    with _SETTINGS_LOCK:
        profiles = load_profiles(store, cfg)
        previous = ModelSlotConfig.load(store, cfg.data_dir)
        slots = ModelSlotConfig(**{**asdict(previous), **body})
        for name in ("author_profile_id", "reviewer_profile_id"):
            chosen = getattr(slots, name)
            if chosen and chosen != getattr(previous, name):
                profile = _require_profile(profiles, chosen)
                if not profile.available:
                    raise ValueError(
                        PLAN_MESSAGES.get(
                            profile.plan_state, "model profile is unavailable"
                        )
                        if profile.provider == PLAN_PROVIDER
                        else "model profile is unavailable"
                    )
        author = default_author(slots, profiles, store, cfg)
        # Automatic selection ("" binding) picks the effective reviewer and
        # keeps the persisted binding empty so the preference survives.
        reviewer = resolve_reviewer_selection(slots, profiles, author_profile=author)[
            "profile"
        ]
        if (
            store is not None
            and slots.author_profile_id != previous.author_profile_id
            and author is not None
            and not author.uses_runtime_config
        ):
            _sync_author_to_core_store(store, cfg, author)
        slots.save(store, cfg.data_dir)
        if store is not None:
            store.set_setting(
                "auto_review_enabled", "0" if slots.review_mode == "off" else "1"
            )
            store.set_setting("reviewer_model", reviewer.model if reviewer else "")
    handler._json(_slot_payload(slots, profiles, store, cfg), 200)


def _sync_author_to_core_store(store: Any, cfg: Any, author: ModelProfile) -> None:
    """Mirror Dual-Slot Author selection into OpenAI4S core llm_* & model_profiles."""
    from openai4s.llm import provider_specs
    from openai4s.server.model_profiles import ModelProfileService

    core_provider = (
        "ollama" if author.provider == "ollama_local" else author.runtime_provider
    )
    base_url = author.base_url
    try:
        svc = ModelProfileService(store, cfg, providers=provider_specs)
        if core_provider == PLAN_PROVIDER:
            target_id = (
                author.id
                if any(
                    not p.get("deleted_at") and p.get("id") == author.id
                    for p in store.list_model_profiles()
                )
                else f"{PLAN_PROVIDER}:{author.model}"
            )
            svc.activate(target_id)
            return
        existing = next(
            (
                p
                for p in store.list_model_profiles()
                if not p.get("deleted_at")
                and p.get("model") == author.model
                and p.get("provider") == core_provider
                and (p.get("base_url") or "") == (base_url or "")
            ),
            None,
        )
        if existing is None:
            created = svc.create(
                {
                    "name": f"{author.provider} · {author.model}",
                    "provider": core_provider,
                    "base_url": base_url,
                    "model": author.model,
                    "api_key": author.api_key,
                }
            )
            target_id = created["id"]
        else:
            target_id = existing["id"]
        svc.activate(target_id)
    except Exception:  # noqa: BLE001 — lightweight test stores may lack full profile tables
        if core_provider == PLAN_PROVIDER:
            raise GatewayError(
                409, "Could not activate the selected ChatGPT plan model"
            ) from None
        store.set_setting("llm_provider", core_provider)
        store.set_setting("llm_model", author.model)
        store.set_setting("llm_base_url", base_url)


def handle(
    handler: Any, method: str, rest: str, query: dict, cfg: Any, store: Any, runner: Any
) -> bool:
    if method == "GET":
        if rest in {"", "/catalog"}:
            groups: dict[tuple[str, str, str], list[str]] = {}
            for profile in load_profiles(store, cfg).values():
                if profile.available:
                    key = (profile.provider, profile.protocol, profile.base_url)
                    models = groups.setdefault(key, [])
                    if profile.model not in models:
                        models.append(profile.model)
            catalog = [
                {
                    "provider": provider,
                    "protocol": protocol,
                    "base_url": base,
                    "models": models,
                }
                for (provider, protocol, base), models in groups.items()
            ]
            handler._json({"ok": True, "catalog": catalog}, 200)
        elif rest == "/chatgpt-plan":
            _require_admin(handler)
            handler._json({"ok": True, **_plan_status(cfg, refresh=True)}, 200)
        elif rest == "/chatgpt-plan/login/status":
            _require_admin(handler)
            if getattr(cfg, "team_mode", False):
                raise GatewayError(403, PLAN_MESSAGES["team_disabled"])
            from openscidesk.chatgpt_plan_auth import (
                claim_web_login_activation,
                web_login_status,
            )

            login_state = web_login_status(cfg.data_dir)
            activated = None
            if login_state.get("state") == "completed" and claim_web_login_activation(
                cfg.data_dir
            ):
                activated = _maybe_auto_activate_plan_model(store, cfg)
            handler._json(
                {
                    "ok": True,
                    **login_state,
                    **({"activated_profile_id": activated} if activated else {}),
                },
                200,
            )
        elif rest == "/profiles":
            handler._json(
                {
                    "ok": True,
                    "profiles": [
                        p.public() for p in load_profiles(store, cfg).values()
                    ],
                },
                200,
            )
        elif rest == "/slots":
            handler._json(
                _slot_payload(
                    ModelSlotConfig.load(store, cfg.data_dir),
                    load_profiles(store, cfg),
                    store,
                    cfg,
                ),
                200,
            )
        else:
            return False
        return True

    if (method, rest) not in {
        ("PUT", "/slots"),
        ("POST", "/profiles"),
        ("POST", "/profiles/batch-delete"),
        ("POST", "/opencode/sync"),
        ("POST", "/discover"),
        ("POST", "/probe"),
        ("POST", "/compare"),
        ("POST", "/chatgpt-plan/login/start"),
        ("POST", "/chatgpt-plan/login/complete"),
        ("POST", "/chatgpt-plan/login/cancel"),
        ("POST", "/chatgpt-plan/disconnect"),
    }:
        return False
    _require_admin(handler)
    body = handler._body()
    try:
        if rest == "/chatgpt-plan/login/start":
            if getattr(cfg, "team_mode", False):
                raise GatewayError(403, PLAN_MESSAGES["team_disabled"])
            from openscidesk.chatgpt_plan_auth import PlanAuthError, start_web_login

            mode = body.get("mode", "loopback")
            if not isinstance(mode, str):
                raise ValueError("mode must be a string")
            account = body.get("account")
            if account is not None and not isinstance(account, str):
                raise ValueError("account must be a string")
            try:
                started = start_web_login(
                    cfg.data_dir,
                    mode=mode.strip().lower() or "loopback",
                    reconsent=bool(body.get("reconsent", False)),
                    add=bool(body.get("add", False)),
                    account=account,
                )
            except PlanAuthError as exc:
                if exc.code == "invalid_request":
                    raise ValueError(str(exc)) from None
                raise GatewayError(409, str(exc), "chatgpt_plan_" + exc.code) from None
            handler._json({"ok": True, **started}, 200)
            return True
        if rest == "/chatgpt-plan/login/complete":
            if getattr(cfg, "team_mode", False):
                raise GatewayError(403, PLAN_MESSAGES["team_disabled"])
            from openscidesk.chatgpt_plan_auth import PlanAuthError, complete_web_login

            attempt_id = body.get("attempt_id")
            callback_url = body.get("callback_url")
            if not isinstance(attempt_id, str) or not attempt_id.strip():
                raise ValueError("attempt_id is required")
            if not isinstance(callback_url, str) or not callback_url.strip():
                raise ValueError("callback_url is required")
            try:
                complete_web_login(
                    cfg.data_dir,
                    attempt_id=attempt_id.strip(),
                    callback_url=callback_url.strip(),
                )
            except PlanAuthError as exc:
                raise GatewayError(409, str(exc), "chatgpt_plan_" + exc.code) from None
            activated = _maybe_auto_activate_plan_model(store, cfg)
            handler._json(
                {
                    "ok": True,
                    **_plan_status(cfg, refresh=True),
                    **({"activated_profile_id": activated} if activated else {}),
                },
                200,
            )
            return True
        if rest == "/chatgpt-plan/login/cancel":
            if getattr(cfg, "team_mode", False):
                raise GatewayError(403, PLAN_MESSAGES["team_disabled"])
            from openscidesk.chatgpt_plan_auth import cancel_web_login

            handler._json({"ok": True, **cancel_web_login()}, 200)
            return True
        if rest == "/chatgpt-plan/disconnect":
            if cfg.team_mode:
                raise GatewayError(403, PLAN_MESSAGES["team_disabled"])
            from openscidesk.chatgpt_plan_auth import PlanAuthError, disconnect_plan

            try:
                result = disconnect_plan(cfg.data_dir)
            except (OSError, PlanAuthError):
                raise GatewayError(
                    409, PLAN_MESSAGES["authorization_unavailable"]
                ) from None
            clear_plan_catalog()
            handler._json(
                {
                    "ok": True,
                    **_plan_status(cfg),
                    "revocation_confirmed": result.get("revocation_confirmed", False)
                    if isinstance(result, dict)
                    else result is True,
                },
                200,
            )
            return True
        if rest == "/slots":
            _put_slots(handler, body, cfg, store)
            return True
        if rest == "/profiles":
            payload = {
                "ok": True,
                "profile": _save_profile(store, body, cfg).public(),
            }
        elif rest == "/profiles/batch-delete":
            payload = _batch_delete_profiles(store, body, cfg)
        elif rest == "/opencode/sync":
            from .opencode import sync_opencode_subscription

            payload = sync_opencode_subscription(
                store,
                cfg,
                plan=str(body.get("plan") or "go"),
                api_key=_api_key(body),
                include_free=bool(body.get("include_free", False)),
            )
        elif rest == "/discover":
            if (
                body.get("provider") == PLAN_PROVIDER
                or body.get("protocol") == PLAN_PROVIDER
            ):
                if body.get("base_url") not in (None, "", PLAN_BASE) or _api_key(body):
                    raise ValueError(
                        "ChatGPT plan access uses OpenSciDesk authorization and the official endpoint"
                    )
                status = _plan_status(cfg, refresh=True)
                handler._json({"ok": status["state"] == "ready", **status}, 200)
                return True
            models = discover_endpoint_models(
                body.get("base_url", ""),
                _api_key(body),
                body.get("provider", body.get("protocol", "openai")),
            )
            payload = {"ok": True, "models": models}
        else:
            profiles = load_profiles(store, cfg)
            if rest == "/probe":
                profile = (
                    _require_profile(profiles, body["profile_id"])
                    if "profile_id" in body
                    else replace(
                        parse_profile(body, api_key=_api_key(body)),
                        data_dir=cfg.data_dir,
                    )
                )
                if "profile_id" not in body and profile.provider == PLAN_PROVIDER:
                    service = ModelProfileService(store, cfg, providers=provider_specs)
                    profile = replace(
                        profile, plan_state=service.plan_model_state(profile.model)
                    )
                payload = probe_model_profile(profile)
            else:
                ids = body.get("profile_ids")
                prompt = body.get("prompt")
                if (
                    not isinstance(ids, list)
                    or not 2 <= len(ids) <= 4
                    or not isinstance(prompt, str)
                    or not prompt.strip()
                ):
                    raise ValueError("provide 2–4 profile IDs and a prompt")
                results = compare_models(
                    [_require_profile(profiles, key) for key in ids], prompt
                )
                payload = {"ok": all(row["ok"] for row in results), "results": results}
    except (ValueError, TypeError) as exc:
        # Consumer-provided field names and credential material stay out of errors.
        message = (
            str(exc) if isinstance(exc, ValueError) else "invalid model request fields"
        )
        handler._json({"ok": False, "error": message}, 400)
        return True
    except SecretBrokerError:
        handler._json(
            {"ok": False, "error": "model credential store is unavailable"}, 503
        )
        return True
    handler._json(payload, 200)
    return True
