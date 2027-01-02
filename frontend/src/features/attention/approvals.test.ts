import { afterEach, describe, expect, it, vi } from "vitest";
import type { ApprovalRow } from "../../api/v2Types";
import {
  applyApprovalsSnapshot,
  decideApproval,
  decideApprovalAction,
  listApprovals,
  revokeGrant,
  revokeGrantAction,
} from "./api";
import {
  approvalActionError,
  attentionCards,
  pendingApprovals,
  resetAttentionState,
  standingGrants,
} from "./state";

function makeApproval(overrides: Partial<ApprovalRow> = {}): ApprovalRow {
  return {
    id: "ap_1",
    project_id: "proj_1",
    session_id: "sess_1",
    turn_id: "turn_1",
    trigger: "network",
    rule: "api.example.org",
    summary: "Allow outbound request",
    action: { url: "https://api.example.org/data" },
    action_sha256: "1".repeat(64),
    status: "pending",
    scope: "once",
    created_at: 1700000000000,
    ...overrides,
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("v2 approvals & standing grants API", () => {
  afterEach(() => {
    resetAttentionState();
    vi.unstubAllGlobals();
  });

  it("lists approvals, decides with action_sha256 + scope + answer, and revokes grants", async () => {
    const calls: Array<{ url: string; method: string; body: unknown; csrf: string | null }> = [];
    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      calls.push({
        url: input,
        method: init?.method ?? "GET",
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
        csrf: headers.get("X-OSD"),
      });
      if (init?.method === "DELETE") return jsonResponse({ id: "g_1", revoked: true });
      if (init?.method === "POST") return jsonResponse(makeApproval({ status: "approved", scope: "session" }));
      return jsonResponse({ items: [makeApproval()], next: null });
    });

    await listApprovals({ pid: "proj_1", status: "pending" }, { fetchImpl: fetchMock });
    await decideApproval(
      "ap_1",
      {
        decision: "approved",
        action_sha256: "1".repeat(64),
        scope: "session",
        answer: "Proceed with GET only",
      },
      { fetchImpl: fetchMock },
    );
    await revokeGrant("g_1", { fetchImpl: fetchMock });

    expect(calls.map((c) => [c.method, c.url, c.csrf])).toEqual([
      ["GET", "/v2/approvals?pid=proj_1&status=pending", null],
      ["POST", "/v2/approvals/ap_1/decide", "1"],
      ["DELETE", "/v2/grants/g_1", "1"],
    ]);
    expect(calls[1]?.body).toEqual({
      decision: "approved",
      action_sha256: "1".repeat(64),
      scope: "session",
      answer: "Proceed with GET only",
    });
  });

  it("refetches GET /v2/approvals on 409 action_changed", async () => {
    const updatedSha = "2".repeat(64);
    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        return jsonResponse(
          { error: { code: "action_changed", message: "Hash mismatch" } },
          409,
        );
      }
      expect(input).toBe("/v2/approvals");
      return jsonResponse({
        items: [makeApproval({ action_sha256: updatedSha })],
        next: null,
      });
    });

    const out = await decideApprovalAction(
      "ap_1",
      { decision: "approved", action_sha256: "1".repeat(64), scope: "once" },
      { fetchImpl: fetchMock },
    );
    expect(out).toBeNull();
    expect(approvalActionError.value).toBeTruthy();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(pendingApprovals.value[0]?.action_sha256).toBe(updatedSha);
  });

  it("separates pending approvals and standing grants and revokes grants via DELETE /v2/grants/{gid}", async () => {
    applyApprovalsSnapshot([
      makeApproval({ id: "ap_pending", status: "pending" }),
      makeApproval({ id: "g_session", status: "approved", scope: "session" }),
      makeApproval({ id: "g_project", status: "approved", scope: "project" }),
      makeApproval({ id: "ap_once", status: "approved", scope: "once" }),
    ]);
    expect(pendingApprovals.value.map((a) => a.id)).toEqual(["ap_pending"]);
    expect(attentionCards.value).toHaveLength(1);
    expect(standingGrants.value.map((a) => a.id)).toEqual(["g_session", "g_project"]);

    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      if (init?.method === "DELETE") {
        expect(input).toBe("/v2/grants/g_session");
        return jsonResponse({ id: "g_session", revoked: true });
      }
      return jsonResponse({
        items: [makeApproval({ id: "g_project", status: "approved", scope: "project" })],
        next: null,
      });
    });

    const ok = await revokeGrantAction("g_session", { fetchImpl: fetchMock });
    expect(ok).toBe(true);
    expect(standingGrants.value.map((a) => a.id)).toEqual(["g_project"]);
  });

  it("encodes active=1 on listApprovals when requested", async () => {
    const fetchMock = vi.fn(async (input: string) => {
      expect(input).toBe("/v2/approvals?active=1");
      return jsonResponse({ items: [], next: null });
    });
    await listApprovals({ active: true }, { fetchImpl: fetchMock });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
