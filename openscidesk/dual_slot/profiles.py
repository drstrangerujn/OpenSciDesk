"""Model presets, slot persistence, identity checks, and provider calls."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from openai4s.config import LLMConfig, is_placeholder_api_key, provider_env_api_key
from openai4s.llm import chat
from openai4s.llm.chatgpt_plan import (
    PLAN_BASE, PLAN_MESSAGES, PLAN_PROVIDER, PLAN_PROVIDERS, PlanAccessError,
)
from openai4s.llm.resolve import keyless_endpoint

ReviewMode = Literal["off", "review_only", "auto_fix"]
REVIEW_MODES = ("off", "review_only", "auto_fix")
SLOTS_SETTING = "osd.model_slots"
FAST_MODELS = (
    "deepseek-v4.1-flash",
    "deepseek-ai/DeepSeek-V4.1-Flash",
    "glm-5.3-flash",
    "zai-org/GLM-5.3-Flash",
    "z-ai/glm-5.3-flash",
    "gemini-3.8-flash",
    "gemini-2.5-flash",
    "gpt-mini",
    "gpt-5-mini",
    "gpt-5-nano",
    "gpt-6-luna",
)
# An empty reviewer binding means "choose one automatically". The persisted
# slot stays empty so the user keeps the automatic behaviour across restarts,
# while the effective choice is reported separately.
AUTOMATIC_REVIEWER = ""
REVIEWER_SELECTIONS = (
    "off",
    "explicit",
    "explicit_same_identity",
    "automatic",
    "automatic_same_identity",
    "missing",
    "unavailable",
)
_MODEL_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/@+-]{0,255}")

# These are suggested model IDs. Endpoint discovery supplies the deployed list.
VENDOR_PRESETS = {
    "openai": (
        "openai",
        "https://api.openai.com/v1",
        ("gpt-6.2-sol", "gpt-6.1-sol", "gpt-mini"),
    ),
    "openai_responses": (
        "responses",
        "https://api.openai.com/v1",
        ("gpt-6.2-sol", "gpt-6.1-sol", "gpt-mini"),
    ),
    PLAN_PROVIDER: (PLAN_PROVIDER, PLAN_BASE, ()),
    "deepseek": (
        "openai",
        "https://api.deepseek.com/v1",
        ("deepseek-v4-pro", "deepseek-v4.1-flash"),
    ),
    "glm": (
        "openai",
        "https://open.bigmodel.cn/api/paas/v4",
        ("glm-5.3", "glm-5.3-flash"),
    ),
    "openrouter": ("openai", "https://openrouter.ai/api/v1", ()),
    "anthropic_compat": (
        "anthropic",
        "https://api.anthropic.com",
        ("claude-sonnet-4-5",),
    ),
    "ollama_local": ("openai", "http://127.0.0.1:11434/v1", ("gemma4:31b",)),
}

_PROVIDER_ALIASES = {
    "chatgpt": "openai",
    "openai_responses": "openai",
    "claude": "anthropic_compat",
    "ollama": "ollama_local",
}
_RUNTIME_PROVIDERS = {
    "openai": "chatgpt",
    "responses": "openai_responses",
    "anthropic": "claude",
    "gemini": "gemini",
}
_NATIVE_KEY_VARS = {
    "deepseek": "DEEPSEEK_API_KEY",
    "glm": "ZHIPUAI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}


@dataclass(frozen=True)
class ModelSlotConfig:
    author_profile_id: str = ""
    reviewer_profile_id: str = ""
    review_mode: ReviewMode = "auto_fix"
    reviewer_token_ratio_cap: float = 0.15
    max_repair_rounds: int = 5
    short_turn_min_tokens: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.author_profile_id, str) or not isinstance(
            self.reviewer_profile_id, str
        ):
            raise ValueError("slot profile IDs must be strings")
        if self.review_mode not in REVIEW_MODES:
            raise ValueError("review_mode must be off, review_only, or auto_fix")
        ratio = self.reviewer_token_ratio_cap
        if type(ratio) not in (int, float) or not 0 < ratio <= 0.15:
            raise ValueError("reviewer_token_ratio_cap must be in (0, 0.15]")
        if (
            type(self.max_repair_rounds) is not int
            or not 0 <= self.max_repair_rounds <= 5
        ):
            raise ValueError("max_repair_rounds must be an integer from 0 to 5")
        short_min = self.short_turn_min_tokens
        if type(short_min) is not int or (
            short_min != 0 and not 256 <= short_min <= 512
        ):
            raise ValueError(
                "short_turn_min_tokens must be 0 or an integer from 256 to 512"
            )

    @classmethod
    def load(cls, store: Any = None, data_dir: Path | None = None) -> ModelSlotConfig:
        if store is not None:
            raw = store.get_setting(SLOTS_SETTING)
        else:
            if data_dir is None:
                raise ValueError("slot configuration needs a Store or data directory")
            try:
                raw = (Path(data_dir) / "model-slots.json").read_text(encoding="utf-8")
            except FileNotFoundError:
                raw = None
        return cls(**json.loads(raw)) if raw is not None else cls()

    def save(self, store: Any = None, data_dir: Path | None = None) -> None:
        raw = json.dumps(asdict(self), ensure_ascii=False)
        if store is not None:
            store.set_setting(SLOTS_SETTING, raw)
            return
        if data_dir is None:
            raise ValueError("slot configuration needs a Store or data directory")
        folder = Path(data_dir)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=folder, delete=False
        ) as temp:
            path = Path(temp.name)
            try:
                temp.write(raw)
                temp.close()
                path.replace(folder / "model-slots.json")
            finally:
                path.unlink(missing_ok=True)


def _canonical_url(base_url: str) -> str:
    if (
        not isinstance(base_url, str)
        or "\\" in base_url
        or any(c.isspace() for c in base_url.strip())
    ):
        raise ValueError("base_url must be an HTTP or HTTPS endpoint")
    try:
        url = urlsplit(base_url.strip())
        port = url.port
    except ValueError:
        raise ValueError("invalid model endpoint URL") from None
    if (
        url.scheme not in {"https", "http"}
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
    ):
        raise ValueError(
            "base_url must be HTTP(S) without credentials, query, or fragment"
        )
    host = url.hostname.rstrip(".").lower()
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != {"http": 80, "https": 443}[url.scheme]:
        host = f"{host}:{port}"
    return urlunsplit((url.scheme, host, url.path.rstrip("/"), "", ""))


def _provider_base(provider: str, base_url: str) -> str:
    if not isinstance(base_url, str):
        raise ValueError("base_url must be a string")
    preset = VENDOR_PRESETS.get(provider) or VENDOR_PRESETS.get(
        _PROVIDER_ALIASES.get(provider)
    )
    base = base_url or (preset[1] if preset else "")
    if provider in PLAN_PROVIDERS:
        return PLAN_BASE
    base = _canonical_url(base)
    if preset and preset[0] == "anthropic":
        return base.removesuffix("/v1/messages").removesuffix("/v1")
    if provider == "gemini":
        return base.removesuffix("/v1beta")
    return base


def model_fingerprint(provider: str, base_url: str, model: str) -> str:
    provider = provider.strip().lower()
    if provider in PLAN_PROVIDERS:
        provider = PLAN_PROVIDER
    canonical = _PROVIDER_ALIASES.get(provider, provider)
    name = model.strip().lower()
    if canonical == "gemini":
        name = name.removeprefix("models/")
    key = [canonical, _provider_base(provider, base_url), name]
    return hashlib.sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class ModelProfile:
    id: str
    provider: str
    base_url: str
    model: str
    protocol: str = "openai"
    is_fast_tier: bool = False
    api_key: str = field(default="", repr=False)
    keyless: bool = False
    data_dir: Path | None = field(default=None, repr=False)
    uses_runtime_config: bool = False
    revision: int | None = None
    plan_state: str = "login_required"
    display_name: str | None = None

    @property
    def fingerprint(self) -> str:
        return model_fingerprint(self.provider, self.base_url, self.model)

    @property
    def runtime_provider(self) -> str:
        return _RUNTIME_PROVIDERS.get(self.protocol, self.provider)

    @property
    def available(self) -> bool:
        if self.provider in PLAN_PROVIDERS:
            return self.plan_state == "ready"
        return not is_placeholder_api_key(self.api_key) or self.keyless

    def public(self) -> dict:
        return {
            "id": self.id,
            "provider": self.provider,
            "base_url": self.base_url,
            "model": self.model,
            "protocol": self.protocol,
            "is_fast_tier": self.is_fast_tier,
            "model_fingerprint": self.fingerprint,
            "available": self.available,
            **({"availability_reason": self.plan_state, "display_name": self.display_name or self.model}
               if self.provider in PLAN_PROVIDERS else {}),
        }


def _preset_key(provider: str) -> str:
    if provider in PLAN_PROVIDERS or provider == "ollama_local":
        return ""
    runtime_provider = {
        "openai": "chatgpt",
        "anthropic_compat": "claude",
    }.get(provider, provider)
    native_var = _NATIVE_KEY_VARS.get(provider)
    key = (
        provider_env_api_key(provider)
        or provider_env_api_key(runtime_provider)
        or (os.environ.get(native_var, "").strip() if native_var else "")
    )
    return "" if is_placeholder_api_key(key) else key


def _is_fast_model(model: str) -> bool:
    if model in FAST_MODELS:
        return True
    low = model.strip().lower()
    return any(
        tok in low
        for tok in (
            "-flash",
            "/flash",
            "-mini",
            "-nano",
            "-lite",
            "-luna",
            "-spark",
            "haiku",
        )
    )


def is_chatgpt_plan_only(
    profiles: Iterable[ModelProfile] | Mapping[str, ModelProfile],
) -> bool:
    """Return True when every usable model belongs to the ChatGPT plan provider."""
    rows = list(profiles.values() if isinstance(profiles, Mapping) else profiles)
    available = [profile for profile in rows if profile.available]
    return bool(available) and all(
        profile.provider in PLAN_PROVIDERS for profile in available
    )


def effective_max_repair_rounds(
    slots: ModelSlotConfig,
    profiles: Iterable[ModelProfile] | Mapping[str, ModelProfile],
    *,
    explicit_slots: bool,
) -> int:
    """Cap uncustomized ChatGPT-plan-only installs at 2 repair rounds to save quota."""
    if not explicit_slots and is_chatgpt_plan_only(profiles):
        return min(slots.max_repair_rounds, 2)
    return slots.max_repair_rounds


def preset_profiles() -> dict[str, ModelProfile]:
    profiles = {}
    for provider, (protocol, base, models) in VENDOR_PRESETS.items():
        key = _preset_key(provider)
        for model in models:
            profile_id = f"{provider}:{model}"
            profiles[profile_id] = ModelProfile(
                profile_id, provider, base, model, protocol, _is_fast_model(model), key
            )
    return profiles


def parse_profile(body: Mapping[str, Any], *, api_key: str = "") -> ModelProfile:
    provider = body.get("provider")
    if not isinstance(provider, str) or provider not in VENDOR_PRESETS:
        raise ValueError("select a supported model provider")
    model = body.get("model")
    if not isinstance(model, str):
        raise ValueError("model must be a valid identifier")
    model = (
        model.strip().removeprefix("models/") if provider == "gemini" else model.strip()
    )
    if not _MODEL_ID.fullmatch(model) or ".." in model.split("/"):
        raise ValueError("model must be a valid identifier")
    profile_id = body.get("id", f"{provider}:{model}")
    if (
        not isinstance(profile_id, str)
        or not profile_id.strip()
        or len(profile_id) > 256
    ):
        raise ValueError("invalid profile ID")
    if provider == PLAN_PROVIDER and (body.get("base_url") not in (None, "", PLAN_BASE) or api_key):
        raise ValueError("ChatGPT plan access uses OpenSciDesk authorization and the official endpoint")
    base = _provider_base(provider, body.get("base_url") or "")
    protocol = VENDOR_PRESETS[provider][0]
    keyless = provider != PLAN_PROVIDER and keyless_endpoint(
        _RUNTIME_PROVIDERS.get(protocol, provider), model, base
    )
    return ModelProfile(
        profile_id,
        provider,
        base,
        model,
        protocol,
        _is_fast_model(model),
        api_key,
        keyless=keyless,
    )


def _identify(profile: ModelProfile | Mapping[str, Any]) -> str:
    if isinstance(profile, ModelProfile):
        return profile.fingerprint
    return model_fingerprint(
        profile["provider"], profile.get("base_url", ""), profile["model"]
    )


def auto_recommend_fast_reviewer(
    profiles: Iterable[ModelProfile] | Mapping[str, ModelProfile],
    author_profile: ModelProfile,
) -> ModelProfile | None:
    candidates = profiles.values() if isinstance(profiles, Mapping) else profiles
    return next(
        (
            p
            for p in candidates
            if p.is_fast_tier
            and p.available
            and p.fingerprint != author_profile.fingerprint
        ),
        None,
    )


def _auto_rank(profile: ModelProfile) -> tuple[int, int, int, str]:
    """Prefer a fast, user-owned, non-subscription reviewer, then a stable ID."""
    return (
        0 if profile.is_fast_tier else 1,
        1 if profile.uses_runtime_config else 0,
        1 if profile.provider == PLAN_PROVIDER else 0,
        profile.id,
    )


def resolve_reviewer_selection(
    slots: ModelSlotConfig,
    profiles: Iterable[ModelProfile] | Mapping[str, ModelProfile],
    *,
    author_profile: ModelProfile | Mapping[str, Any] | None = None,
) -> dict:
    """Resolve the requested reviewer binding into the effective one.

    ``reviewer_profile_id == ""`` means automatic selection. Automatic
    selection still performs an independent L2 call when only one usable
    model exists, including a model available only through the active runtime
    configuration. Equal identity is labelled (``*_same_identity``) rather than
    rejected, because the reviewer always runs as a separate call. An explicit
    binding is preserved; a stale or unavailable one reports no effective
    profile and is never replaced with an unrelated model.
    """
    pool = {
        profile.id: profile
        for profile in (
            profiles.values() if isinstance(profiles, Mapping) else profiles
        )
    }
    author_id = _identify(author_profile) if author_profile is not None else None

    def result(
        selection: str,
        profile: ModelProfile | None,
        reason: str,
        *,
        same_identity: bool = False,
    ) -> dict:
        return {
            "selection": selection,
            "profile": profile,
            "profile_id": profile.id if profile is not None else None,
            "requested_profile_id": slots.reviewer_profile_id,
            "same_identity": same_identity,
            "reason": reason,
        }

    if slots.review_mode == "off":
        return result("off", None, "review_off")
    requested = slots.reviewer_profile_id
    if requested:
        profile = pool.get(requested)
        if profile is None:
            return result("missing", None, "requested_profile_missing")
        if not profile.available:
            # Stale binding: report the request, but expose no effective model.
            return result("unavailable", None, "requested_profile_unavailable")
        same_identity = (
            author_id is not None and profile.fingerprint == author_id
        )
        return result(
            "explicit_same_identity" if same_identity else "explicit",
            profile,
            "explicit_binding",
            same_identity=same_identity,
        )

    candidates = [profile for profile in pool.values() if profile.available]
    if not candidates:
        return result("unavailable", None, "no_available_profile")
    heterogeneous = [
        profile
        for profile in candidates
        if author_id is None or profile.fingerprint != author_id
    ]
    same_identity = not heterogeneous
    chosen = min(heterogeneous or candidates, key=_auto_rank)
    if (
        same_identity
        and isinstance(author_profile, ModelProfile)
        and author_profile.available
    ):
        # Report the author's own stable profile rather than a duplicate mirror
        # of the same identity (for example one created by core sync).
        chosen = author_profile
    if same_identity:
        return result(
            "automatic_same_identity",
            chosen,
            "auto_single_identity",
            same_identity=True,
        )
    return result("automatic", chosen, "auto_heterogeneous")


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _get_json(url: str, headers: dict[str, str]) -> Any:
    with build_opener(_NoRedirects).open(
        Request(url, headers=headers), timeout=8
    ) as response:
        data = response.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError("model catalog exceeds the size limit")
    return json.loads(data)


def discover_endpoint_models(
    base_url: str, api_key: str, protocol: str, http_get: Callable = _get_json
) -> list[str]:
    if not isinstance(protocol, str) or protocol not in {
        *VENDOR_PRESETS,
        *_RUNTIME_PROVIDERS,
    }:
        raise ValueError("unsupported model discovery protocol")
    if not isinstance(base_url, str):
        raise ValueError("base_url must be a string")
    vendor = VENDOR_PRESETS.get(protocol)
    wire = vendor[0] if vendor else protocol
    if wire == PLAN_PROVIDER:
        raise ValueError("Use Continue with ChatGPT to load the authorized account catalog")
    base = _canonical_url(base_url or (vendor[1] if vendor else ""))
    fallback = list(vendor[2]) if vendor else []
    headers = {"Accept": "application/json"}
    if wire == "gemini":
        endpoint = f"{base.removesuffix('/v1beta')}/v1beta/models"
        if api_key:
            headers["x-goog-api-key"] = api_key
    elif wire == "anthropic":
        endpoint = f"{base.removesuffix('/v1/messages').removesuffix('/v1')}/v1/models"
        headers["anthropic-version"] = "2023-06-01"
        if api_key:
            headers["x-api-key"] = api_key
    else:
        endpoint = f"{base}/models"
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
    fallback = next(
        (
            list(models)
            for preset_wire, url, models in VENDOR_PRESETS.values()
            if preset_wire == wire and url == base
        ),
        fallback,
    )
    try:
        response = http_get(endpoint, headers)
        rows = response["models" if wire == "gemini" else "data"]
        return (
            list(
                dict.fromkeys(
                    name.removeprefix("models/")
                    for row in rows
                    if isinstance(row, dict)
                    for name in (row.get("id") or row.get("name"),)
                    if isinstance(name, str)
                    and name
                    and (not api_key or api_key not in name)
                )
            )
            or fallback
        )
    except (KeyError, TypeError, ValueError, OSError):
        return fallback


def complete_profile(
    profile: ModelProfile,
    messages: list[dict],
    *,
    max_tokens: int,
    timeout_s: float = 30,
) -> dict:
    if profile.provider in PLAN_PROVIDERS:
        # The subscription endpoint is the normal Responses API, but it
        # rejects `max_output_tokens`. The adapter omits the limit and reports
        # measured usage on `response.completed`, so the caller can settle the
        # real spend honestly instead of assuming the requested cap held.
        runtime = LLMConfig(
            provider=PLAN_PROVIDER,
            base_url=PLAN_BASE,
            oauth_data_dir=profile.data_dir,
            plan_team_mode=profile.plan_state == "team_disabled",
            review_profile_id=profile.id,
            model=profile.model,
            max_retries=0,
            timeout_s=timeout_s,
            total_timeout_s=timeout_s,
        )
        reply = chat(messages, runtime, max_tokens=max_tokens)
        content = reply.get("content")
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("model returned no text")
        return reply
    base = _provider_base(profile.provider, profile.base_url)
    runtime_provider = profile.runtime_provider
    key = profile.api_key.strip()
    keyless = False
    if is_placeholder_api_key(key):
        if profile.keyless:
            keyless = True
            if profile.provider == "ollama_local":
                runtime_provider = "ollama"
        elif profile.provider != "ollama_local":
            raise RuntimeError("model credential unavailable")
        else:
            # The shared OpenAI wire requires a credential outside known local
            # hosts. Named LAN endpoints can accept this non-secret value.
            key = "ollama"
    runtime = LLMConfig(
        provider=runtime_provider,
        base_url=base,
        model=profile.model,
        api_key=key,
        max_retries=0,
        timeout_s=timeout_s,
        total_timeout_s=timeout_s,
    )
    if keyless:
        runtime.api_key = ""  # Do not adopt the daemon's default cloud key.
    reply = chat(messages, runtime, max_tokens=max_tokens)
    content = reply.get("content")
    if not isinstance(content, str):
        raise RuntimeError("model returned no text")
    if not is_placeholder_api_key(profile.api_key) and profile.api_key in content:
        raise RuntimeError("model echoed credential material")
    return reply


def probe_model_profile(
    profile: ModelProfile, transport: Callable | None = None
) -> dict:
    start = time.monotonic()
    try:
        if profile.provider in PLAN_PROVIDERS and transport is None:
            return {
                "ok": profile.available,
                "state": profile.plan_state,
                **({"error": PLAN_MESSAGES[profile.plan_state]} if not profile.available else {}),
                "latency_ms": round((time.monotonic() - start) * 1000),
            }
        reply = (transport or complete_profile)(
            profile, [{"role": "user", "content": "Reply with OK."}], max_tokens=128
        )
        if not reply.get("content"):
            raise RuntimeError("empty completion")
        ok = True
    except Exception:
        ok = False
    result = {"ok": ok, "latency_ms": round((time.monotonic() - start) * 1000)}
    if not ok:
        result["error"] = "model probe failed"
    return result


def compare_models(
    profiles: Sequence[ModelProfile], prompt: str, *, transport: Callable | None = None
) -> list[dict]:
    """Send the same text to each model and preserve the requested display order."""
    results = []
    for profile in profiles:
        start = time.monotonic()
        row = {"profile_id": profile.id, "model": profile.model}
        try:
            result = (transport or complete_profile)(
                profile, [{"role": "user", "content": prompt}], max_tokens=512
            )
            content = result["content"]
            if profile.api_key:
                content = content.replace(profile.api_key, "[redacted]")
            row.update(ok=True, text=content)
        except PlanAccessError as exc:
            row.update(ok=False, error=str(exc))
        except Exception:
            row.update(ok=False, error="model comparison failed")
        row["latency_ms"] = round((time.monotonic() - start) * 1000)
        results.append(row)
    return results
