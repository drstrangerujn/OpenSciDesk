// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError as V2ApiError } from "../../api/v2Client";
import { ApiError as SessionsApiError, API, api } from "../sessions/api";
import {
  addLocalAnnotationDraft,
  clearLocalAnnotationDrafts,
  foldAnnotationsIntoMessage,
  listLocalAnnotationDrafts,
  removeLocalAnnotationDraft,
} from "../messages/annotations";
import {
  fetchSessionItems,
  itemsToHistoryMessages,
  itemsToStepRows,
  maxItemSeq,
} from "../messages/fetch";
import {
  deleteProjectFile,
  readProjectFile,
  saveProjectFile,
} from "../sessions/project-files";
import {
  composerThinkingForSend,
  mintTurnIdempotencyKey,
  send,
  setComposerThinking,
  steerTurn,
} from "./send";
import { getOutgoingTurnOptions, resetSessionModelState } from "../customize/models";
import { llmEffort, llmSpeed, llmThinking } from "../osd/DualSlotBar";
import { currentId } from "../../stores/session";
import { _seqSeen } from "../../stores/stream";
import { resetStoreFields } from "../../stores/signal-field";
import { openConversation } from "../messages/open";
import { clearWsPing, connectWS, setWebSocketImpl, type WsSocket } from "../ws/connect";
import {
  interruptSessionKernel,
  restartSessionKernel,
  runSessionCell,
} from "./kernel";
import type { Item } from "../../api/v2Types";

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", ...headers },
  });
}

describe("Lane C2-B v2 adapters", () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    clearLocalAnnotationDrafts();
    setComposerThinking(null);
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    clearLocalAnnotationDrafts();
    setComposerThinking(null);
    vi.restoreAllMocks();
  });

  it("re-exports ApiError directly from api/v2Client and uses /v2 root", () => {
    expect(SessionsApiError).toBe(V2ApiError);
    expect(API).toBe("/v2");
  });

  it("routes /v2/* and /osd/* through v2Client with X-OSD on mutations", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) =>
      jsonResponse({ ok: true }),
    );
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    await api("/v2/projects", { method: "POST", body: JSON.stringify({ name: "P", root_path: "/tmp" }) });
    await api("/osd/local-folders?path=%2Ftmp");

    expect(fetchMock).toHaveBeenCalledTimes(2);
    const [url1, init1] = fetchMock.mock.calls[0]!;
    expect(url1).toBe("/v2/projects");
    expect(new Headers(init1?.headers).get("X-OSD")).toBe("1");
    const [url2] = fetchMock.mock.calls[1]!;
    expect(url2).toBe("/osd/local-folders?path=%2Ftmp");
  });

  it("adapts /v2/sessions/{sid}/items into messages, steps, and max seq", async () => {
    const items: Item[] = [
      {
        id: 1,
        session_id: "s1",
        seq: 2,
        ts: 1_700_000_000_000,
        actor: "user",
        text: "Hello",
        data: { kind: "user_msg", attachments: [] },
      },
      {
        id: 2,
        session_id: "s1",
        seq: 5,
        ts: 1_700_000_001_000,
        actor: "assistant",
        data: { kind: "tool_call", call_id: "c1", name: "run_python", args: { code: "1+1" } },
      },
      {
        id: 3,
        session_id: "s1",
        seq: 6,
        ts: 1_700_000_002_000,
        actor: "assistant",
        text: "2",
        data: { kind: "tool_result", call_id: "c1", status: "ok", preview: "2" },
      },
      {
        id: 4,
        session_id: "s1",
        seq: 9,
        ts: 1_700_000_003_000,
        actor: "assistant",
        text: "Answer is 2.",
        data: { kind: "assistant_msg", bindings: [], partial: false },
      },
    ];
    globalThis.fetch = vi.fn(async (url: string) => {
      expect(url).toBe("/v2/sessions/s1/items?after=0&limit=50");
      return jsonResponse({ items, next: null });
    }) as unknown as typeof fetch;

    const page = await fetchSessionItems("s1", { after: 0, limit: 50 });
    expect(maxItemSeq(page.items)).toBe(9);
    const msgs = itemsToHistoryMessages(page.items);
    expect(msgs.map((m) => [m.role, m.content, m.seq])).toEqual([
      ["user", "Hello", 2],
      ["assistant", "Answer is 2.", 9],
    ]);
    const steps = itemsToStepRows(page.items);
    expect(steps).toHaveLength(1);
    expect(steps[0]).toMatchObject({ step_id: "c1", kind: "code", status: "done", summary: "2" });
  });

  it("keeps annotations purely local and folds them into outgoing text", () => {
    const fetchMock = vi.fn();
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const pin = addLocalAnnotationDraft({ artifact_name: "fig1.png", body: "check p-value" });
    expect(listLocalAnnotationDrafts()).toHaveLength(1);
    const folded = foldAnnotationsIntoMessage("Please revise", listLocalAnnotationDrafts());
    expect(folded).toContain("[Pin #1 · fig1.png] check p-value");
    expect(folded).toContain("Please revise");
    removeLocalAnnotationDraft(pin.id);
    expect(listLocalAnnotationDrafts()).toHaveLength(0);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("reads/saves/deletes project files with strong ETag / If-Match", async () => {
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      const m = (init?.method ?? "GET").toUpperCase();
      if (m === "GET") {
        return new Response("hello", {
          status: 200,
          headers: { "content-type": "text/plain", ETag: '"abc123"' },
        });
      }
      if (m === "PUT") {
        return jsonResponse({ path: "a.txt", size: 6, sha256: "def456" }, 200, { ETag: '"def456"' });
      }
      return jsonResponse({ deleted: true, path: "a.txt" }, 200);
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const read = await readProjectFile("p1", "a.txt");
    expect(read.etag).toBe("abc123");
    const saved = await saveProjectFile("p1", "a.txt", "hello!", read.etag!);
    expect(saved.etag).toBe("def456");
    expect(new Headers(fetchMock.mock.calls[1]![1]?.headers).get("If-Match")).toBe('"abc123"');
    await deleteProjectFile("p1", "a.txt", saved.etag!);
    expect(new Headers(fetchMock.mock.calls[2]![1]?.headers).get("If-Match")).toBe('"def456"');
  });

  it("exposes thinking toggle, idempotency key, steer, run, interrupt, and restart helpers", async () => {
    setComposerThinking(true);
    expect(composerThinkingForSend()).toBe(true);
    const key = mintTurnIdempotencyKey();
    expect(key.length).toBeGreaterThanOrEqual(16);

    const calls: Array<[string, string]> = [];
    globalThis.fetch = vi.fn(async (url: string, init?: RequestInit) => {
      calls.push([String(init?.method ?? "GET"), url]);
      return jsonResponse({ ok: true, steered: true, turn_id: "t1", interrupted: true, restarted: true });
    }) as unknown as typeof fetch;

    await steerTurn("t1", "focus on table 2");
    await runSessionCell("s1", { lang: "python", code: "x = 1", title: "cell" });
    await interruptSessionKernel("s1", "python");
    await restartSessionKernel("s1", "python");

    expect(calls).toEqual([
      ["POST", "/v2/turns/t1/steer"],
      ["POST", "/v2/sessions/s1/runs"],
      ["POST", "/v2/sessions/s1/kernel/interrupt"],
      ["POST", "/v2/sessions/s1/kernel/restart"],
    ]);
  });

  it("flows DualSlotBar/ModelSettings effort, thinking, and speed via getOutgoingTurnOptions() into POST /v2/sessions/{sid}/turns", async () => {
    resetStoreFields();
    resetSessionModelState();
    setComposerThinking(null);
    currentId.value = "sess-opt-1";
    llmEffort.value = "high";
    llmThinking.value = true;
    llmSpeed.value = "fast";

    expect(getOutgoingTurnOptions()).toEqual({
      effort: "high",
      thinking: true,
      speed: "fast",
    });

    const posted: Array<{ url: string; body: Record<string, unknown> }> = [];
    globalThis.fetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.includes("/turns") && init?.method === "POST") {
        posted.push({ url, body: JSON.parse(String(init.body)) as Record<string, unknown> });
        return jsonResponse({ id: "turn-99", session_id: "sess-opt-1", status: "running", client_key: "ck-1" });
      }
      return jsonResponse({ items: [], next: null });
    }) as unknown as typeof fetch;

    await send("Run statistical test");

    expect(posted).toHaveLength(1);
    expect(posted[0]!.url).toBe("/v2/sessions/sess-opt-1/turns");
    expect(posted[0]!.body).toMatchObject({
      text: "Run statistical test",
      effort: "high",
      thinking: true,
      speed: "fast",
    });

    llmEffort.value = null;
    llmThinking.value = null;
    llmSpeed.value = null;
    resetStoreFields();
  });

  it("passes highest seq from GET /v2/sessions/{sid}/items into V2Socket sub(sid, maxSeq) on openConversation", async () => {
    resetStoreFields();
    const sent: unknown[] = [];
    class FakeWs implements WsSocket {
      readyState = 1;
      onopen: ((ev?: unknown) => void) | null = null;
      onclose: ((ev?: unknown) => void) | null = null;
      onmessage: ((ev: { data: unknown }) => void) | null = null;
      onerror: ((ev?: unknown) => void) | null = null;
      constructor(public url: string) {
        queueMicrotask(() => {
          this.onopen?.({});
          this.onmessage?.({
            data: JSON.stringify({ t: "welcome", proto: 2, boot_id: "b-open", hb_ms: 15_000 }),
          });
        });
      }
      send(data: string): void {
        sent.push(JSON.parse(data));
      }
      close(): void {
        this.readyState = 3;
      }
    }
    setWebSocketImpl(FakeWs);
    connectWS({ isSignedOut: async () => false });
    await Promise.resolve();
    await Promise.resolve();

    globalThis.fetch = vi.fn(async (url: string) => {
      if (url.includes("/items")) {
        return jsonResponse({
          items: [
            {
              id: 1,
              session_id: "sid-open-9",
              seq: 4,
              actor: "user",
              turn_id: "t1",
              run_id: null,
              ts: 1700000000,
              data: { kind: "user_msg", attachments: [] },
              text: "hi",
            },
            {
              id: 2,
              session_id: "sid-open-9",
              seq: 11,
              actor: "assistant",
              turn_id: "t1",
              run_id: null,
              ts: 1700000001,
              data: { kind: "assistant_msg", bindings: [], partial: false, fixes_item: null },
              text: "hello",
            },
          ],
          next: null,
        });
      }
      if (url.includes("/turns")) {
        return jsonResponse({ items: [], next: null });
      }
      return jsonResponse({ items: [], next: null });
    }) as unknown as typeof fetch;

    await openConversation("sid-open-9", "proj-1", { parallelDirectory: "external" });

    expect(_seqSeen.value["sid-open-9"]).toBe(11);
    expect(sent).toContainEqual({ t: "sub", session_id: "sid-open-9", after: 11 });

    clearWsPing();
    setWebSocketImpl(undefined);
    resetStoreFields();
  });
});
