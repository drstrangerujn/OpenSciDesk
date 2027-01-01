// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  markNotificationRead,
  notificationCards,
  notificationError,
  notificationRead,
  refreshNotifications,
  unreadCards,
} from "./notifications";
import type { AttentionCardModel } from "./types";
import { showToast } from "../chrome/toast";

afterEach(() => {
  document.getElementById("workbench-toast")?.remove();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("notification receipt revisions (v2 approvals)", () => {
  it("does not mark a later update of the same fact as read", () => {
    const card = { id: "result-job:1", updatedAt: 20 } as AttentionCardModel;
    expect(unreadCards([card], { "result-job:1": 20 })).toEqual([]);
    expect(unreadCards([card], { "result-job:1": 10 })).toEqual([card]);
    expect(unreadCards([card], {})).toEqual([card]);
  });

  it("reads pending approvals from GET /v2/approvals?status=pending and clears on error", async () => {
    Object.defineProperty(document, "hidden", { configurable: true, value: false });
    const fetchMock = vi.fn(async (input: string | URL) => {
      expect(String(input)).toBe("/v2/approvals?status=pending");
      return new Response(
        JSON.stringify({
          items: [
            {
              id: "ap_1",
              project_id: "proj_1",
              session_id: "sess_1",
              turn_id: "turn_1",
              trigger: "network",
              rule: "example.org",
              summary: "Fetch example.org",
              action: { url: "https://example.org" },
              action_sha256: "a".repeat(64),
              status: "pending",
              scope: "once",
              created_at: 1700000000000,
            },
          ],
          next: null,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });
    vi.stubGlobal("fetch", fetchMock);

    await refreshNotifications();
    expect(notificationError.value).toBe(false);
    expect(notificationCards.value).toHaveLength(1);
    expect(notificationCards.value[0]?.id).toBe("approval:ap_1");
    markNotificationRead(notificationCards.value[0]!);
    expect(notificationRead.value["approval:ap_1"]).toBe(1700000000000);

    fetchMock.mockRejectedValueOnce(new Error("offline"));
    await refreshNotifications();
    expect(notificationError.value).toBe(true);
    expect(notificationCards.value).toEqual([]);
  });

  it("renders feedback as text, deduplicates, and supplies an explicit recovery action", () => {
    const recovery = vi.fn();
    showToast("<not html>", true, { label: "查看记录", run: recovery });
    const host = document.getElementById("workbench-toast")!;
    expect(host.getAttribute("role")).toBe("alert");
    expect(host.querySelector("not")).toBeNull();
    expect(host.textContent).toContain("<not html>");
    (host.querySelector("button") as HTMLButtonElement).click();
    expect(recovery).toHaveBeenCalledOnce();
    expect(host.hidden).toBe(true);
  });
});
