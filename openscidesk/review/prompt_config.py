"""Persistent review prompt rigor presets and project redline configuration."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

PROMPT_CONFIG_SETTING = "osd.review.prompt_config"
MAX_PROMPT_CHARS = 4000

REVIEW_RIGOR_PROFILES: dict[str, dict[str, str]] = {
    "brutal_peer_review": {
        "id": "brutal_peer_review",
        "label_zh": "严格同行审阅（默认）",
        "label_en": "Rigorous Peer Review (Default)",
        "description_zh": "实事求是核查代码逻辑、统计口径、因果边界与负面结果，无硬伤即通过，不吹毛求疵。",
        "description_en": (
            "Rigorous, evidence-grounded critique checking code logic, statistical/cohort rigor, "
            "causal scope, and omitted negative results — passes sound work without nitpicking."
        ),
    },
    "standard": {
        "id": "standard",
        "label_zh": "常规核查",
        "label_en": "Standard Fact & Numeric Audit",
        "description_zh": "核查事实一致、数值、引文与领域清单。",
        "description_en": "Balanced audit of factual claims, artifact numbers, citations, and checklist items.",
    },
    "strict_submission": {
        "id": "strict_submission",
        "label_zh": "投稿与标书预检",
        "label_en": "Pre-Submission & Grant Audit",
        "description_zh": "加严方法参数、图表口径与合规要求。",
        "description_en": (
            "Strict pre-submission audit tightening novelty scope, reproducibility parameters, "
            "figure/prose alignment, and compliance redlines."
        ),
    },
}

DEFAULT_PROMPT_CONFIG: dict[str, Any] = {
    "rigor_profile": "brutal_peer_review",
    "custom_reviewer_prompt": "",
    "project_redlines": "",
    "enable_pushback_protocol": True,
}


def normalize_prompt_config(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize review prompt configuration against safe bounds."""
    data = raw if isinstance(raw, Mapping) else {}
    profile = str(data.get("rigor_profile") or DEFAULT_PROMPT_CONFIG["rigor_profile"]).strip()
    if profile not in REVIEW_RIGOR_PROFILES:
        profile = str(DEFAULT_PROMPT_CONFIG["rigor_profile"])
    custom = data.get("custom_reviewer_prompt")
    if custom is None:
        custom_text = ""
    elif isinstance(custom, str):
        custom_text = custom.strip()[:MAX_PROMPT_CHARS]
    else:
        raise ValueError("custom_reviewer_prompt must be a string")
    redlines = data.get("project_redlines")
    if redlines is None:
        redline_text = ""
    elif isinstance(redlines, str):
        redline_text = redlines.strip()[:MAX_PROMPT_CHARS]
    else:
        raise ValueError("project_redlines must be a string")
    pushback = data.get("enable_pushback_protocol")
    if pushback is None:
        enable_pushback = bool(DEFAULT_PROMPT_CONFIG["enable_pushback_protocol"])
    elif isinstance(pushback, bool):
        enable_pushback = pushback
    else:
        raise ValueError("enable_pushback_protocol must be a boolean")
    return {
        "rigor_profile": profile,
        "custom_reviewer_prompt": custom_text,
        "project_redlines": redline_text,
        "enable_pushback_protocol": enable_pushback,
    }


def load_review_prompt_config(store: Any) -> dict[str, Any]:
    """Load persisted review prompt config from Store, falling back safely to defaults."""
    if store is None or not callable(getattr(store, "get_setting", None)):
        return dict(DEFAULT_PROMPT_CONFIG)
    raw = store.get_setting(PROMPT_CONFIG_SETTING)
    if not raw:
        return dict(DEFAULT_PROMPT_CONFIG)
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        return normalize_prompt_config(parsed)
    except (TypeError, ValueError):
        return dict(DEFAULT_PROMPT_CONFIG)


def save_review_prompt_config(store: Any, patch: Mapping[str, Any]) -> dict[str, Any]:
    """Validate, merge, and persist updated review prompt configuration in Store."""
    if not isinstance(patch, Mapping):
        raise ValueError("review prompt configuration must be a JSON object")
    current = load_review_prompt_config(store)
    merged = {**current}
    for key in DEFAULT_PROMPT_CONFIG:
        if key in patch:
            value = patch[key]
            if key == "rigor_profile":
                if not isinstance(value, str) or value.strip() not in REVIEW_RIGOR_PROFILES:
                    raise ValueError(
                        "rigor_profile must be one of: " + ", ".join(REVIEW_RIGOR_PROFILES)
                    )
                merged[key] = value.strip()
            elif key in ("custom_reviewer_prompt", "project_redlines"):
                if not isinstance(value, str):
                    raise ValueError(f"{key} must be a string")
                if len(value.strip()) > MAX_PROMPT_CHARS:
                    raise ValueError(f"{key} must not exceed {MAX_PROMPT_CHARS} characters")
                merged[key] = value.strip()
            elif key == "enable_pushback_protocol":
                if not isinstance(value, bool):
                    raise ValueError("enable_pushback_protocol must be a boolean")
                merged[key] = value
    normalized = normalize_prompt_config(merged)
    if store is not None and callable(getattr(store, "set_setting", None)):
        store.set_setting(PROMPT_CONFIG_SETTING, json.dumps(normalized, ensure_ascii=False))
    return normalized
