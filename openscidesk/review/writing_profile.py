"""Persistent Voice x Tone x Surface writing profile and custom banned-phrase memory."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

WRITING_PROFILE_SETTING = "osd.writing.profile"
_MAX_TEXT_CHARS = 2000
_MAX_PHRASES = 100
_MAX_PHRASE_LEN = 120

WRITING_TONES: dict[str, dict[str, str]] = {
    "lab_notebook": {
        "id": "lab_notebook",
        "label_zh": "简洁直白（默认）",
        "label_en": "Lab Notebook (Direct & Concise)",
    },
    "academic": {
        "id": "academic",
        "label_zh": "学术论文",
        "label_en": "Academic Manuscript (Formal)",
    },
    "grant": {
        "id": "grant",
        "label_zh": "基金标书",
        "label_en": "Grant Proposal (Structured Hypothesis)",
    },
    "executive": {
        "id": "executive",
        "label_zh": "简明汇报",
        "label_en": "Executive Brief (Decision-First)",
    },
}

WRITING_SURFACES: dict[str, dict[str, str]] = {
    "analysis_report": {
        "id": "analysis_report",
        "label_zh": "分析报告（Markdown / 表格）",
        "label_en": "Analysis Report",
    },
    "manuscript": {
        "id": "manuscript",
        "label_zh": "期刊论文（.docx / LaTeX）",
        "label_en": "Manuscript (.docx / LaTeX)",
    },
    "grant_proposal": {
        "id": "grant_proposal",
        "label_zh": "科研基金标书",
        "label_en": "Grant Proposal",
    },
    "message": {
        "id": "message",
        "label_zh": "日常简短回复",
        "label_en": "Lab Update Message",
    },
}

DEFAULT_WRITING_PROFILE: dict[str, Any] = {
    "voice_rules": "",
    "default_tone": "lab_notebook",
    "default_surface": "analysis_report",
    "dont_use_words": [],
    "preferred_terms": [],
}


def _normalize_phrase_list(raw: Any, *, field_name: str) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        items = [part.strip() for part in raw.replace("，", ",").replace("\n", ",").split(",")]
    elif isinstance(raw, (list, tuple)):
        items = []
        for entry in raw:
            if not isinstance(entry, str):
                raise ValueError(f"{field_name} entries must be strings")
            cleaned = entry.strip()
            if cleaned:
                items.append(cleaned)
    else:
        raise ValueError(f"{field_name} must be a list of strings or delimited text")
    out: list[str] = []
    for item in items:
        if not item:
            continue
        clipped = item[:_MAX_PHRASE_LEN]
        if clipped not in out:
            out.append(clipped)
        if len(out) >= _MAX_PHRASES:
            break
    return out


def normalize_writing_profile(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize Voice x Tone x Surface configuration."""
    data = raw if isinstance(raw, Mapping) else {}
    voice_raw = data.get("voice_rules", "")
    if voice_raw is None:
        voice_rules = ""
    elif isinstance(voice_raw, str):
        voice_rules = voice_raw.strip()[:_MAX_TEXT_CHARS]
    else:
        raise ValueError("voice_rules must be a string")

    tone = str(data.get("default_tone") or DEFAULT_WRITING_PROFILE["default_tone"]).strip()
    if tone not in WRITING_TONES:
        tone = str(DEFAULT_WRITING_PROFILE["default_tone"])

    surface = str(
        data.get("default_surface") or DEFAULT_WRITING_PROFILE["default_surface"]
    ).strip()
    if surface not in WRITING_SURFACES:
        surface = str(DEFAULT_WRITING_PROFILE["default_surface"])

    dont_use = _normalize_phrase_list(data.get("dont_use_words"), field_name="dont_use_words")
    preferred = _normalize_phrase_list(data.get("preferred_terms"), field_name="preferred_terms")
    return {
        "voice_rules": voice_rules,
        "default_tone": tone,
        "default_surface": surface,
        "dont_use_words": dont_use,
        "preferred_terms": preferred,
    }


def load_writing_profile(store: Any) -> dict[str, Any]:
    """Load persisted Voice x Tone x Surface writing profile safely."""
    if store is None or not callable(getattr(store, "get_setting", None)):
        return {**DEFAULT_WRITING_PROFILE, "dont_use_words": [], "preferred_terms": []}
    raw = store.get_setting(WRITING_PROFILE_SETTING)
    if not raw:
        return {**DEFAULT_WRITING_PROFILE, "dont_use_words": [], "preferred_terms": []}
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        return normalize_writing_profile(parsed)
    except (TypeError, ValueError):
        return {**DEFAULT_WRITING_PROFILE, "dont_use_words": [], "preferred_terms": []}


def save_writing_profile(store: Any, patch: Mapping[str, Any]) -> dict[str, Any]:
    """Validate, merge, and persist Voice x Tone x Surface configuration."""
    if not isinstance(patch, Mapping):
        raise ValueError("writing profile payload must be a JSON object")
    current = load_writing_profile(store)
    merged = {**current}
    if "voice_rules" in patch:
        raw_voice = patch["voice_rules"]
        if not isinstance(raw_voice, str):
            raise ValueError("voice_rules must be a string")
        if len(raw_voice.strip()) > _MAX_TEXT_CHARS:
            raise ValueError(f"voice_rules must not exceed {_MAX_TEXT_CHARS} characters")
        merged["voice_rules"] = raw_voice.strip()
    if "default_tone" in patch:
        tone = patch["default_tone"]
        if not isinstance(tone, str) or tone.strip() not in WRITING_TONES:
            raise ValueError("default_tone must be one of: " + ", ".join(WRITING_TONES))
        merged["default_tone"] = tone.strip()
    if "default_surface" in patch:
        surface = patch["default_surface"]
        if not isinstance(surface, str) or surface.strip() not in WRITING_SURFACES:
            raise ValueError("default_surface must be one of: " + ", ".join(WRITING_SURFACES))
        merged["default_surface"] = surface.strip()
    if "dont_use_words" in patch:
        merged["dont_use_words"] = _normalize_phrase_list(
            patch["dont_use_words"], field_name="dont_use_words"
        )
    if "preferred_terms" in patch:
        merged["preferred_terms"] = _normalize_phrase_list(
            patch["preferred_terms"], field_name="preferred_terms"
        )
    if "learn_dont_use" in patch and patch["learn_dont_use"] is not None:
        learned = _normalize_phrase_list(
            patch["learn_dont_use"], field_name="learn_dont_use"
        )
        combined = list(merged.get("dont_use_words") or [])
        for phrase in learned:
            if phrase not in combined and len(combined) < _MAX_PHRASES:
                combined.append(phrase)
        merged["dont_use_words"] = combined
    normalized = normalize_writing_profile(merged)
    if store is not None and callable(getattr(store, "set_setting", None)):
        store.set_setting(
            WRITING_PROFILE_SETTING,
            json.dumps(normalized, ensure_ascii=False),
        )
    return normalized


def learn_banned_phrase(store: Any, phrase: str) -> dict[str, Any]:
    """Append a user-corrected phrase to persistent dont_use_words."""
    if not isinstance(phrase, str) or not phrase.strip():
        raise ValueError("phrase must be a non-empty string")
    return save_writing_profile(store, {"learn_dont_use": [phrase.strip()]})


def render_writing_profile_prompt(profile: Mapping[str, Any]) -> str:
    """Format persisted Voice x Tone x Surface preferences for session prompt synthesis."""
    normalized = normalize_writing_profile(profile)
    tone_label = WRITING_TONES[normalized["default_tone"]]["label_en"]
    surface_label = WRITING_SURFACES[normalized["default_surface"]]["label_en"]
    lines = [
        "# Writing Profile (Voice x Tone x Surface)",
        f"- Tone: {tone_label}",
        f"- Default Surface: {surface_label}",
    ]
    if normalized["voice_rules"]:
        lines.append(f"- Persistent Voice & Framing Rules: {normalized['voice_rules']}")
    if normalized["preferred_terms"]:
        lines.append(
            "- Preferred Terminology: " + ", ".join(normalized["preferred_terms"])
        )
    if normalized["dont_use_words"]:
        lines.append(
            "- Forbidden Phrasing (applies to deliverable prose only; never alter "
            "code identifiers, file paths, or verbatim quotations): "
            + ", ".join(normalized["dont_use_words"])
        )
    return "\n".join(lines)
