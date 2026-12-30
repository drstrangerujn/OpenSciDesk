"""Automatic T0-T3 review tier classification for OpenSciDesk turns."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

ReviewTier = Literal["T0", "T1", "T2", "T3"]

_DELIVERABLE_EXTENSIONS = frozenset(
    {
        ".pptx",
        ".xlsx",
        ".xls",
        ".docx",
        ".csv",
        ".tsv",
        ".pdf",
        ".png",
        ".svg",
        ".jpg",
        ".jpeg",
        ".html",
    }
)
_MANUSCRIPT_OR_AUDIT_RE = re.compile(
    r"\b(?:manuscript|grant|specific aims|methods|peer[- ]review|audit|verify|statistical|"
    r"meta[- ]analysis|manuscript draft)\b|"
    r"(?:论文|基金|标书|开题|审阅|核查|统计|显著性|Meta分析)",
    re.IGNORECASE,
)
_NUMERIC_OR_CITATION_RE = re.compile(
    r"\b(?:doi\s*:\s*10\.|pmid\s*:\s*\d+|"
    r"(?:n|p|p[- ]?val(?:ue)?|hr|or|rr|r)\s*[<=>]\s*-?(?:\d+(?:\.\d+)?|\.\d+)(?:e[-+]?\d+)?|"
    r"(?:hr|or|rr)\s+(?:was|is|of)\s+\d+(?:\.\d+)?|"
    r"fdr|log2fc)\b|"
    r"\d+(?:\.\d+)?%",
    re.IGNORECASE,
)
_TRIVIAL_REQUEST_RE = re.compile(
    r"^(?:hi|hello|hey|thanks|thank you|ok|okay|ping|test|你好|谢谢|收到|好的|在吗)[.!?\s。！？]*$",
    re.IGNORECASE,
)
_TIER_SCOPES: dict[ReviewTier, tuple[str, ...]] = {
    "T0": ("l0_integrity",),
    "T1": ("l0_integrity", "reasoning_fidelity", "citation_check"),
    "T2": ("l0_integrity", "artifact_structure", "goal_coverage", "numeric_fidelity"),
    "T3": (
        "l0_integrity",
        "artifact_structure",
        "goal_coverage",
        "numeric_fidelity",
        "statistical_rigor",
        "claim_audit",
    ),
}


@dataclass(frozen=True)
class ReviewTierDecision:
    """Routing decision specifying automatic background review depth for one turn."""

    tier: ReviewTier
    reason: str
    should_run_l2: bool
    check_scope: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "reason": self.reason,
            "should_run_l2": self.should_run_l2,
            "check_scope": list(self.check_scope),
        }


def _artifact_names(artifacts: Sequence[dict[str, Any] | str]) -> list[str]:
    names: list[str] = []
    for item in artifacts or ():
        if isinstance(item, str) and item.strip():
            names.append(item.strip())
        elif isinstance(item, dict):
            name = item.get("filename") or item.get("name") or item.get("rel_path") or ""
            if isinstance(name, str) and name.strip():
                names.append(name.strip())
    return names


def classify_review_tier(
    user_request: str,
    candidate_answer: str,
    *,
    artifacts: Sequence[dict[str, Any] | str] = (),
    executed_cells: int = 0,
    has_citations: bool = False,
    force_tier: str | None = None,
) -> ReviewTierDecision:
    """Classify a turn into T0 (L0-only) through T3 (deep scientific/claim audit)."""
    if force_tier is not None:
        normalized = str(force_tier).strip().upper()
        if normalized in _TIER_SCOPES:
            tier: ReviewTier = normalized  # type: ignore[assignment]
            return ReviewTierDecision(
                tier=tier,
                reason="explicit_tier_override",
                should_run_l2=(tier != "T0"),
                check_scope=_TIER_SCOPES[tier],
            )
        raise ValueError(f"unsupported review tier: {force_tier!r}")

    req = str(user_request or "").strip()
    ans = str(candidate_answer or "").strip()
    names = _artifact_names(artifacts)
    deliverables = [
        name for name in names if Path(name).suffix.lower() in _DELIVERABLE_EXTENSIONS
    ]
    combined = f"{req}\n{ans}"
    explicit_audit_or_manuscript = bool(_MANUSCRIPT_OR_AUDIT_RE.search(req))
    cited_or_quantitative = bool(has_citations or _NUMERIC_OR_CITATION_RE.search(combined))

    if (
        len(deliverables) >= 2
        or (deliverables and explicit_audit_or_manuscript)
        or (
            explicit_audit_or_manuscript
            and (executed_cells >= 2 or cited_or_quantitative or len(ans) >= 800)
        )
        or (executed_cells >= 3 and cited_or_quantitative)
    ):
        return ReviewTierDecision(
            tier="T3",
            reason="high_stakes_deliverable_or_scientific_audit",
            should_run_l2=True,
            check_scope=_TIER_SCOPES["T3"],
        )

    if deliverables or names or executed_cells >= 1:
        return ReviewTierDecision(
            tier="T2",
            reason="deliverable_artifact_or_code_execution",
            should_run_l2=True,
            check_scope=_TIER_SCOPES["T2"],
        )

    if (
        _TRIVIAL_REQUEST_RE.match(req)
        and len(ans) < 160
        and not cited_or_quantitative
        and not explicit_audit_or_manuscript
    ):
        return ReviewTierDecision(
            tier="T0",
            reason="trivial_greeting_or_ack",
            should_run_l2=False,
            check_scope=_TIER_SCOPES["T0"],
        )

    if (
        len(req) < 80
        and len(ans) < 140
        and not cited_or_quantitative
        and not explicit_audit_or_manuscript
        and "```" not in ans
    ):
        return ReviewTierDecision(
            tier="T0",
            reason="short_lookup_without_artifacts_or_claims",
            should_run_l2=False,
            check_scope=_TIER_SCOPES["T0"],
        )

    return ReviewTierDecision(
        tier="T1",
        reason="substantive_prose_or_quantitative_response",
        should_run_l2=True,
        check_scope=_TIER_SCOPES["T1"],
    )
