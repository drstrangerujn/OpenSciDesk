"""Shareable Lab Profile (``.osd-profile``) export, import, and scrubbing.

The profile bundle carries non-secret lab preferences only: a writing profile,
enabled skills, MCP presets, model guidance, an optional domain pack binding,
and a custom system prompt. Credentials and host/SSH metadata never leave the
machine, and IPv4 addresses are scrubbed before a bundle is exported or
imported.

See :mod:`openscidesk.review.writing_profile` for the persisted writing profile
schema and normalizer.
"""

from __future__ import annotations

import copy
import ipaddress
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from openscidesk.review.writing_profile import (
    DEFAULT_WRITING_PROFILE,
    load_writing_profile,
    normalize_writing_profile,
    save_writing_profile,
)

PROFILE_FORMAT = "openscidesk-lab-profile"
PROFILE_SCHEMA_VERSION = 1

SETTING_ACTIVE = "osd.lab_profile.active"
SETTING_MCP_PRESETS = "osd.lab_profile.mcp_presets"
SETTING_ENABLED_SKILLS = "osd.lab_profile.enabled_skills"
SETTING_MODEL_GUIDANCE = "osd.lab_profile.model_guidance"
SETTING_SYSTEM_PROMPT = "osd.lab_profile.system_prompt"
SETTING_DOMAIN_PACK_ID = "osd.lab_profile.domain_pack_id"

DEFAULT_ACADEMIC_WRITING_PROFILE: dict[str, Any] = {
    "voice_rules": (
        "Write formal, concise scientific prose in the requested language. "
        "Align verbs with evidence strength: use associational wording "
        "(associated with / correlated with / 相关) for cross-sectional or "
        "observational findings, never causal or driver verbs. Distinguish "
        "observed data, prior literature, and inference through ordinary verbs "
        "rather than mechanical labels. Preserve uncertainty, confidence "
        "intervals, negative results, and stated limitations; never invent or "
        "alter numbers, P values, sample sizes, identifiers, or citations. "
        "Lead with the main finding, avoid defensive framing and workflow "
        "meta-commentary, and remove AI filler clichés."
    ),
    "default_tone": "academic",
    "default_surface": "manuscript",
    "dont_use_words": [
        "赋能",
        "抓手",
        "显著赋能",
        "值得一提的是",
        "值得注意的是",
        "综上所述",
        "不难看出",
        "众所周知",
        "闭环",
        "三位一体",
        "双轮驱动",
        "同频共振",
        "深度融合",
        "环环相扣",
        "delve into",
        "tapestry",
        "testament to",
        "in conclusion, it is noteworthy",
        "It is worth noting",
        "pivotal",
        "groundbreaking",
        "game-changer",
        "paves the way for",
        "sheds light on",
        "underscores",
        "seamless",
    ],
    "preferred_terms": [
        "associated with",
        "correlated with",
        "suggests",
        "is consistent with",
        "相关",
        "提示",
    ],
}


# ---------------------------------------------------------------------------
# Sensitive-field scrubbing
# ---------------------------------------------------------------------------

# Exact lower snake_case key names that are always stripped. The policy is
# deliberately strict and matches whole key names (or snake-case segments) so
# benign metadata such as ``model_guidance`` survives while credential and
# host/SSH-shaped keys (``api_key``, ``ssh_hosts``, ``token``, ``hostname``,
# ``ip_address`` ...) are removed.
_SECRET_KEY_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "token",
        "tokens",
        "secret",
        "secrets",
        "password",
        "passwords",
        "passwd",
        "cookie",
        "cookies",
        "authorization",
        "private_key",
        "ssh_key",
        "access_token",
        "refresh_token",
        "credential",
        "credentials",
        "passphrase",
        "pwd",
        "access_key",
        "signing_key",
    }
)
_NETWORK_KEY_NAMES = frozenset(
    {
        "ssh_hosts",
        "ssh_host",
        "runbooks",
        "runbook",
        "proxy_jump",
        "hostname",
        "host",
        "hosts",
        "ip",
        "ip_address",
        "known_hosts",
        "ssh_config",
        "identity_file",
    }
)
_FORBIDDEN_KEY_NAMES = _SECRET_KEY_NAMES | _NETWORK_KEY_NAMES

# Single snake-case segments that flag a compound key (e.g. ``github_token``).
_FORBIDDEN_KEY_SEGMENTS = frozenset(
    {
        "token",
        "tokens",
        "secret",
        "secrets",
        "password",
        "passwords",
        "passwd",
        "passphrase",
        "pwd",
        "cookie",
        "cookies",
        "authorization",
        "credential",
        "credentials",
        "hostname",
        "host",
        "hosts",
        "ip",
        "runbook",
        "runbooks",
    }
)

# Collapsed compound markers catch prefixes/suffixes such as
# ``openai_api_key`` -> ``openaiapikey`` or ``ssh_hosts`` -> ``sshhosts``.
_FORBIDDEN_KEY_MARKERS = tuple(
    sorted(
        {
            name.replace("_", "")
            for name in _FORBIDDEN_KEY_NAMES
            if "_" in name or len(name) > 4
        }
        | {"apikey", "ipaddress", "sshhost", "sshhosts", "proxyjump", "identityfile"}
    )
)

_SECRET_STRING_PATTERNS = (
    # Prefix guards stop identifiers such as ``openscidesk-lab-profile`` from
    # matching the ``sk-`` token pattern while standalone keys still match.
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?<![A-Za-z0-9])[sr]k_(?:live|test)_[A-Za-z0-9]{8,}"),
    re.compile(r"(?<![A-Za-z0-9])gh[oprsu]_[A-Za-z0-9]{10,}"),
    re.compile(r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{10,}"),
    re.compile(r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{10,}"),
    re.compile(r"(?<![A-Za-z0-9])xox[abeprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Za-z])"),
    # JSON Web Token
    re.compile(r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    # https://user:password@host and "ssh user@host"
    re.compile(r"://[^\s/:@]{1,256}:[^\s/@]{1,256}@"),
    re.compile(r"\b(?:ssh|scp|sftp)\s[^\n]{0,200}?[\w.-]{1,64}@[\w-]", re.IGNORECASE),
    # password = hunter2; a digit is required so that prose such as
    # "password: required" survives.
    re.compile(
        r"\b(?:password|passwd|pwd|passphrase|secret|token|api[ _-]?key|access[ _-]?key)"
        r"\s{0,4}[=:]\s{0,4}(?=[^\s]{0,256}\d)[^\s]{6,}",
        re.IGNORECASE,
    ),
    re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{10,}"),
    re.compile(r"(?<![A-Za-z0-9])AIza[A-Za-z0-9_-]{10,}"),
    # The digit keeps prose such as "standard bearer throughout" intact.
    re.compile(r"\bBearer\s{1,4}(?=[^\s]{0,256}\d)[^\s]{8,}", re.IGNORECASE),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(
        r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
        r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
    ),
)

_MAX_NAME_CHARS = 120
_MAX_DESCRIPTION_CHARS = 1000
_MAX_ID_CHARS = 120
_MAX_PROMPT_CHARS = 8000
_MAX_MODEL_GUIDANCE_CHARS = 4000
_MAX_SKILLS = 64
_MAX_SKILL_CHARS = 120
_MAX_JSON_STRING_CHARS = 4000
_MAX_JSON_LIST_ITEMS = 128
_MAX_JSON_DICT_ITEMS = 128
_MAX_JSON_DEPTH = 12
_MAX_JSON_BLOB_CHARS = 65_536


def _normalize_key_name(key: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(key).strip().lower()).strip("_")


def _is_sensitive_key(key: Any) -> bool:
    """Return True when a dict key names a credential or host/SSH field."""
    normalized = _normalize_key_name(key)
    if not normalized:
        return False
    if normalized in _FORBIDDEN_KEY_NAMES:
        return True
    collapsed = normalized.replace("_", "")
    if collapsed in {name.replace("_", "") for name in _FORBIDDEN_KEY_NAMES}:
        return True
    if set(normalized.split("_")) & _FORBIDDEN_KEY_SEGMENTS:
        return True
    return any(marker in collapsed for marker in _FORBIDDEN_KEY_MARKERS)


_IPV6_CANDIDATE_RE = re.compile(r"(?<![\w:])[0-9A-Fa-f:]{3,39}(?![\w:])")


def _contains_ipv6(value: str) -> bool:
    for match in _IPV6_CANDIDATE_RE.finditer(value):
        if match.group(0).count(":") < 2:
            continue
        try:
            ipaddress.IPv6Address(match.group(0))
        except ValueError:
            continue
        return True
    return False


def _string_contains_sensitive_value(value: str) -> bool:
    return any(
        pattern.search(value) for pattern in _SECRET_STRING_PATTERNS
    ) or _contains_ipv6(value)


def _is_token_count(key: str, value: Any) -> bool:
    """``max_tokens: 4096`` is a model limit, not a credential."""
    return type(value) in (int, float) and "tokens" in _normalize_key_name(key).split("_")


def _scrub_value(value: Any, path: str, stripped: list[str]) -> Any:
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            child_path = f"{path}.{key}" if path else key
            if _string_contains_sensitive_value(key):
                redacted_path = (
                    f"{path}.<redacted_key>" if path else "<redacted_key>"
                )
                stripped.append(redacted_path)
                continue
            if _is_sensitive_key(key) and not _is_token_count(key, item):
                stripped.append(child_path)
                continue
            cleaned[key] = _scrub_value(item, child_path, stripped)
        return cleaned
    if isinstance(value, (list, tuple)):
        cleaned_list: list[Any] = []
        for index, item in enumerate(value):
            child_path = f"{path}[{index}]" if path else f"[{index}]"
            if isinstance(item, str) and _string_contains_sensitive_value(item):
                stripped.append(child_path)
                continue
            cleaned_list.append(_scrub_value(item, child_path, stripped))
        return cleaned_list
    if isinstance(value, str):
        if _string_contains_sensitive_value(value):
            stripped.append(path or "$")
            return ""
        return value
    if value is None or isinstance(value, (bool, int, float)):
        return value
    # Unknown JSON-ish object: stringify and scan as text.
    text = str(value)
    if _string_contains_sensitive_value(text):
        stripped.append(path or "$")
        return ""
    return text


def scrub_sensitive_fields(payload: Any) -> tuple[Any, list[str]]:
    """Recursively remove credential/SSH keys and secret/IP-like values.

    Returns ``(cleaned_payload, stripped_fields)`` where ``stripped_fields`` is
    a list of dotted JSON paths for removed keys or redacted values. Raw
    secret or IP values are never included in ``stripped_fields``.
    """
    stripped: list[str] = []
    cleaned = _scrub_value(payload, "", stripped)
    return cleaned, stripped


# ---------------------------------------------------------------------------
# Validation and normalization
# ---------------------------------------------------------------------------


def _clean_text(value: Any, field: str, *, default: str, max_chars: int) -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    cleaned = value.strip()
    if not cleaned:
        return default
    return cleaned[:max_chars]


def _clean_skill_list(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError("enabled_skills must be a list of strings")
    out: list[str] = []
    for entry in value:
        if not isinstance(entry, str):
            raise ValueError("enabled_skills entries must be strings")
        cleaned = entry.strip()[:_MAX_SKILL_CHARS]
        if cleaned and cleaned not in out:
            out.append(cleaned)
        if len(out) >= _MAX_SKILLS:
            break
    return out


def _cap_json_value(value: Any, field: str, depth: int = 0) -> Any:
    if depth > _MAX_JSON_DEPTH:
        raise ValueError(f"{field} is nested too deeply")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return value[:_MAX_JSON_STRING_CHARS]
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for index, (raw_key, item) in enumerate(value.items()):
            if index >= _MAX_JSON_DICT_ITEMS:
                break
            key = str(raw_key)[:_MAX_SKILL_CHARS]
            out[key] = _cap_json_value(item, field, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [
            _cap_json_value(item, field, depth + 1)
            for item in list(value)[:_MAX_JSON_LIST_ITEMS]
        ]
    raise ValueError(f"{field} must contain only JSON values")


def _clean_json_field(value: Any, field: str) -> Any:
    capped = _cap_json_value(value, field)
    try:
        encoded = json.dumps(capped, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be JSON-serializable") from exc
    if len(encoded) > _MAX_JSON_BLOB_CHARS:
        raise ValueError(f"{field} exceeds {_MAX_JSON_BLOB_CHARS} characters")
    return capped


def _clean_model_guidance(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()[:_MAX_MODEL_GUIDANCE_CHARS]
    if isinstance(value, (Mapping, list, tuple)):
        return _clean_json_field(value, "model_guidance")
    raise ValueError("model_guidance must be a string or JSON object/array")


def validate_lab_profile(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate, scrub, and normalize an ``.osd-profile`` payload."""
    if not isinstance(payload, Mapping):
        raise ValueError("lab profile payload must be a JSON object")
    if payload.get("format") != PROFILE_FORMAT:
        raise ValueError(f"format must be {PROFILE_FORMAT!r}")
    version = payload.get("schema_version")
    if type(version) is not int or version != PROFILE_SCHEMA_VERSION:
        raise ValueError(
            f"schema_version must be integer {PROFILE_SCHEMA_VERSION}"
        )

    scrubbed, stripped = scrub_sensitive_fields(dict(payload))
    if not isinstance(scrubbed, Mapping):
        raise ValueError("lab profile payload must be a JSON object")

    cleaned: dict[str, Any] = {
        "format": PROFILE_FORMAT,
        "schema_version": PROFILE_SCHEMA_VERSION,
        "name": _clean_text(
            scrubbed.get("name"),
            "name",
            default="Lab Research Profile",
            max_chars=_MAX_NAME_CHARS,
        ),
        "description": _clean_text(
            scrubbed.get("description"),
            "description",
            default="",
            max_chars=_MAX_DESCRIPTION_CHARS,
        ),
        "domain_pack_id": _clean_text(
            scrubbed.get("domain_pack_id"),
            "domain_pack_id",
            default="",
            max_chars=_MAX_ID_CHARS,
        ),
        "custom_system_prompt": _clean_text(
            scrubbed.get("custom_system_prompt"),
            "custom_system_prompt",
            default="",
            max_chars=_MAX_PROMPT_CHARS,
        ),
    }

    if scrubbed.get("writing_profile") is not None:
        writing_raw = scrubbed.get("writing_profile")
        if not isinstance(writing_raw, Mapping):
            raise ValueError("writing_profile must be a JSON object")
        cleaned["writing_profile"] = normalize_writing_profile(writing_raw)

    if "enabled_skills" in scrubbed and scrubbed.get("enabled_skills") is not None:
        cleaned["enabled_skills"] = _clean_skill_list(scrubbed.get("enabled_skills"))

    if "mcp_presets" in scrubbed and scrubbed.get("mcp_presets") is not None:
        mcp_raw = scrubbed.get("mcp_presets")
        if not isinstance(mcp_raw, (list, tuple, Mapping)):
            raise ValueError("mcp_presets must be a JSON array or object")
        cleaned["mcp_presets"] = _clean_json_field(mcp_raw, "mcp_presets")

    if "model_guidance" in scrubbed and scrubbed.get("model_guidance") is not None:
        cleaned["model_guidance"] = _clean_model_guidance(
            scrubbed.get("model_guidance")
        )

    return {"profile": cleaned, "stripped_fields": stripped}


# ---------------------------------------------------------------------------
# Default writing preset seeding
# ---------------------------------------------------------------------------


def seed_default_writing_profile(
    store: Any, *, force: bool = False
) -> dict[str, Any]:
    """Seed the bundled academic writing preset into ``osd.writing.profile``.

    Without ``force`` this only writes when the stored profile is unset or
    still identical to the untouched built-in default (empty rules/phrases and
    default tone/surface). Existing user customizations are never overwritten.
    """
    current = load_writing_profile(store)
    untouched = (
        not current.get("voice_rules")
        and not current.get("dont_use_words")
        and not current.get("preferred_terms")
        and current.get("default_tone") == DEFAULT_WRITING_PROFILE["default_tone"]
        and current.get("default_surface") == DEFAULT_WRITING_PROFILE["default_surface"]
    )
    if not force and not untouched:
        return {"profile": current, "seeded": False}

    preset = copy.deepcopy(DEFAULT_ACADEMIC_WRITING_PROFILE)
    if store is None or not callable(getattr(store, "set_setting", None)):
        return {"profile": normalize_writing_profile(preset), "seeded": False}
    saved = save_writing_profile(store, preset)
    return {"profile": saved, "seeded": True}


# ---------------------------------------------------------------------------
# Export / import
# ---------------------------------------------------------------------------


def _read_setting_raw(store: Any, key: str) -> Any:
    if store is None or not callable(getattr(store, "get_setting", None)):
        return None
    return store.get_setting(key)


def _setting_text(store: Any, key: str, fallback: str) -> str:
    raw = _read_setting_raw(store, key)
    if raw is None or raw == "":
        return fallback
    if isinstance(raw, str):
        return raw
    return str(raw)


def _setting_json(store: Any, key: str, fallback: Any) -> Any:
    raw = _read_setting_raw(store, key)
    if raw is None or raw == "":
        return fallback
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return fallback


def export_lab_profile(
    store: Any,
    *,
    name: str = "Lab Research Profile",
    description: str = "",
    domain_pack_id: str | None = None,
    enabled_skills: list[str] | None = None,
    mcp_presets: Any = None,
    model_guidance: Any = None,
    custom_system_prompt: str = "",
) -> dict[str, Any]:
    """Build a scrubbed, JSON-serializable ``.osd-profile`` bundle."""
    resolved_domain = _setting_text(
        store,
        SETTING_DOMAIN_PACK_ID,
        "" if domain_pack_id is None else str(domain_pack_id),
    )
    resolved_skills = _setting_json(
        store, SETTING_ENABLED_SKILLS, [] if enabled_skills is None else enabled_skills
    )
    resolved_mcp = _setting_json(
        store, SETTING_MCP_PRESETS, [] if mcp_presets is None else mcp_presets
    )
    resolved_guidance = _setting_json(
        store,
        SETTING_MODEL_GUIDANCE,
        "" if model_guidance is None else model_guidance,
    )
    resolved_prompt = _setting_text(store, SETTING_SYSTEM_PROMPT, custom_system_prompt)

    bundle: dict[str, Any] = {
        "format": PROFILE_FORMAT,
        "schema_version": PROFILE_SCHEMA_VERSION,
        "name": name,
        "description": description,
        "domain_pack_id": resolved_domain,
        "writing_profile": load_writing_profile(store),
        "enabled_skills": resolved_skills,
        "mcp_presets": resolved_mcp,
        "model_guidance": resolved_guidance,
        "custom_system_prompt": resolved_prompt,
    }
    scrubbed, stripped = scrub_sensitive_fields(bundle)
    cleaned = validate_lab_profile(scrubbed)["profile"]
    if stripped:
        cleaned["stripped_fields"] = stripped
    return cleaned


def _import_sections(
    profile: Mapping[str, Any], applied_settings: list[str], writing_applied: bool
) -> list[dict[str, Any]]:
    """Say what importing each part of a profile really did.

    ``applied``: it is part of the context agents are given. ``reference``: saved, and
    exported again, but nothing reads it, so someone has to act on it by hand.
    ``not_applied``: in the file, but not saved. ``not_included``: absent or empty.
    """
    writing = profile.get("writing_profile") or {}
    rows = (
        ("writing_profile", any(writing.values()), writing_applied, "applied"),
        (
            "custom_system_prompt",
            bool(profile["custom_system_prompt"]),
            SETTING_SYSTEM_PROMPT in applied_settings,
            "applied",
        ),
        (
            "enabled_skills",
            bool(profile.get("enabled_skills")),
            SETTING_ENABLED_SKILLS in applied_settings,
            "reference",
        ),
        (
            "mcp_presets",
            bool(profile.get("mcp_presets")),
            SETTING_MCP_PRESETS in applied_settings,
            "reference",
        ),
        (
            "model_guidance",
            bool(profile.get("model_guidance")),
            SETTING_MODEL_GUIDANCE in applied_settings,
            "reference",
        ),
        (
            "domain_pack_id",
            bool(profile["domain_pack_id"]),
            SETTING_DOMAIN_PACK_ID in applied_settings,
            "reference",
        ),
    )
    return [
        {
            "id": section,
            "status": (
                "not_included" if not present else saved_as if saved else "not_applied"
            ),
        }
        for section, present, saved, saved_as in rows
    ]


def import_lab_profile(
    store: Any,
    payload: Mapping[str, Any],
    *,
    apply_writing: bool = True,
    apply_domain_pack: bool = False,
) -> dict[str, Any]:
    """Validate and persist a scrubbed ``.osd-profile`` bundle.

    A field that is empty, missing, or emptied by scrubbing never replaces what
    this workspace already has.
    """
    validated = validate_lab_profile(payload)
    profile = validated["profile"]
    stripped = validated["stripped_fields"]

    applied_settings: list[str] = []
    can_write = store is not None and callable(getattr(store, "set_setting", None))

    if can_write:
        store.set_setting(SETTING_ACTIVE, "true")
        applied_settings.append(SETTING_ACTIVE)
        if profile.get("enabled_skills"):
            store.set_setting(
                SETTING_ENABLED_SKILLS,
                json.dumps(profile["enabled_skills"], ensure_ascii=False),
            )
            applied_settings.append(SETTING_ENABLED_SKILLS)
        if profile.get("mcp_presets"):
            store.set_setting(
                SETTING_MCP_PRESETS,
                json.dumps(profile["mcp_presets"], ensure_ascii=False),
            )
            applied_settings.append(SETTING_MCP_PRESETS)
        if profile.get("model_guidance"):
            store.set_setting(
                SETTING_MODEL_GUIDANCE,
                json.dumps(profile["model_guidance"], ensure_ascii=False),
            )
            applied_settings.append(SETTING_MODEL_GUIDANCE)
        if profile["custom_system_prompt"]:
            store.set_setting(SETTING_SYSTEM_PROMPT, profile["custom_system_prompt"])
            applied_settings.append(SETTING_SYSTEM_PROMPT)
        if apply_domain_pack and profile["domain_pack_id"]:
            store.set_setting(SETTING_DOMAIN_PACK_ID, profile["domain_pack_id"])
            applied_settings.append(SETTING_DOMAIN_PACK_ID)

    writing_applied = False
    if apply_writing and "writing_profile" in profile and can_write:
        incoming = {key: value for key, value in profile["writing_profile"].items() if value}
        save_writing_profile(store, {**load_writing_profile(store), **incoming})
        writing_applied = True

    applied = {
        "writing_profile": writing_applied,
        "domain_pack": SETTING_DOMAIN_PACK_ID in applied_settings,
        "settings": applied_settings,
    }
    summary = {
        "name": profile["name"],
        "description": profile["description"],
        "domain_pack_id": profile["domain_pack_id"],
        "enabled_skills_count": len(profile.get("enabled_skills", [])),
        "has_mcp_presets": "mcp_presets" in profile,
        "has_writing_profile": "writing_profile" in profile,
    }
    return {
        "ok": True,
        "summary": summary,
        "profile": profile,
        "stripped_fields": stripped,
        "applied": applied,
        "sections": _import_sections(profile, applied_settings, writing_applied),
    }


def installed_system_prompt(store: Any) -> str:
    """The imported prompt that every agent turn starts with, or ``""``."""
    return _setting_text(store, SETTING_SYSTEM_PROMPT, "").strip()


def remove_system_prompt(store: Any) -> bool:
    """Stop using the imported prompt; return whether there was one.

    Importing cannot do this: an empty field never replaces a saved value.
    """
    present = bool(installed_system_prompt(store))
    deleter = getattr(store, "delete_setting", None)
    if callable(deleter):
        deleter(SETTING_SYSTEM_PROMPT)
        return present
    raw = getattr(store, "raw_store", None)
    if raw is not None and callable(getattr(raw, "tx", None)):
        with raw.tx() as db:
            db.execute("DELETE FROM setting WHERE key = ?", (SETTING_SYSTEM_PROMPT,))
        return present
    if callable(getattr(store, "set_setting", None)):
        store.set_setting(SETTING_SYSTEM_PROMPT, "")
    return present


# ---------------------------------------------------------------------------
# Bundled writing skill status
# ---------------------------------------------------------------------------


def bundled_writing_skill_status() -> dict[str, Any]:
    """Report whether the public ``cn-academic-writing`` skill is bundled."""
    repo_root = Path(__file__).resolve().parents[1]
    skill_dir = repo_root / "skills" / "cn-academic-writing"
    skill_md = skill_dir / "SKILL.md"
    cn_check = skill_dir / "scripts" / "cn_writing_check.py"
    humanizer = skill_dir / "scripts" / "humanizer_check.py"
    references = skill_dir / "references"
    status = {
        "name": "cn-academic-writing",
        "path": str(skill_dir),
        "skill_md": skill_md.is_file(),
        "cn_writing_check": cn_check.is_file(),
        "humanizer_check": humanizer.is_file(),
        "references": references.is_dir(),
        "skill_md_path": str(skill_md),
        "cn_writing_check_path": str(cn_check),
        "humanizer_check_path": str(humanizer),
        "references_path": str(references),
    }
    status["complete"] = bool(
        status["skill_md"]
        and status["cn_writing_check"]
        and status["humanizer_check"]
        and status["references"]
    )
    return status


# ---------------------------------------------------------------------------
# HTTP route handler
# ---------------------------------------------------------------------------


def handle(
    handler: Any,
    method: str,
    rest: str,
    query: dict,
    cfg: Any,
    store: Any,
    runner: Any,
) -> bool:
    if rest and not rest.startswith("/"):
        rest = "/" + rest
    if (method, rest) not in {
        ("GET", "/export"),
        ("POST", "/import"),
        ("GET", "/system-prompt"),
        ("POST", "/system-prompt/remove"),
        ("GET", "/writing-preset"),
        ("POST", "/writing-preset/apply"),
    }:
        return False
    try:
        if method == "GET" and rest == "/export":
            bundle = export_lab_profile(store)
            handler._json({"ok": True, **bundle}, 200)
            return True
        if method == "POST" and rest == "/import":
            body = handler._body()
            apply_writing = (
                body.get("apply_writing", True) if isinstance(body, Mapping) else True
            )
            if not isinstance(apply_writing, bool):
                raise ValueError("apply_writing must be a boolean")
            result = import_lab_profile(store, body, apply_writing=apply_writing)
            handler._json(result, 200)
            return True
        if method == "GET" and rest == "/system-prompt":
            prompt = installed_system_prompt(store)
            handler._json({"ok": True, "custom_system_prompt": prompt}, 200)
            return True
        if rest == "/system-prompt/remove":
            handler._json({"ok": True, "removed": remove_system_prompt(store)}, 200)
            return True
        if method == "GET" and rest == "/writing-preset":
            handler._json(
                {
                    "ok": True,
                    "default_profile": copy.deepcopy(DEFAULT_ACADEMIC_WRITING_PROFILE),
                    "current_profile": load_writing_profile(store),
                    "bundled_skill": bundled_writing_skill_status(),
                },
                200,
            )
            return True
        body = handler._body()
        if not isinstance(body, Mapping):
            raise ValueError("request body must be a JSON object")
        force = body.get("force", False)
        if not isinstance(force, bool):
            raise ValueError("force must be a boolean")
        result = seed_default_writing_profile(store, force=force)
        handler._json({"ok": True, **result}, 200)
        return True
    except (TypeError, ValueError, RecursionError) as exc:
        message = (
            str(exc)
            if isinstance(exc, ValueError)
            else "invalid lab profile request"
        )
        handler._json({"ok": False, "error": message}, 400)
        return True
