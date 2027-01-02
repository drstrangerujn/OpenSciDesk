import { afterEach, describe, expect, it, vi } from "vitest";
import {
  fetchRecentMessagesAndSteps,
  olderMessagesFromItems,
  stepsWindowFromItems,
} from "./fetch";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("single-walk session items fetch", () => {
  it("fetches /v2/sessions/{sid}/items only once for messages + steps", async () => {
    const items = [
      {
        id: 1,
        session_id: "s1",
        seq: 1,
        ts: 1000,
        actor: "user",
        kind: "user_msg",
        text: "Hello",
        data: { kind: "user_msg" },
      },
      {
        id: 2,
        session_id: "s1",
        seq: 2,
        ts: 2000,
        actor: "assistant",
        kind: "tool_call",
        text: "run",
        data: { kind: "tool_call", call_id: "c1", tool: "python", args: {} },
      },
      {
        id: 3,
        session_id: "s1",
        seq: 3,
        ts: 3000,
        actor: "assistant",
        kind: "assistant_msg",
        text: "Done",
        data: { kind: "assistant_msg" },
      },
    ];
    const fetchSpy = vi.fn(async (input: RequestInfo | URL) => {
      expect(String(input)).toContain("/v2/sessions/s1/items");
      return new Response(JSON.stringify({ items, next: null }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });
    vi.stubGlobal("fetch", fetchSpy);

    const [msgSettled, stepSettled] = await fetchRecentMessagesAndSteps("s1", 30, 120);
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(msgSettled.status).toBe("fulfilled");
    expect(stepSettled.status).toBe("fulfilled");
    if (msgSettled.status === "fulfilled") {
      expect(msgSettled.value.messages.map((m) => m.seq)).toEqual([1, 3]);
    }
    if (stepSettled.status === "fulfilled") {
      expect(stepSettled.value.length).toBeGreaterThanOrEqual(1);
    }

    const older = olderMessagesFromItems(items as never, 3, 10);
    expect(older.messages.map((m) => m.seq)).toEqual([1]);
    const stepsWin = stepsWindowFromItems(items as never, { sinceTs: 1500, beforeTs: 2500, limit: 10 });
    expect(stepsWin.length).toBeGreaterThanOrEqual(1);
  });
});
