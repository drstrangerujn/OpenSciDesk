import { ApiError, v2, type FetchLike } from "../../api/v2Client";
import type { ApprovalRow, Decide, PagedList } from "../../api/v2Types";
import { projects } from "../../stores/session";
import { attentionT } from "./copy";
import { cardsFromItems } from "./parse";
import { readPollFlags, shouldFetchAttention } from "./poll";
import {
  approvalActionError,
  approvalBusyId,
  attentionCards,
  attentionError,
  attentionHasMore,
  attentionLoading,
  attentionNextCursor,
  attentionReq,
  pendingApprovals,
  standingGrants,
} from "./state";
import type { AttentionCardModel, AttentionItem, ProjectLike } from "./types";

export interface AttentionListener {
  onSnapshot: (cards: AttentionCardModel[], hasMore: boolean) => void;
  onError: () => void;
}

let attentionListener: AttentionListener | null = null;
let attentionPollingActive = false;
let attentionHasSnapshot = false;
let attentionInFlight: Promise<void> | null = null;
let attentionInFlightFetch: unknown = null;
let attentionInFlightReq = -1;

export function registerAttentionListener(listener: AttentionListener | null): void {
  attentionListener = listener;
}

export function setAttentionPollingActive(active: boolean): void {
  attentionPollingActive = active;
}

export function isAttentionPollingActive(): boolean {
  return attentionPollingActive;
}

export function hasAttentionSnapshot(): boolean {
  return attentionHasSnapshot;
}

export interface ApprovalsApiOptions {
  signal?: AbortSignal;
  fetchImpl?: FetchLike;
}

export interface ListApprovalsQuery {
  pid?: string;
  sid?: string;
  status?: ApprovalRow["status"];
  active?: boolean;
}

export interface RevokeGrantResult {
  id: string;
  revoked: boolean;
}

export const GRANTABLE_TRIGGERS: ReadonlySet<ApprovalRow["trigger"]> = new Set([
  "network",
  "install",
  "tool",
]);

function encode(value: string): string {
  return encodeURIComponent(value);
}

/** GET /v2/approvals */
export async function listApprovals(
  query: ListApprovalsQuery = {},
  opts: ApprovalsApiOptions = {},
): Promise<PagedList<ApprovalRow>> {
  const params = new URLSearchParams();
  if (query.pid) params.set("pid", query.pid);
  if (query.sid) params.set("sid", query.sid);
  if (query.status) params.set("status", query.status);
  if (query.active) params.set("active", "1");
  const qs = params.toString();
  const path: `/v2/${string}` = qs ? `/v2/approvals?${qs}` : "/v2/approvals";
  const res = await v2<PagedList<ApprovalRow>>(path, opts);
  return res.data;
}

/** POST /v2/approvals/{apid}/decide */
export async function decideApproval(
  apid: string,
  body: Decide,
  opts: ApprovalsApiOptions = {},
): Promise<ApprovalRow> {
  const payload: Decide = {
    decision: body.decision,
    action_sha256: body.action_sha256,
    scope: body.scope ?? "once",
  };
  if (body.answer != null && body.answer !== "") {
    payload.answer = body.answer;
  }
  const res = await v2<ApprovalRow>(`/v2/approvals/${encode(apid)}/decide`, {
    method: "POST",
    body: payload,
    ...opts,
  });
  return res.data;
}

/** DELETE /v2/grants/{gid} */
export async function revokeGrant(
  gid: string,
  opts: ApprovalsApiOptions = {},
): Promise<RevokeGrantResult> {
  const res = await v2<RevokeGrantResult>(`/v2/grants/${encode(gid)}`, {
    method: "DELETE",
    ...opts,
  });
  return res.data;
}

/** Map a pending v2 ApprovalRow into the closed-set AttentionItem card model. */
export function approvalToAttentionItem(row: ApprovalRow): AttentionItem {
  const frameId = row.session_id || row.project_id;
  return {
    id: `approval:${row.id}`,
    source_kind: "approval",
    source_id: row.id,
    state: row.status,
    severity: "high",
    frame_id: frameId,
    project_id: row.project_id,
    title: row.summary || row.rule || row.trigger,
    updated_at: row.decided_at ?? row.created_at ?? 0,
    target: {
      surface: "session",
      dock: "security",
      frame_id: frameId,
    },
    action_hint: "approve",
  };
}

export function applyApprovalsSnapshot(rows: readonly ApprovalRow[]): void {
  const pending = rows.filter((r) => r.status === "pending");
  const grants = rows.filter((r) => r.status === "approved" && r.scope !== "once");
  pendingApprovals.value = pending;
  standingGrants.value = grants;
  const items = pending.map(approvalToAttentionItem);
  attentionCards.value = cardsFromItems(items, {
    projects: projects.value as ProjectLike[],
  });
}

/** Force-refresh pending approvals & standing grants from `GET /v2/approvals`. */
export async function refreshApprovals(
  opts: ApprovalsApiOptions = {},
): Promise<ApprovalRow[]> {
  const mine = attentionReq.value + 1;
  attentionReq.value = mine;
  attentionLoading.value = true;
  try {
    const page = await listApprovals({}, opts);
    if (mine !== attentionReq.value) return pendingApprovals.value;
    applyApprovalsSnapshot(page.items);
    attentionHasMore.value = page.next != null;
    attentionNextCursor.value = page.next != null ? String(page.next) : null;
    attentionError.value = null;
    return page.items;
  } catch (err) {
    if (mine !== attentionReq.value) return [];
    const message = err instanceof Error ? err.message : String(err);
    attentionError.value = message;
    return [];
  } finally {
    if (mine === attentionReq.value) attentionLoading.value = false;
  }
}

export function refreshAttention(): Promise<void> {
  if (!shouldFetchAttention(readPollFlags())) return Promise.resolve();
  const currentFetch = typeof globalThis.fetch === "function" ? globalThis.fetch : null;
  if (
    attentionInFlight !== null &&
    attentionInFlightFetch === currentFetch &&
    attentionInFlightReq === attentionReq.value
  ) {
    return attentionInFlight;
  }
  const mine = attentionReq.value + 1;
  attentionReq.value = mine;
  attentionLoading.value = true;
  const p = (async () => {
    try {
      const page = await listApprovals({ active: true });
      if (mine !== attentionReq.value) return;
      if (!shouldFetchAttention(readPollFlags())) return;
      applyApprovalsSnapshot(page.items);
      const hasMore = page.next != null;
      attentionHasMore.value = hasMore;
      attentionNextCursor.value = hasMore ? String(page.next) : null;
      attentionError.value = null;
      attentionHasSnapshot = true;
      attentionListener?.onSnapshot(attentionCards.value, hasMore);
    } catch (err) {
      if (mine !== attentionReq.value) return;
      const message = err instanceof Error ? err.message : String(err);
      attentionError.value = message;
      attentionListener?.onError();
    } finally {
      if (mine === attentionReq.value) attentionLoading.value = false;
    }
  })().finally(() => {
    if (attentionInFlight === p) {
      attentionInFlight = null;
      attentionInFlightFetch = null;
      attentionInFlightReq = -1;
    }
  });
  attentionInFlight = p;
  attentionInFlightFetch = currentFetch;
  attentionInFlightReq = mine;
  return p;
}

/**
 * Decide a pending approval. On `409 action_changed`, immediately refetches
 * `GET /v2/approvals` so the user sees the updated action and hash.
 */
export async function decideApprovalAction(
  apid: string,
  body: Decide,
  opts: ApprovalsApiOptions = {},
): Promise<ApprovalRow | null> {
  approvalBusyId.value = apid;
  approvalActionError.value = null;
  try {
    const result = await decideApproval(apid, body, opts);
    await refreshApprovals(opts);
    return result;
  } catch (err) {
    if (err instanceof ApiError && err.status === 409 && err.code === "action_changed") {
      approvalActionError.value = attentionT("attention.approval.actionChanged");
      await refreshApprovals(opts);
      return null;
    }
    if (
      err instanceof ApiError &&
      err.status === 409 &&
      err.code === "approval_already_decided"
    ) {
      approvalActionError.value = attentionT("attention.approval.alreadyDecided");
      await refreshApprovals(opts);
      return null;
    }
    const message = err instanceof Error ? err.message : String(err);
    approvalActionError.value = attentionT("attention.approval.failed", message);
    return null;
  } finally {
    if (approvalBusyId.value === apid) {
      approvalBusyId.value = null;
    }
  }
}

/** Revoke a standing session/project grant via `DELETE /v2/grants/{gid}`. */
export async function revokeGrantAction(
  gid: string,
  opts: ApprovalsApiOptions = {},
): Promise<boolean> {
  approvalBusyId.value = gid;
  approvalActionError.value = null;
  try {
    await revokeGrant(gid, opts);
    await refreshApprovals(opts);
    return true;
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    approvalActionError.value = attentionT("attention.approval.failed", message);
    return false;
  } finally {
    if (approvalBusyId.value === gid) {
      approvalBusyId.value = null;
    }
  }
}
