"""openscidesk/runtime/llm/discovery.py - SSRF-safe live provider model probing."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from openscidesk.runtime.llm import chatgpt_plan as _chatgpt_plan
from openscidesk.runtime.llm.chatgpt_plan import PLAN_BASE, PlanAccessError
from openscidesk.runtime.llm.client import redact_secrets
from openscidesk.runtime.llm.providers import ANTHROPIC_VERSION, ProviderKind
from openscidesk.runtime.ports import EgressPort

MAX_DISCOVERY_BYTES = 1024 * 1024
MAX_DISCOVERY_MODELS = 2_000

DEFAULT_PROVIDER_BASE_URLS: dict[ProviderKind, str] = {
    "anthropic": "https://api.anthropic.com",
    "openai_responses": "https://api.openai.com",
    "openai_chat": "https://api.openai.com",
    "gemini": "https://generativelanguage.googleapis.com",
    "chatgpt_plan": PLAN_BASE,
}


class ModelDiscoveryError(RuntimeError):
    """Credential-redacted error raised when live provider model probing fails."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _strip_suffix(base_url: str, suffix: str) -> str:
    url = base_url.rstrip("/")
    return url[: -len(suffix)] if url.endswith(suffix) else url


def _safe_text(value: Any, secret: str) -> str:
    text = str(value or "").strip()
    if secret and secret in text:
        return ""
    return text


def _parse_anthropic_models(payload: Any, secret: str) -> list[dict[str, Any]]:
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ModelDiscoveryError("Invalid Anthropic models payload.")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        mid = _safe_text(row.get("id"), secret)
        if not mid or mid in seen:
            continue
        seen.add(mid)
        display = _safe_text(row.get("display_name"), secret) or mid
        out.append({"id": mid, "display_name": display})
        if len(out) >= MAX_DISCOVERY_MODELS:
            break
    return out


def _parse_openai_models(payload: Any, secret: str) -> list[dict[str, Any]]:
    rows = None
    if isinstance(payload, dict):
        rows = payload.get("data")
        if not isinstance(rows, list):
            rows = payload.get("models")
    elif isinstance(payload, list):
        rows = payload
    if not isinstance(rows, list):
        raise ModelDiscoveryError("Invalid OpenAI-compatible models payload.")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if isinstance(row, str):
            mid = _safe_text(row, secret)
            display = mid
        elif isinstance(row, Mapping):
            mid = _safe_text(row.get("id") or row.get("name"), secret)
            display = _safe_text(row.get("display_name") or row.get("name"), secret) or mid
        else:
            continue
        if not mid or mid in seen:
            continue
        seen.add(mid)
        out.append({"id": mid, "display_name": display})
        if len(out) >= MAX_DISCOVERY_MODELS:
            break
    return out


def _parse_gemini_models(payload: Any, secret: str) -> list[dict[str, Any]]:
    rows = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ModelDiscoveryError("Invalid Gemini models payload.")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        methods = row.get("supportedGenerationMethods")
        if isinstance(methods, list) and methods:
            if not any(
                m in ("generateContent", "streamGenerateContent")
                for m in methods
                if isinstance(m, str)
            ):
                continue
        raw_name = _safe_text(row.get("name"), secret)
        if not raw_name:
            continue
        mid = raw_name[7:] if raw_name.startswith("models/") else raw_name
        if not mid or mid in seen:
            continue
        seen.add(mid)
        display = _safe_text(row.get("displayName"), secret) or mid
        out.append({"id": mid, "display_name": display})
        if len(out) >= MAX_DISCOVERY_MODELS:
            break
    return out


async def probe_provider_models(
    egress: EgressPort,
    *,
    kind: ProviderKind,
    base_url: str,
    api_key: str = "",
    data_dir: Path | None = None,
    extra_headers: Mapping[str, str] | None = None,
    timeout_s: float = 8.0,
) -> list[dict[str, Any]]:
    """Probe live models from a provider via ``EgressPort`` with strict 1 MiB / 2,000-model caps."""
    secret = api_key.strip() if isinstance(api_key, str) else ""
    known_secrets = [secret] if secret else []

    if kind == "chatgpt_plan":
        try:
            token = secret or _chatgpt_plan.plan_token(data_dir)
            known_secrets = [token] if token else known_secrets
            pairs, meta = await _chatgpt_plan.plan_catalog_full_async(
                token,
                refresh=True,
                egress=egress,
                timeout_s=timeout_s,
            )
        except PlanAccessError as exc:
            raise ModelDiscoveryError(redact_secrets(str(exc), known_secrets)) from None
        except Exception as exc:
            raise ModelDiscoveryError(redact_secrets(str(exc), known_secrets)) from None
        models: list[dict[str, Any]] = []
        for slug, display_name in pairs[:MAX_DISCOVERY_MODELS]:
            info = meta.get(slug) or {}
            models.append(
                {
                    "id": slug,
                    "slug": slug,
                    "display_name": display_name,
                    "default_reasoning_level": info.get("default_reasoning_level"),
                    "supported_reasoning_levels": list(
                        info.get("supported_reasoning_levels") or ()
                    ),
                    "service_tiers": list(info.get("service_tiers") or ()),
                }
            )
        return models

    eff_base = (base_url or DEFAULT_PROVIDER_BASE_URLS.get(kind, "")).strip()
    if not eff_base:
        raise ModelDiscoveryError(f"base_url is required for provider kind {kind!r}.")

    headers: dict[str, str] = {"accept": "application/json"}
    if kind == "anthropic":
        url = f"{_strip_suffix(eff_base, '/v1')}/v1/models"
        headers["anthropic-version"] = ANTHROPIC_VERSION
        if secret:
            headers["x-api-key"] = secret
    elif kind in ("openai_responses", "openai_chat"):
        url = f"{_strip_suffix(eff_base, '/v1')}/v1/models"
        if secret:
            headers["authorization"] = f"Bearer {secret}"
    elif kind == "gemini":
        url = f"{_strip_suffix(eff_base, '/v1beta')}/v1beta/models"
        if secret:
            headers["x-goog-api-key"] = secret
    else:
        raise ModelDiscoveryError(f"Unsupported provider kind: {kind!r}")

    if extra_headers:
        for hk, hv in extra_headers.items():
            headers[str(hk)] = str(hv)

    try:
        reply = await egress.fetch(
            "GET",
            url,
            purpose="provider_model_discovery",
            headers=headers,
            max_bytes=MAX_DISCOVERY_BYTES,
            timeout_s=timeout_s,
        )
    except Exception as exc:
        raise ModelDiscoveryError(redact_secrets(str(exc), known_secrets)) from None

    if len(reply.body) > MAX_DISCOVERY_BYTES:
        raise ModelDiscoveryError("Model discovery response exceeded 1 MiB limit.")

    if reply.status < 200 or reply.status >= 300:
        snippet = reply.body[:256].decode("utf-8", errors="replace").strip()
        msg = f"HTTP {reply.status} probing {url}"
        if snippet:
            msg = f"{msg}: {snippet}"
        raise ModelDiscoveryError(
            redact_secrets(msg, known_secrets), status=reply.status
        )

    try:
        payload = json.loads(reply.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ModelDiscoveryError(
            redact_secrets(f"Invalid JSON from {url}: {exc}", known_secrets)
        ) from None

    if kind == "anthropic":
        return _parse_anthropic_models(payload, secret)
    if kind in ("openai_responses", "openai_chat"):
        return _parse_openai_models(payload, secret)
    return _parse_gemini_models(payload, secret)
