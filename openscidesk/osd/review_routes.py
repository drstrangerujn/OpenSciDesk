"""Zero-openai4s `/osd/review/*` handlers for prompt, writing profile, and style lint."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from openscidesk.domain_packs.builtin_packs import GENERAL_SCIENCE
from openscidesk.domain_packs.registry import DomainPackRegistry
from openscidesk.osd.errors import OsdError
from openscidesk.review.reviewer import load_prompt
from openscidesk.review.style_lint import lint_scientific_style
from openscidesk.review.writing_profile import (
    WRITING_SURFACES,
    WRITING_TONES,
    load_writing_profile,
    render_writing_profile_prompt,
    save_writing_profile,
)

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
    """Load persisted review prompt config from store, falling back to defaults."""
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
    """Validate, merge, and persist updated review prompt configuration."""
    if not isinstance(patch, Mapping):
        raise ValueError("review prompt configuration must be a JSON object")
    current = load_review_prompt_config(store)
    merged = {**current}
    for key in DEFAULT_PROMPT_CONFIG:
        if key not in patch:
            continue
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
        store.set_setting(
            PROMPT_CONFIG_SETTING,
            json.dumps(normalized, ensure_ascii=False),
        )
    return normalized


def _resolve_pack(cfg: Any, domain_pack: str = "") -> dict[str, Any]:
    data_dir = getattr(cfg, "data_dir", None)
    if not data_dir:
        if domain_pack and domain_pack != GENERAL_SCIENCE.id:
            raise OsdError(404, "domain pack not found", "not_found")
        return GENERAL_SCIENCE.to_dict()
    registry = DomainPackRegistry(data_dir)
    if domain_pack:
        pack = registry.get(domain_pack)
        if pack is None:
            raise OsdError(404, "domain pack not found", "not_found")
        return pack.to_dict()
    return registry.resolve()


def _effective_system_prompt(prompt_cfg: Mapping[str, Any], pack: Mapping[str, Any]) -> str:
    sections = [load_prompt().strip()]
    profile_meta = REVIEW_RIGOR_PROFILES.get(
        str(prompt_cfg.get("rigor_profile") or "brutal_peer_review"),
        REVIEW_RIGOR_PROFILES["brutal_peer_review"],
    )
    sections.append(f"RIGOR PROFILE: {profile_meta['id']} — {profile_meta['description_en']}")
    checklist = [str(x).strip() for x in (pack.get("review_checklist") or ()) if str(x).strip()]
    if checklist:
        sections.append("DOMAIN CHECKLIST:\n" + "\n".join(f"- {item}" for item in checklist))
    rules = [str(x).strip() for x in (pack.get("system_rules") or ()) if str(x).strip()]
    if rules:
        sections.append("DOMAIN RULES:\n" + "\n".join(f"- {item}" for item in rules))
    custom = str(prompt_cfg.get("custom_reviewer_prompt") or "").strip()
    if custom:
        sections.append(f"CUSTOM REVIEWER INSTRUCTIONS:\n{custom}")
    redlines = str(prompt_cfg.get("project_redlines") or "").strip()
    if redlines:
        sections.append(f"PROJECT REDLINES:\n{redlines}")
    return "\n\n".join(sections)


def _effective_repair_prompt(enable_pushback: bool) -> str:
    base = (
        "Revise only the flagged claims or code grounded in packet evidence. "
        "Preserve all verified numbers and negative results."
    )
    if not enable_pushback:
        return base
    return (
        f"{base} If a reviewer finding contradicts the raw output or code, "
        "push back concisely with the exact contradicting evidence quote."
    )


def _prompt_payload(cfg: Any, store: Any, domain_pack: str = "") -> dict[str, Any]:
    prompt_cfg = load_review_prompt_config(store)
    pack = _resolve_pack(cfg, domain_pack)
    return {
        "ok": True,
        "config": prompt_cfg,
        "profiles": list(REVIEW_RIGOR_PROFILES.values()),
        "active_domain_pack": {
            "id": pack.get("id") or GENERAL_SCIENCE.id,
            "name_zh": pack.get("name_zh") or pack.get("id") or "",
            "name_en": pack.get("name_en") or pack.get("id") or "",
            "review_checklist": list(pack.get("review_checklist") or ()),
            "system_rules": list(pack.get("system_rules") or ()),
        },
        "effective_system_prompt": _effective_system_prompt(prompt_cfg, pack),
        "effective_repair_prompt": _effective_repair_prompt(
            bool(prompt_cfg.get("enable_pushback_protocol", True))
        ),
    }


def _writing_payload(profile: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "profile": dict(profile),
        "tones": list(WRITING_TONES.values()),
        "surfaces": list(WRITING_SURFACES.values()),
        "rendered_prompt": render_writing_profile_prompt(profile),
    }


def handle(
    handler: Any,
    method: str,
    sub: str,
    query: dict[str, list[str]],
    cfg: Any,
    store: Any,
    runner: Any,
) -> bool:
    """Handle `/osd/review/*` routes."""
    del runner
    m = str(method or "").upper()

    if m == "GET" and sub == "/prompt":
        domain_pack = str((query.get("domain_pack") or [""])[0] or "").strip()
        handler._json(_prompt_payload(cfg, store, domain_pack), 200)
        return True

    if m == "PUT" and sub == "/prompt":
        body = handler._body()
        domain_pack = str(body.get("domain_pack") or "").strip()
        save_review_prompt_config(store, body)
        handler._json(_prompt_payload(cfg, store, domain_pack), 200)
        return True

    if m == "GET" and sub == "/writing-profile":
        handler._json(_writing_payload(load_writing_profile(store)), 200)
        return True

    if m == "PUT" and sub == "/writing-profile":
        body = handler._body()
        profile = save_writing_profile(store, body)
        handler._json(_writing_payload(profile), 200)
        return True

    if m == "POST" and sub == "/lint-style":
        body = handler._body()
        text = body.get("text", "")
        if not isinstance(text, str):
            raise ValueError("text must be a string")
        domain_pack = str(body.get("domain_pack") or GENERAL_SCIENCE.id).strip()
        profile = load_writing_profile(store)
        violations = lint_scientific_style(
            text,
            domain_pack=domain_pack or GENERAL_SCIENCE.id,
            custom_banned=list(profile.get("dont_use_words") or ()),
        )
        handler._json(
            {"ok": True, "violations": violations, "passed": len(violations) == 0},
            200,
        )
        return True

    return False
