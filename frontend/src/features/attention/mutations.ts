/**
 * v2 approval / grant mutation route descriptors.
 */

export type AttentionMutationKind = "approve" | "revoke" | "restore" | "retry";

export type AttentionMutationRoute = {
  kind: AttentionMutationKind;
  method: "POST" | "DELETE";
  path: string;
};

const HINT_KIND: Record<string, AttentionMutationKind> = {
  approve: "approve",
  revoke: "revoke",
  restore: "restore",
  retry: "retry",
};

export function mutationKindForHint(hint: string): AttentionMutationKind | null {
  const base = String(hint || "")
    .split(":")[0]
    ?.trim()
    .toLowerCase();
  if (!base) return null;
  return HINT_KIND[base] ?? null;
}

/**
 * v2 routes:
 * - `approve` -> `POST /v2/approvals/{apid}/decide`
 * - `revoke` -> `DELETE /v2/grants/{gid}`
 */
export function existingMutationRoute(
  kind: AttentionMutationKind,
  frameId: string,
  sourceId?: string,
): AttentionMutationRoute {
  const targetId = encodeURIComponent(sourceId || frameId);
  if (kind === "approve") {
    return { kind, method: "POST", path: `/v2/approvals/${targetId}/decide` };
  }
  if (kind === "revoke") {
    return { kind, method: "DELETE", path: `/v2/grants/${targetId}` };
  }
  const fid = encodeURIComponent(frameId);
  return {
    kind,
    method: "POST",
    path: `/v2/sessions/${fid}`,
  };
}

export function mutationRouteForHint(
  hint: string,
  frameId: string,
  sourceId?: string,
): AttentionMutationRoute | null {
  const kind = mutationKindForHint(hint);
  if (!kind || (!frameId && !sourceId)) return null;
  return existingMutationRoute(kind, frameId, sourceId);
}
