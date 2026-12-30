"""Strict convergence guard for bounded multi-round review-repair loops.

The loop may run up to ``max_rounds`` repair rounds (default 5), but ONLY when
every repair round demonstrably resolves prior actionable findings without
regression, oscillation, divergence, or empty no-op churn. If a round fails to
make genuine progress, the tracker halts immediately rather than spinning.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

MAX_CONVERGING_REPAIR_ROUNDS = 5
_WS_RE = re.compile(r"\s+")


def _norm(value: Any) -> str:
    return _WS_RE.sub(" ", str(value or "").strip().lower())


def canonical_finding_fingerprint(finding: Mapping[str, Any]) -> str:
    """Stable identity for one review finding across repair rounds."""
    category = _norm(finding.get("category") or "issue")
    claim_ref = _norm(finding.get("claim_ref"))
    if not claim_ref:
        claim_ref = _norm(finding.get("title") or finding.get("evidence") or "")[:96]
    return hashlib.sha256(f"{category}|{claim_ref}".encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ConvergenceDecision:
    """Decision returned after auditing round ``round_index``."""

    should_continue: bool
    stop_reason: str
    resolved_count: int = 0
    remaining_count: int = 0
    detail_zh: str = ""
    detail_en: str = ""


@dataclass
class ConvergenceTracker:
    """Enforce monotonic, bounded convergence across review-repair rounds."""

    max_rounds: int = MAX_CONVERGING_REPAIR_ROUNDS
    max_lateral_rounds: int = 2
    prev_fps: frozenset[str] | None = None
    ever_resolved_fps: set[str] = field(default_factory=set)
    seen_states: set[frozenset[str]] = field(default_factory=set)
    lateral_streak: int = 0
    prev_answer_sha256: str | None = None
    prev_artifact_sig: tuple[tuple[str, str], ...] | None = None
    prev_activity_cursor: tuple[int, int] | None = None
    total_resolved: int = 0

    def __post_init__(self) -> None:
        self.max_rounds = max(0, min(MAX_CONVERGING_REPAIR_ROUNDS, int(self.max_rounds)))
        self.max_lateral_rounds = max(1, int(self.max_lateral_rounds))

    def evaluate(
        self,
        *,
        round_index: int,
        verdict: str,
        actionable: Sequence[Mapping[str, Any]],
        needs_user_input: Sequence[Mapping[str, Any]] = (),
        answer_sha256: str = "",
        artifact_signature: tuple[tuple[str, str], ...] = (),
        activity_cursor: tuple[int, int] = (0, 0),
        l0_passed: bool = True,
    ) -> ConvergenceDecision:
        """Decide whether another tool-enabled repair round is justified."""
        if not actionable:
            if verdict == "unavailable" and l0_passed:
                return ConvergenceDecision(
                    should_continue=False,
                    stop_reason="reviewer_unavailable",
                    remaining_count=0,
                    detail_zh="独立审阅模型本次不可用，保留当前结果。",
                    detail_en="Reviewer model unavailable; keeping current result.",
                )
            if needs_user_input:
                return ConvergenceDecision(
                    should_continue=False,
                    stop_reason="needs_user_input",
                    remaining_count=0,
                    detail_zh="剩余待确认项需要你补充信息，已停止自动修订（未代填）。",
                    detail_en="Remaining items require user input; stopped without fabricating.",
                )
            if verdict != "pass":
                return ConvergenceDecision(
                    should_continue=False,
                    stop_reason="review_failed",
                    remaining_count=0,
                    detail_zh="独立审阅未通过，已停止自动修订。",
                    detail_en="Independent review did not pass; stopping with issues.",
                )
            return ConvergenceDecision(
                should_continue=False,
                stop_reason="verified",
                remaining_count=0,
                detail_zh="审阅通过。",
                detail_en="Verified.",
            )

        curr_fps = frozenset(canonical_finding_fingerprint(item) for item in actionable)
        remaining = len(curr_fps)

        if round_index <= 0 or self.prev_fps is None:
            self.prev_fps = curr_fps
            self.seen_states.add(curr_fps)
            self.prev_answer_sha256 = answer_sha256
            self.prev_artifact_sig = artifact_signature
            self.prev_activity_cursor = activity_cursor
            if self.max_rounds <= 0:
                return ConvergenceDecision(
                    should_continue=False,
                    stop_reason="max_repair_rounds_reached",
                    remaining_count=remaining,
                    detail_zh="当前配置为仅报告问题（0 轮自动修订）。",
                    detail_en="Configured for report-only (0 auto-repair rounds).",
                )
            return ConvergenceDecision(
                should_continue=True,
                stop_reason="continue",
                resolved_count=0,
                remaining_count=remaining,
                detail_zh=f"发现 {remaining} 项可自动修正问题，进入第 1/{self.max_rounds} 轮修正。",
                detail_en=f"Found {remaining} actionable issue(s); starting repair round 1/{self.max_rounds}.",
            )

        # Round >= 1: require genuine material work AND strict convergence.
        same_answer = bool(answer_sha256) and answer_sha256 == self.prev_answer_sha256
        same_artifacts = artifact_signature == self.prev_artifact_sig
        same_activity = activity_cursor == self.prev_activity_cursor
        if same_answer and same_artifacts and same_activity:
            return ConvergenceDecision(
                should_continue=False,
                stop_reason="no_material_change",
                resolved_count=0,
                remaining_count=remaining,
                detail_zh="本轮未产生有效修订或新核查动作，停止继续空转。",
                detail_en="No material answer, artifact, or tool progress in this round; stopping.",
            )

        resolved = self.prev_fps - curr_fps
        if not resolved:
            return ConvergenceDecision(
                should_continue=False,
                stop_reason="no_convergence",
                resolved_count=0,
                remaining_count=remaining,
                detail_zh="上一轮指出的问题均未解决，未继续收敛，已停止自动修订。",
                detail_en="None of the previous round's actionable findings were resolved; stopping.",
            )

        if (curr_fps & self.ever_resolved_fps) or (curr_fps in self.seen_states):
            return ConvergenceDecision(
                should_continue=False,
                stop_reason="loop_detected",
                resolved_count=len(resolved),
                remaining_count=remaining,
                detail_zh="检测到已修复问题回退或循环震荡，已停止自动修订。",
                detail_en="Detected regression to a previously seen/resolved finding; stopping.",
            )

        if remaining > len(self.prev_fps):
            return ConvergenceDecision(
                should_continue=False,
                stop_reason="diverging_findings",
                resolved_count=len(resolved),
                remaining_count=remaining,
                detail_zh=f"待修问题由 {len(self.prev_fps)} 项增至 {remaining} 项，未收敛，已停止自动修订。",
                detail_en=f"Actionable findings grew from {len(self.prev_fps)} to {remaining}; stopping.",
            )

        if remaining == len(self.prev_fps):
            self.lateral_streak += 1
            if self.lateral_streak >= self.max_lateral_rounds:
                return ConvergenceDecision(
                    should_continue=False,
                    stop_reason="no_convergence",
                    resolved_count=len(resolved),
                    remaining_count=remaining,
                    detail_zh="连续多轮待修问题数量未减少，已停止自动修订。",
                    detail_en="Actionable finding count failed to decrease across consecutive rounds; stopping.",
                )
        else:
            self.lateral_streak = 0

        # Genuine converging progress made in this round: record state.
        self.total_resolved += len(resolved)
        self.ever_resolved_fps |= resolved
        self.seen_states.add(curr_fps)
        self.prev_fps = curr_fps
        self.prev_answer_sha256 = answer_sha256
        self.prev_artifact_sig = artifact_signature
        self.prev_activity_cursor = activity_cursor

        if round_index >= self.max_rounds:
            return ConvergenceDecision(
                should_continue=False,
                stop_reason="max_repair_rounds_reached",
                resolved_count=len(resolved),
                remaining_count=remaining,
                detail_zh=f"已完成 {self.max_rounds} 轮有效修正，但仍有 {remaining} 项待处理问题。",
                detail_en=f"Reached the {self.max_rounds}-round repair cap with {remaining} issue(s) remaining.",
            )

        next_round = round_index + 1
        return ConvergenceDecision(
            should_continue=True,
            stop_reason="continue",
            resolved_count=len(resolved),
            remaining_count=remaining,
            detail_zh=(
                f"本轮已修正 {len(resolved)} 项，剩余 {remaining} 项，"
                f"继续第 {next_round}/{self.max_rounds} 轮修正。"
            ),
            detail_en=(
                f"Resolved {len(resolved)} finding(s); {remaining} remaining. "
                f"Starting repair round {next_round}/{self.max_rounds}."
            ),
        )
