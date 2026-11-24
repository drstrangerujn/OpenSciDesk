"""Composer reasoning-effort levels and their vendor wire values.

The composer offers explicit levels (快速 / 标准 / 深入 / 极深).  A level is not
a feature every provider accepts: the OpenAI Chat Completions and Responses
adapters send ``reasoning_effort`` / ``reasoning.effort`` and accept
``low``/``medium``/``high`` (the ChatGPT plan wire additionally accepts
``xhigh``); the Anthropic and Gemini adapters in this build do not send an
effort field at all.  This module is the single mapping used by the turn
configuration and by the read-only model catalogue the composer renders, so a
level offered by the UI is exactly one the next request sends.

It also owns the fast/standard *speed* projection, which serializes as the
vendor ``service_tier`` (``priority`` for fast).  No network, no configuration
import: safe for the gateway, the catalogue and targeted tests.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

NONE = "none"
MINIMAL = "minimal"
LOW = "low"
MEDIUM = "medium"
HIGH = "high"
XHIGH = "xhigh"
MAX = "max"
ULTRA = "ultra"

# Legacy composer labels kept accepted as aliases when reading old DB rows or
# historical clients; all canonical output values are the official API tokens.
QUICK = "low"
STANDARD = "medium"
DEEP = "high"
_LEGACY_ALIASES: dict[str, str] = {
    "quick": LOW,
    "standard": MEDIUM,
    "deep": HIGH,
}

OFFICIAL_LEVELS: tuple[str, ...] = (NONE, MINIMAL, LOW, MEDIUM, HIGH, XHIGH, MAX, ULTRA)
LEVELS: tuple[str, ...] = (LOW, MEDIUM, HIGH, XHIGH)
DEFAULT_LEVEL = MEDIUM

LEVEL_LABELS: dict[str, str] = {
    NONE: "None",
    MINIMAL: "Minimal",
    LOW: "Low",
    MEDIUM: "Medium",
    HIGH: "High",
    XHIGH: "XHigh",
    MAX: "Max",
    ULTRA: "Ultra",
}

PLAN_PROVIDER = "chatgpt_plan"

#: Providers whose shipped adapter serializes an effort field on the wire.
SUPPORTED_PROVIDERS: frozenset[str] = frozenset(
    {"chatgpt", "openai_responses", PLAN_PROVIDER}
)

#: Canonical effort value == official wire value.
VENDOR_EFFORT: dict[str, str] = {lvl: lvl for lvl in OFFICIAL_LEVELS}

_API_LEVELS: tuple[str, str, str] = (LOW, MEDIUM, HIGH)
_API_VENDOR_EFFORT: dict[str, str] = {lvl: lvl for lvl in _API_LEVELS}

# Fallback reasoning model recognition when an upstream catalog is unavailable
# (OpenAI API key endpoints or disconnected environments).
_GPT6_REASONING_MODELS = frozenset({
    "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
    "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.1-terra",
    "gpt-6-astra", "gpt-6-sol", "gpt-6-luna",
})

_REASONING_MODEL = re.compile(r"(?:o\d+|gpt-5(?!-chat))(?:$|[-.])")
_SAFE_LEVEL = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

SPEED_STANDARD = "standard"
SPEED_FAST = "fast"
SPEED_LEVELS: tuple[str, str] = (SPEED_STANDARD, SPEED_FAST)
DEFAULT_SPEED = SPEED_STANDARD
VENDOR_SPEED: dict[str, str] = {SPEED_FAST: "priority"}
_SPEED_ALIASES: dict[str, str] = {"priority": SPEED_FAST, "default": SPEED_STANDARD}


def normalize_level(
    value: Any, *, allowed: Iterable[str] | None = None
) -> str | None:
    """Return an official effort token, ``None`` to clear, or raise ``ValueError``.

    Accepts historical ``quick``/``standard``/``deep`` aliases for migration and
    maps them directly to official ``low``/``medium``/``high`` values. Any
    catalog-declared level matching ``^[a-z][a-z0-9_-]{0,31}$`` is accepted too.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("reasoning_effort must be a string")
    raw = value.strip().lower()
    if not raw:
        return None
    text = _LEGACY_ALIASES.get(raw, raw)
    allowed_set = (
        {str(x).strip().lower() for x in allowed if isinstance(x, str) and x.strip()}
        if allowed is not None
        else set()
    )
    if text not in OFFICIAL_LEVELS and not (
        text in allowed_set and _SAFE_LEVEL.fullmatch(text)
    ):
        raise ValueError("reasoning_effort is not a supported level")
    return text


def is_reasoning_model(model: Any) -> bool:
    name = str(model or "").strip().lower()
    return name in _GPT6_REASONING_MODELS or bool(_REASONING_MODEL.match(name))


def vendor_effort(
    level: Any, *, allowed: Iterable[str] | None = None
) -> str | None:
    """The vendor value for a level, or ``None`` for "no explicit level"."""
    return normalize_level(level, allowed=allowed)


def supports_effort(
    provider: Any, model: Any = None, *, catalog_levels: Iterable[Any] | None = None
) -> bool:
    """Whether this provider/model's request will carry a reasoning effort."""
    name = str(provider or "").strip().lower()
    if name not in SUPPORTED_PROVIDERS:
        return False
    if catalog_levels is not None:
        levels, _ = _parse_catalog_levels(catalog_levels)
        return bool(levels)
    model_name = str(model or "").strip()
    return is_reasoning_model(model_name) if model_name else True


def _parse_catalog_levels(
    catalog_levels: Iterable[Any],
) -> tuple[list[str], dict[str, str]]:
    """Extract ordered official effort levels + descriptions from a catalog list."""
    levels: list[str] = []
    descriptions: dict[str, str] = {}
    seen: set[str] = set()
    for item in catalog_levels:
        if isinstance(item, dict):
            raw_eff = str(item.get("effort") or "").strip().lower()
            desc = str(item.get("description") or "").strip()
        elif isinstance(item, str):
            raw_eff = item.strip().lower()
            desc = ""
        else:
            continue
        if not raw_eff or not _SAFE_LEVEL.fullmatch(raw_eff) or raw_eff in seen:
            continue
        seen.add(raw_eff)
        levels.append(raw_eff)
        if desc:
            descriptions[raw_eff] = desc
    return levels, descriptions


def capability(
    provider: Any,
    model: Any = None,
    *,
    catalog_levels: Iterable[Any] | None = None,
    catalog_default: Any = None,
) -> dict[str, Any]:
    """The catalogue projection the composer renders for one model entry."""
    name = str(provider or "").strip().lower()
    if catalog_levels is not None and name in SUPPORTED_PROVIDERS:
        levels, descriptions = _parse_catalog_levels(catalog_levels)
        supported = bool(levels)
        default_cand = str(catalog_default or "").strip().lower() if catalog_default else ""
        default_val: str | None = (
            default_cand
            if default_cand in levels
            else (MEDIUM if MEDIUM in levels else (levels[0] if levels else None))
        )
        return {
            "supported": supported,
            "levels": levels if supported else [],
            "default": default_val if supported else None,
            "vendor_effort": {lvl: lvl for lvl in levels} if supported else {},
            "descriptions": descriptions if supported else {},
        }
    supported = supports_effort(name, model)
    if name == PLAN_PROVIDER:
        levels = list(LEVELS) if supported else []
        default_val = MEDIUM if supported else None
        return {
            "supported": supported,
            "levels": levels,
            "default": default_val,
            "vendor_effort": {lvl: lvl for lvl in levels},
            "descriptions": {},
        }
    return {
        "supported": supported,
        "levels": list(_API_LEVELS) if supported else [],
        "default": DEFAULT_LEVEL if supported else None,
        "vendor_effort": dict(_API_VENDOR_EFFORT) if supported else {},
        "descriptions": {},
    }


def normalize_speed(value: Any) -> str | None:
    """Return ``standard``/``fast``, ``None`` for no explicit speed, or raise."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("service_tier must be a string")
    text = value.strip().lower()
    if not text:
        return None
    text = _SPEED_ALIASES.get(text, text)
    if text not in SPEED_LEVELS:
        raise ValueError("service_tier must be one of: " + ", ".join(SPEED_LEVELS))
    return text


def vendor_service_tier(level: Any) -> str | None:
    """The vendor ``service_tier`` for a speed, or ``None``."""
    try:
        normalized = normalize_speed(level)
    except ValueError:
        return None
    return VENDOR_SPEED.get(normalized or "")


def _is_openai_endpoint(base_url: Any) -> bool:
    """True for a blank endpoint or the official ``api.openai.com`` host."""
    text = str(base_url or "").strip()
    if not text:
        return True
    try:
        return (urlsplit(text).hostname or "").lower() == "api.openai.com"
    except ValueError:
        return False


def _parse_catalog_tiers(catalog_tiers: Any) -> tuple[set[str], str, str]:
    """Extract tier ids plus optional display name/description for ``priority``."""
    ids: set[str] = set()
    fast_name = ""
    fast_desc = ""
    if not isinstance(catalog_tiers, (list, tuple, set)):
        return ids, fast_name, fast_desc
    for item in catalog_tiers:
        if isinstance(item, dict):
            tid = str(item.get("id") or "").strip().lower()
            if tid:
                ids.add(tid)
                if tid == "priority":
                    fast_name = str(item.get("name") or "").strip()
                    fast_desc = str(item.get("description") or "").strip()
        elif isinstance(item, str) and item.strip():
            ids.add(item.strip().lower())
    return ids, fast_name, fast_desc


def supports_speed(
    provider: Any,
    model: Any = None,
    *,
    base_url: Any = None,
    catalog_tiers: Any = None,
) -> bool:
    """Whether a request may carry a vendor ``service_tier`` for this model."""
    name = str(provider or "").strip().lower()
    if catalog_tiers is not None:
        ids, _, _ = _parse_catalog_tiers(catalog_tiers)
        return "priority" in ids and name in SUPPORTED_PROVIDERS
    if name == PLAN_PROVIDER:
        return is_reasoning_model(model) if model else True
    if name in {"chatgpt", "openai_responses"}:
        if not _is_openai_endpoint(base_url):
            return False
        return is_reasoning_model(model) if model else True
    return False


def speed_capability(
    provider: Any,
    model: Any = None,
    *,
    base_url: Any = None,
    catalog_tiers: Any = None,
) -> dict[str, Any]:
    """The catalogue projection the composer renders for the speed control."""
    tier_ids, tier_name, tier_desc = (
        _parse_catalog_tiers(catalog_tiers)
        if catalog_tiers is not None
        else ({"priority"}, "Fast", "")
    )
    supported = (
        ("priority" in tier_ids and str(provider or "").strip().lower() in SUPPORTED_PROVIDERS)
        if catalog_tiers is not None
        else supports_speed(provider, model, base_url=base_url)
    )
    return {
        "supported": supported,
        "levels": list(SPEED_LEVELS) if supported else [],
        "default": DEFAULT_SPEED,
        "vendor_tier": dict(VENDOR_SPEED) if supported else {},
        "tier_name": (tier_name or "Fast") if supported else "",
        "tier_description": tier_desc if supported else "",
    }


__all__ = [
    "DEEP",
    "DEFAULT_LEVEL",
    "DEFAULT_SPEED",
    "HIGH",
    "LEVELS",
    "LEVEL_LABELS",
    "LOW",
    "MAX",
    "MEDIUM",
    "MINIMAL",
    "NONE",
    "OFFICIAL_LEVELS",
    "QUICK",
    "SPEED_FAST",
    "SPEED_LEVELS",
    "SPEED_STANDARD",
    "STANDARD",
    "SUPPORTED_PROVIDERS",
    "ULTRA",
    "VENDOR_EFFORT",
    "VENDOR_SPEED",
    "XHIGH",
    "capability",
    "is_reasoning_model",
    "normalize_level",
    "normalize_speed",
    "speed_capability",
    "supports_effort",
    "supports_speed",
    "vendor_effort",
    "vendor_service_tier",
]
