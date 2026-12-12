/**
 * WS `review_status`: the async review lane's live projection.
 *
 * The event belongs to a turn that was ALREADY delivered — the chip updates in
 * place and nothing here may force scroll (`down()` is deliberately absent; a
 * background review must never yank a reader who scrolled up). When the event
 * carries a `v2` revision, the preserved `v1` draft is captured before the
 * answer is replaced, so the collapsible comparison keeps the original bytes.
 */

import {
  candidateMessageNode,
  rememberCandidateIdentity,
  setTurnReviewBadge,
} from "../messages/identity";
import { mountRevisionNotice } from "../messages/revision-notice";
import { eventFrameId, mine } from "../ws/guards";
import type { WsMessage } from "../ws/types";
import { replaceMessageAnswer } from "./candidate";

export { mountRevisionNotice };

type MessageHolder = HTMLElement & {
  _messageText?: string;
  _v1MessageText?: string;
};

function currentAnswerText(target: HTMLElement): string {
  const holder = target as MessageHolder;
  if (typeof holder._messageText === "string" && holder._messageText.trim()) {
    return holder._messageText;
  }
  const md = target.querySelector(":scope > .md");
  return md ? md.textContent || "" : "";
}

export function handleReviewStatusEvent(m: WsMessage): void {
  const fid = eventFrameId(m);
  if (!mine(fid) && !mine(m.root_frame_id)) return;
  const target = candidateMessageNode(m);
  if (!target) return;
  const holder = target as MessageHolder;
  const priorId = target.dataset?.messageId || "";
  rememberCandidateIdentity(target, m);
  setTurnReviewBadge(target, m);
  // The inspector refreshes from the same payload even when this event does
  // not carry a v2 replacement (a plain status/finding update).
  notifyReviewUpdated(m);
  const updated = typeof m.updated_text === "string" ? m.updated_text : "";
  if (m.version !== "v2" || !updated.trim()) return;
  const nextId =
    typeof m.updated_message_id === "string" && m.updated_message_id
      ? m.updated_message_id
      : typeof m.message_id === "string"
        ? m.message_id
        : "";
  const v1Text = holder._v1MessageText ?? currentAnswerText(target);
  const alreadyApplied =
    target.dataset?.reviewVersion === "v2" &&
    (!nextId || target.dataset?.messageId === nextId) &&
    holder._messageText === updated;
  holder._v1MessageText = v1Text;
  if (target.dataset) {
    const v1Id =
      typeof m.v1_message_id === "string" && m.v1_message_id
        ? m.v1_message_id
        : priorId && priorId !== nextId
          ? priorId
          : target.dataset.v1MessageId || "";
    if (v1Id && v1Id !== nextId) {
      target.dataset.v1MessageId = v1Id;
    }
    if (nextId) {
      target.dataset.messageId = nextId;
    }
    target.dataset.reviewVersion = "v2";
  }
  if (!alreadyApplied) {
    replaceMessageAnswer(target, updated);
  }
  mountRevisionNotice(
    target,
    typeof m.revision_round === "number" ? m.revision_round : 0,
    v1Text,
    updated,
  );
}

/**
 * One window-level ping per review event: the right-hand inspector refreshes
 * its record from the same payload the chip was built from, without either
 * lane reaching into the other.
 */
function notifyReviewUpdated(m: WsMessage): void {
  if (typeof window === "undefined" || typeof window.dispatchEvent !== "function") return;
  try {
    window.dispatchEvent(new CustomEvent("osd:review-updated", { detail: m }));
  } catch {
    /* an event bus that is absent in a minimal DOM is not fatal */
  }
}
