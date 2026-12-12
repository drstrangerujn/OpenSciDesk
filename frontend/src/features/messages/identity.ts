/**
 * Candidate identity stamping used at the message-stream boundary.
 *
 * Port of app.js:5511-5605 (the pieces `feed` / `renderStored` / `text_chunk`
 * call). The rest of the candidate/review gate (markCandidateReady /
 * applyCandidateResolution) is F-11.
 */

import { t } from "../../i18n/runtime";
import { plainCopy } from "../osd/plain-copy";
import { dockOpen, setActiveTab } from "../artifacts/ui";
import { stream as liveStream } from "../../stores/stream";
import { $, el } from "./dom";

export function candidateIdentityText(value: unknown): string {
  return value == null ? "" : String(value).trim().slice(0, 192);
}

export type CandidateIdentity = {
  messageId: string;
  v1MessageId: string;
  updatedMessageId: string;
  turnId: string;
  executionId: string;
};

export function candidateIdentity(value: unknown): CandidateIdentity {
  const raw =
    value && typeof value === "object" ? (value as Record<string, unknown>) : {};
  const review =
    raw.review_status && typeof raw.review_status === "object"
      ? (raw.review_status as Record<string, unknown>)
      : {};
  const meta =
    raw.metadata && typeof raw.metadata === "object"
      ? (raw.metadata as Record<string, unknown>)
      : {};
  return {
    messageId: candidateIdentityText(
      raw.message_id ||
        raw.candidate_message_id ||
        raw.replacement_message_id ||
        review.message_id ||
        meta.message_id,
    ),
    v1MessageId: candidateIdentityText(
      raw.v1_message_id ||
        raw.supersedes_message_id ||
        review.v1_message_id ||
        meta.v1_message_id ||
        meta.supersedes_message_id,
    ),
    updatedMessageId: candidateIdentityText(
      raw.updated_message_id || review.updated_message_id || meta.updated_message_id,
    ),
    turnId: candidateIdentityText(
      raw.turn_id || raw.candidate_turn_id || review.turn_id || meta.turn_id,
    ),
    executionId: candidateIdentityText(
      raw.execution_id || review.execution_id || meta.execution_id,
    ),
  };
}

export function rememberCandidateIdentity(
  node: HTMLElement | null | undefined,
  value: unknown,
): CandidateIdentity {
  const identity = candidateIdentity(value);
  if (!node || !node.dataset) return identity;
  const bind = (key: string, next: string): void => {
    if (next && (!node.dataset[key] || node.dataset[key] === next)) {
      node.dataset[key] = next;
    }
  };
  bind("messageId", identity.messageId);
  bind("v1MessageId", identity.v1MessageId);
  bind("turnId", identity.turnId);
  bind("executionId", identity.executionId);
  return identity;
}

export function candidateNodeMatches(
  node: HTMLElement | null | undefined,
  identity: CandidateIdentity | null | undefined,
): boolean {
  if (!node || !node.dataset || !identity) return false;
  const ids = [identity.messageId, identity.v1MessageId, identity.updatedMessageId].filter(Boolean);
  if (ids.length) {
    return ids.some(
      (id) => node.dataset.messageId === id || node.dataset.v1MessageId === id,
    );
  }
  if (identity.turnId) {
    return (
      node.dataset.turnId === identity.turnId &&
      (!identity.executionId ||
        !node.dataset.executionId ||
        node.dataset.executionId === identity.executionId)
    );
  }
  return !!identity.executionId && node.dataset.executionId === identity.executionId;
}

export function candidateMessageNode(value: unknown): HTMLElement | null {
  const identity = candidateIdentity(value);
  const host = $("#messages");
  const nodes = host
    ? Array.from(host.querySelectorAll(".msg.assistant"))
    : [];
  const lookupIds = [
    identity.messageId,
    identity.v1MessageId,
    identity.updatedMessageId,
  ].filter(Boolean);
  for (const targetId of lookupIds) {
    const hit = nodes.find(
      (node) =>
        node instanceof HTMLElement &&
        node.dataset &&
        (node.dataset.messageId === targetId || node.dataset.v1MessageId === targetId),
    );
    if (hit instanceof HTMLElement) return hit;
  }
  if (lookupIds.length) return null;
  const hit = nodes.find(
    (node) => node instanceof HTMLElement && candidateNodeMatches(node, identity),
  );
  return hit instanceof HTMLElement ? hit : null;
}

export function reviewStatusFrom(value: unknown): string {
  const raw =
    value && typeof value === "object"
      ? (value as { review_status?: unknown }).review_status
      : undefined;
  return candidateIdentityText(
    raw && typeof raw === "object"
      ? (raw as { status?: unknown }).status
      : raw,
  );
}

/**
 * The server's `user_truth` stamps arrive in English regardless of the UI
 * language. They are mapped back to the dictionary here; an unrecognized
 * stamp never reaches a zh reader as raw English — the status badge is the
 * fallback instead.
 */
export function localizeReviewTruth(status: string, userTruth?: unknown): string {
  const truth = candidateIdentityText(userTruth);
  const st = String(status || "");
  if (truth) {
    if (/loop_detected|loop detected/i.test(truth)) return t("review.stop.loopDetected");
    if (/wall_time/i.test(truth)) return t("review.stop.wallTime");
    if (/budget_measurement_unavailable/i.test(truth)) return t("review.stop.budgetUnknown");
    if (/budget_stopped/i.test(truth)) return t("review.stop.budget");
    if (/^verified$/i.test(truth) && /verified|pass/i.test(st)) return t("review.truth.verified");
    const unresolved = /(\d+)\s*unresolved/i.exec(truth);
    if (/completed/i.test(truth) && /unverified/i.test(truth)) {
      return t("review.truth.completedIssues", unresolved ? unresolved[1]! : "0");
    }
    if (/candidate/i.test(truth)) return t("review.truth.candidate");
    if (/manifest/i.test(truth)) return t("review.truth.manifestMismatch");
    if (/same model/i.test(truth)) return t("review.truth.sameModel");
    if (/unavailable/i.test(truth)) return t("review.truth.unavailable");
  }
  return t("review.badge." + st);
}

function hasReviewCoverage(meta: unknown): boolean {
  const m = meta && typeof meta === "object" ? (meta as Record<string, unknown>) : null;
  return !!(m && (m.anchors || m.gate_receipt || m.receipt || m.reviewed_candidate_sha256 || m.audit));
}

export type ReviewChip = { text: string; tone: "verified" | "neutral" | "warning" };

/**
 * The badge text and tone for a review status. `verified` is only ever claimed
 * when the status itself is pass/verified, and a verified record with no
 * coverage evidence (anchors, receipt, checksum) is a historical record, not a
 * live verification.
 */
export function reviewChip(status: string, userTruth?: unknown, meta?: unknown): ReviewChip {
  const st = String(status || "");
  const verified = st === "verified" || st === "pass";
  if (verified && !hasReviewCoverage(meta)) {
    return { text: t("review.chip.historical"), tone: "neutral" };
  }
  return {
    text: localizeReviewTruth(st, userTruth),
    tone: verified ? "verified" : st === "candidate" ? "neutral" : "warning",
  };
}

function asStateObject(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" ? (value as Record<string, unknown>) : {};
}

export type TurnReviewState = {
  status: string;
  user_truth?: unknown;
  meta?: unknown;
  version?: unknown;
  revisionRound?: number;
  /**
   * A live async-review event or a coverage-bearing record. A bare `verified`
   * row without either is a historical record, never a live verification.
   */
  live: boolean;
};

/**
 * One reader for every review-state shape: the WS `review_status` event
 * (state at the top level), and a stored message whose receipt is nested
 * under `review_status` or `metadata.review_status`. REST reload and the
 * live stream both build their chip from here, so a turn cannot show two
 * different projections of the same review.
 */
export function turnReviewStateFrom(value: unknown): TurnReviewState {
  const raw = asStateObject(value);
  const nested = asStateObject(raw.review_status);
  const metaObj = asStateObject(raw.metadata);
  const metaNested = asStateObject(metaObj.review_status);
  // The `review_status` WS event is the only shape whose top-level `status`
  // is the review lifecycle (a frame_update reuses it for the frame state).
  const isReviewEvent = raw.type === "review_status" || typeof raw.review_state === "string";
  const source = isReviewEvent ? raw : nested.status != null ? nested : metaNested.status != null ? metaNested : nested;
  const status = candidateIdentityText(source.status);
  const metaString = !isReviewEvent && typeof metaObj.review_status === "string" && metaObj.review_status
    ? metaObj.review_status
    : "";
  const legacyString = !isReviewEvent
    && typeof raw.review_status === "string"
    && raw.review_status
    && source === nested
    ? raw.review_status
    : "";
  const resolvedMeta = isReviewEvent ? raw : source.status != null ? source : metaObj;
  return {
    status: status || metaString || legacyString,
    user_truth: source.user_truth ?? metaObj.user_truth ?? raw.user_truth,
    meta: resolvedMeta,
    version: source.version ?? metaObj.review_version ?? metaObj.version,
    revisionRound:
      typeof source.revision_round === "number"
        ? source.revision_round
        : typeof metaObj.revision_round === "number"
          ? metaObj.revision_round
          : undefined,
    live: isReviewEvent || hasReviewCoverage(resolvedMeta),
  };
}

/**
 * The unified turn review chip — the ONE mapping for both the live WS
 * `review_status` lane and the REST reload of `message.metadata`. Async
 * lifecycle states that never reached L2 (`l0_only` / `skipped` /
 * `cancelled_superseded`) can never read as Verified.
 */
export function turnReviewChip(state: unknown): ReviewChip {
  const s = turnReviewStateFrom(state);
  const st = s.status;
  if (st === "pending" || st === "reviewing") {
    return { text: t("review.turn.reviewing"), tone: "neutral" };
  }
  if (st === "revising") {
    return { text: t("review.turn.revising"), tone: "warning" };
  }
  if (st === "completed_with_issues") {
    return { text: t("review.turn.issues"), tone: "warning" };
  }
  if (st === "l0_only" || st === "skipped" || st === "cancelled_superseded") {
    return { text: t("review.turn.unchecked"), tone: "neutral" };
  }
  if (st === "verified") {
    if (!s.live && !hasReviewCoverage(s.meta)) {
      return { text: t("review.chip.historical"), tone: "neutral" };
    }
    return { text: t("review.turn.verified"), tone: "verified" };
  }
  // Legacy gate statuses (candidate, pass, review_unavailable, …) keep the
  // original mapping and its user_truth localization.
  return reviewChip(st, s.user_truth, s.meta);
}

function paintReviewBadge(
  node: HTMLElement,
  chip: ReviewChip,
  statusClass: string,
  meta?: unknown,
): void {
  let badge = node.querySelector(":scope > .review-badge") as HTMLElement | null;
  if (!badge) {
    badge = document.createElement("button") as HTMLElement;
    (badge as HTMLButtonElement).type = "button";
    badge.className = "review-badge";
    const actions = node.querySelector(":scope > .msg-actions");
    if (actions) node.insertBefore(badge, actions);
    else node.appendChild(badge);
  }
  badge.className =
    "review-badge review-badge-" + String(statusClass).replace(/[^a-z_]/g, "");
  badge.textContent = chip.text;
  if (badge.dataset) badge.dataset.reviewTone = chip.tone;
  // The chip is the entry point to the full review record, not a dead label.
  badge.onclick = openReviewInspector;
  const title = reviewBadgeTitle(statusClass, meta);
  if (title) badge.title = title;
}

/**
 * Clicking the review chip opens the right-hand Review inspector. Guarded so
 * a badge painted into a bare or test DOM never throws: the chip still shows
 * the verdict even when the dock is unreachable.
 */
function openReviewInspector(): void {
  try {
    if (typeof document === "undefined" || typeof document.getElementById !== "function") return;
    dockOpen();
    setActiveTab("osd-review");
  } catch {
    /* informational chip only */
  }
}

/**
 * A descriptive hover title for settled verdicts: what the review actually
 * covered (audited deliverables), or why a revision happened.
 */
function reviewBadgeTitle(status: string, meta?: unknown): string {
  const st = String(status || "");
  if (st !== "verified" && st !== "pass" && st !== "completed_with_issues") return "";
  const m = asStateObject(meta);
  const artifacts = Array.isArray(m.reviewed_artifacts)
    ? m.reviewed_artifacts.map((item) => candidateIdentityText(item)).filter(Boolean)
    : [];
  if (artifacts.length) return plainCopy("osd.review.badgeTitle", artifacts.join(" · "));
  return candidateIdentityText(m.revision_notice);
}

/** One review finding as the inline list renders it. */
type InlineFinding = {
  severity?: unknown;
  category?: unknown;
  title?: unknown;
  message?: unknown;
  evidence?: unknown;
  claim_quote?: unknown;
  claim_ref?: unknown;
  suggested_fix?: unknown;
  anchor?: unknown;
  anchors?: unknown;
};

function inlineFindingList(value: unknown): InlineFinding[] {
  const raw = Array.isArray(value) ? value : [];
  const out: InlineFinding[] = [];
  const seen = new Set<string>();
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const f = item as InlineFinding;
    const anchor = f.anchor ?? (Array.isArray(f.anchors) ? f.anchors[0] : undefined);
    const key = [
      candidateIdentityText(f.severity),
      candidateIdentityText(f.category),
      candidateIdentityText(f.title),
      candidateIdentityText(f.evidence ?? f.message),
      candidateIdentityText(f.claim_quote ?? f.claim_ref),
      candidateIdentityText((anchor as { target?: unknown; index?: unknown } | undefined)?.target),
      String((anchor as { index?: unknown } | undefined)?.index ?? ""),
    ].join("|");
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(f);
  }
  return out;
}

/** "report.md · line 12" — where in the deliverable a finding applies. */
function findingLocatorText(raw: unknown): string {
  const a = raw && typeof raw === "object" ? (raw as Record<string, unknown>) : null;
  if (!a) return "";
  const idx = a.index != null ? String(a.index) : "";
  const target = candidateIdentityText(a.target);
  const at = target ? target + " · " : "";
  if (a.kind === "pdf_page" && idx) return at + t("review.loc.page", idx);
  if (a.kind === "markdown_line" && idx) return at + t("review.loc.line", idx);
  if (a.kind === "docx_paragraph" && idx) return at + t("review.loc.paragraph", idx);
  if (a.kind === "csv_cell") return at + t("review.loc.cell", String(a.row ?? ""), String(a.column ?? ""));
  return target;
}

/**
 * The compact, always-open issue list under the chip. Painted only when the
 * state carries real findings, so a plain verdict keeps the exact badge DOM.
 */
function paintReviewFindings(node: HTMLElement, meta: Record<string, unknown>): void {
  const previous = node.querySelector(":scope > .review-findings-inline");
  if (previous) previous.remove();
  const list = inlineFindingList(
    meta.findings ?? meta.review_findings,
  );
  if (!list.length) return;
  const details = document.createElement("details") as HTMLElement & { open: boolean };
  details.className = "review-findings-inline";
  details.open = true;
  const summary = el("summary", null, plainCopy("osd.review.inlineFindings", list.length));
  details.appendChild(summary);
  const ul = el("ul", "review-findings-list");
  for (const f of list) {
    const li = el("li", "review-finding-row");
    const raw = candidateIdentityText(f.severity) || "medium";
    const key = `osd.severity.${raw}`;
    const localized = plainCopy(key);
    const severity = localized === key ? raw : localized;
    if (li.dataset) li.dataset.severity = raw;
    const head = el("div", "review-finding-head");
    head.appendChild(el("span", "review-finding-severity", severity));
    const label = candidateIdentityText(f.title) || candidateIdentityText(f.category);
    if (label) head.appendChild(el("strong", null, label));
    const locator = findingLocatorText(f.anchor ?? (Array.isArray(f.anchors) ? f.anchors[0] : undefined));
    if (locator) head.appendChild(el("span", "review-finding-loc", locator));
    li.appendChild(head);
    const evidence = candidateIdentityText(f.evidence) || candidateIdentityText(f.message)
      || candidateIdentityText(f.claim_quote) || candidateIdentityText(f.claim_ref);
    if (evidence) li.appendChild(el("p", "review-finding-evidence", evidence));
    const fix = candidateIdentityText(f.suggested_fix);
    if (fix) li.appendChild(el("p", "review-finding-fix", t("review.suggestedFix") + "：" + fix));
    ul.appendChild(li);
  }
  details.appendChild(ul);
  const badge = node.querySelector(":scope > .review-badge");
  if (badge) node.insertBefore(details, badge.nextSibling);
  else node.appendChild(details);
}

export function setMessageReviewBadge(
  node: HTMLElement | null | undefined,
  status: string,
  userTruth?: unknown,
  meta?: unknown,
): boolean {
  if (!node || !status) return false;
  paintReviewBadge(node, reviewChip(status, userTruth, meta), status, meta);
  if (node.dataset) node.dataset.reviewStatus = status;
  return true;
}

/**
 * Paint the unified turn chip (see `turnReviewChip`) onto a message row, and
 * keep `data-review-status` in step with the state the chip was built from.
 */
export function setTurnReviewBadge(
  node: HTMLElement | null | undefined,
  state: unknown,
): boolean {
  if (!node) return false;
  const s = turnReviewStateFrom(state);
  if (!s.status) return false;
  paintReviewBadge(node, turnReviewChip(state), s.status, s.meta);
  paintReviewFindings(node, asStateObject(s.meta));
  if (node.dataset) {
    node.dataset.reviewStatus = s.status;
    if (s.version === "v2") node.dataset.reviewVersion = "v2";
  }
  return true;
}

export function setLiveReviewBadge(status: string, userTruth?: unknown): boolean {
  const st = liveStream.value as { wrap?: HTMLElement } | null;
  return !!(st && st.wrap && setMessageReviewBadge(st.wrap, status, userTruth));
}

function discardDuplicateLiveCandidate(
  stored: HTMLElement,
  value: unknown,
): void {
  const live = liveStream.value as { wrap?: HTMLElement } | null;
  const wrap = live && live.wrap;
  if (!stored || !wrap || wrap === stored) return;
  const identity = candidateIdentity(value);
  rememberCandidateIdentity(wrap, {
    turn_id: identity.turnId,
    execution_id: identity.executionId,
  });
  if (!candidateNodeMatches(wrap, { ...identity, messageId: "" })) return;
  wrap.remove();
  liveStream.value = null;
}

/**
 * app.js:5598. A persist-first gated turn already rendered the candidate
 * from REST; replaying the same provisional bytes would duplicate it.
 */
export function storedCandidateOwnsChunk(value: unknown): boolean {
  const raw =
    value && typeof value === "object" ? (value as Record<string, unknown>) : null;
  if (
    !raw ||
    (raw.block_type || "text") !== "text" ||
    !(raw.provisional || reviewStatusFrom(raw) === "candidate")
  ) {
    return false;
  }
  const target = candidateMessageNode(raw);
  const live = liveStream.value as { wrap?: HTMLElement } | null;
  if (
    !target ||
    (live && target === live.wrap) ||
    !target.dataset ||
    !target.dataset.messageId
  ) {
    return false;
  }
  discardDuplicateLiveCandidate(target, raw);
  if (!target.dataset.reviewStatus || target.dataset.reviewStatus === "candidate") {
    setMessageReviewBadge(target, "candidate", raw.user_truth);
  }
  return true;
}
