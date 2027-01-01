import type { FindingRow, ReviewPayload } from "../../api/v2Types";
import { reviewT } from "./copy";

export type ReviewBadge = ReviewPayload["badge"];

export interface ReviewBadgeMeta {
  badge: ReviewBadge;
  label: string;
  tone: "ok" | "warn" | "neutral";
  className: string;
}

export const MAX_REVIEW_FIX_ATTEMPTS = 2;

export function getBadgeMeta(badge: ReviewBadge): ReviewBadgeMeta {
  switch (badge) {
    case "checks_passed":
      return {
        badge,
        label: reviewT("review.badge.checks_passed"),
        tone: "ok",
        className: "rv-badge rv-badge-checks_passed",
      };
    case "needs_attention":
      return {
        badge,
        label: reviewT("review.badge.needs_attention"),
        tone: "warn",
        className: "rv-badge rv-badge-needs_attention",
      };
    case "not_checked":
      return {
        badge,
        label: reviewT("review.badge.not_checked"),
        tone: "neutral",
        className: "rv-badge rv-badge-not_checked",
      };
  }
}

export function formatReviewBadgeLabel(badge: ReviewBadge): string {
  return getBadgeMeta(badge).label;
}

export function countOpenFindings(
  findings: readonly FindingRow[],
): { total: number; blocker: number; major: number; advisory: number } {
  let blocker = 0;
  let major = 0;
  let advisory = 0;
  for (const f of findings) {
    if (f.status !== "open") continue;
    if (f.severity === "blocker") blocker += 1;
    else if (f.severity === "major_methodological") major += 1;
    else advisory += 1;
  }
  return { total: blocker + major + advisory, blocker, major, advisory };
}

export function canAutoFixReview(review: ReviewPayload): boolean {
  if (review.attempt >= MAX_REVIEW_FIX_ATTEMPTS) return false;
  return review.findings.some(
    (f) =>
      f.status === "open" &&
      (f.severity === "blocker" || f.severity === "major_methodological"),
  );
}
