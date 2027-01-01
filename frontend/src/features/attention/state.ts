import { signal } from "@preact/signals";
import type { ApprovalRow } from "../../api/v2Types";
import type { AttentionCardModel } from "./types";

/** Lane-local M-02 / v2 approvals signals. Not promoted into `stores/`. */
export const attentionCards = signal<AttentionCardModel[]>([]);
export const pendingApprovals = signal<ApprovalRow[]>([]);
export const standingGrants = signal<ApprovalRow[]>([]);
export const attentionLoading = signal(false);
export const attentionError = signal<string | null>(null);
export const approvalActionError = signal<string | null>(null);
export const approvalBusyId = signal<string | null>(null);
export const attentionReq = signal(0);
export const attentionHasMore = signal(false);
export const attentionNextCursor = signal<string | null>(null);

export function resetAttentionState(): void {
  attentionCards.value = [];
  pendingApprovals.value = [];
  standingGrants.value = [];
  attentionLoading.value = false;
  attentionError.value = null;
  approvalActionError.value = null;
  approvalBusyId.value = null;
  attentionHasMore.value = false;
  attentionNextCursor.value = null;
  attentionReq.value = (attentionReq.value || 0) + 1;
}
