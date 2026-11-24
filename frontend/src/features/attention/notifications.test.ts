// @vitest-environment jsdom
import { describe, expect, it, vi, afterEach } from "vitest";
const requests = vi.hoisted(() => ({ api: vi.fn() }));
vi.mock("../sessions/api", () => ({ api: requests.api }));
import { unreadCards, refreshNotifications, notificationCards, notificationRead, markNotificationRead } from "./notifications";
import type { AttentionCardModel } from "./types";
import { showToast } from "../chrome/toast";

afterEach(() => { document.getElementById("workbench-toast")?.remove(); vi.useRealTimers(); });
describe("notification receipt revisions", () => {
  it("does not mark a later update of the same fact as read", () => {
    const card = { id: "result-job:1", updatedAt: 20 } as AttentionCardModel;
    expect(unreadCards([card], { "result-job:1": 20 })).toEqual([]);
    expect(unreadCards([card], { "result-job:1": 10 })).toEqual([card]);
    expect(unreadCards([card], {})).toEqual([card]);
  });
  it("scopes stored read receipts to the authenticated account and clears inaccessible data", async () => {
    Object.defineProperty(document, "hidden", { configurable: true, value: false });
    const row = { id: "compute:job", source_kind: "compute", source_id: "job", state: "running", severity: "medium", frame_id: "frame", project_id: "project", title: "Synthetic task", updated_at: 1700000000000, target: { surface: "session", dock: "compute", frame_id: "frame" }, action_hint: "inspect" };
    let account = "alice";
    requests.api.mockImplementation(async (path: string) => path === "/auth/me" ? { team_mode: true, user: { id: account } } : { items: [row], has_more: false });
    await refreshNotifications();
    expect(notificationCards.value).toHaveLength(1);
    markNotificationRead(notificationCards.value[0]!);
    expect(notificationRead.value["compute:job"]).toBe(1700000000000);
    account = "bob";
    await refreshNotifications();
    expect(notificationRead.value).toEqual({});
    requests.api.mockRejectedValue(new Error("signed out"));
    await refreshNotifications();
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
