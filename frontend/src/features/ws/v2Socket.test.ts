import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  Item,
  ItemPayload,
  LiveBuf,
  ServerFrame,
  State as WsState,
} from "../../api/v2Types";
import { onEvent, registerWsHandler, resetWsHandlers } from "./registry";
import type { WsMessage } from "./types";
import {
  createV2Bridge,
  mapV2ItemToEvents,
  mapV2LiveToEvents,
  mapV2StateToEvents,
} from "./v2Bridge";
import {
  V2Socket,
  V2_WS_CLOSE_BAD_FRAME,
  V2_WS_CLOSE_FORBIDDEN_ORIGIN,
  V2_WS_CLOSE_UNAUTHORIZED,
  applyLive,
  defaultV2WsUrl,
  type V2LiveUpdate,
  type V2WsCloseEvent,
  type V2WsLike,
} from "./v2Socket";

class FakeV2Ws implements V2WsLike {
  readonly url: string;
  readyState = 0;
  readonly sent: unknown[] = [];
  closeCalls: Array<{ code?: number; reason?: string }> = [];

  onopen: ((ev?: unknown) => void) | null = null;
  onclose: ((ev?: V2WsCloseEvent) => void) | null = null;
  onmessage: ((ev: { data: unknown }) => void) | null = null;
  onerror: ((ev?: unknown) => void) | null = null;

  constructor(url: string) {
    this.url = url;
  }

  send(data: string): void {
    this.sent.push(JSON.parse(data));
  }

  close(code?: number, reason?: string): void {
    this.closeCalls.push({ code, reason });
    this.readyState = 3;
  }

  open(): void {
    this.readyState = 1;
    this.onopen?.({});
  }

  receive(frame: ServerFrame): void {
    this.onmessage?.({ data: JSON.stringify(frame) });
  }

  serverClose(code = 1006, reason = ""): void {
    this.readyState = 3;
    this.onclose?.({ code, reason });
  }
}

function makeItem(
  seq: number,
  data: ItemPayload,
  extra: Partial<Omit<Item, "seq" | "data">> = {},
): Item {
  return {
    id: 100 + seq,
    session_id: "s_1",
    seq,
    ts: 1_700_000_000_000 + seq,
    actor: "assistant",
    turn_id: "t_1",
    data,
    ...extra,
  };
}

/** Deterministic PRNG (Mulberry32) for reproducible stress tests. */
function mulberry32(seed: number): () => number {
  let state = seed >>> 0;
  return () => {
    state = (state + 0x6d2b79f5) >>> 0;
    let t = Math.imul(state ^ (state >>> 15), 1 | state);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

describe("applyLive (UTF-16 code-unit offsets)", () => {
  it("handles ASCII + emoji surrogate pairs (a😀), duplicate drop, overlap slice, and gaps", () => {
    // "a😀" has UTF-16 code-unit length 3 (1 + 2), matching Python ws_pump.u16_len
    let buf: LiveBuf | undefined;
    buf = applyLive(buf, { off: 0, text: "a😀" });
    expect(buf).toEqual({ off: 3, text: "a😀", gap: false });

    // Exact duplicate dropped
    buf = applyLive(buf, { off: 0, text: "a😀" });
    expect(buf).toEqual({ off: 3, text: "a😀", gap: false });

    // Sub-range duplicate dropped
    buf = applyLive(buf, { off: 1, text: "😀" });
    expect(buf).toEqual({ off: 3, text: "a😀", gap: false });

    // Overlap slicing right across the emoji surrogate pair
    buf = applyLive(buf, { off: 1, text: "😀bc" });
    expect(buf).toEqual({ off: 5, text: "a😀bc", gap: false });

    // Overlap starting inside prior ASCII prefix and spanning new emoji
    buf = applyLive(buf, { off: 3, text: "bc🧪" });
    expect(buf).toEqual({ off: 7, text: "a😀bc🧪", gap: false });

    // Gap (missing offsets 7..12) inserts ellipsis marker and flags gap: true
    buf = applyLive(buf, { off: 12, text: "end!" });
    expect(buf).toEqual({ off: 16, text: "a😀bc🧪…end!", gap: true });

    // Subsequent contiguous chunk keeps gap: true
    buf = applyLive(buf, { off: 16, text: "🚀" });
    expect(buf).toEqual({ off: 18, text: "a😀bc🧪…end!🚀", gap: true });
  });

  it("marks gap when the very first frame starts at off > 0", () => {
    const buf = applyLive(undefined, { off: 4, text: "late" });
    expect(buf).toEqual({ off: 8, text: "…late", gap: true });
  });

  it("losslessly reassembles randomized overlapping/duplicate UTF-16 streams (stress test)", () => {
    const rng = mulberry32(20261230);
    // Split into Unicode scalar values so slices never cut mid-surrogate (matching Python str)
    const corpus = Array.from(
      "a😀 Hello 世界 🧪🧬🔬 café naïve p=0.001 αβγ 🚀✨📊 line1\nline2\t🔥💯",
    );
    const fullText = corpus.join("");

    // Precompute UTF-16 code-unit offsets for every code-point boundary
    const cpOffsets: number[] = [0];
    for (const cp of corpus) {
      cpOffsets.push((cpOffsets[cpOffsets.length - 1] ?? 0) + cp.length);
    }
    expect(cpOffsets[cpOffsets.length - 1]).toBe(fullText.length);

    for (let trial = 0; trial < 50; trial += 1) {
      let pos = 0;
      let buf: LiveBuf | undefined;

      while (pos < corpus.length) {
        // Randomly emit a duplicate or overlapping chunk before advancing
        const roll = rng();
        if (pos > 0 && roll < 0.25) {
          // Pure duplicate slice strictly within [0, pos]
          const dupEnd = Math.floor(rng() * (pos + 1));
          const dupStart = Math.floor(rng() * (dupEnd + 1));
          const off = cpOffsets[dupStart]!;
          const text = corpus.slice(dupStart, dupEnd).join("");
          buf = applyLive(buf, { off, text });
          continue;
        }

        const advance = 1 + Math.floor(rng() * 6);
        const nextPos = Math.min(corpus.length, pos + advance);
        const startPos =
          pos > 0 && roll < 0.65
            ? Math.max(0, pos - (1 + Math.floor(rng() * 4)))
            : pos;

        const off = cpOffsets[startPos]!;
        const text = corpus.slice(startPos, nextPos).join("");
        buf = applyLive(buf, { off, text });
        pos = nextPos;
      }

      expect(buf?.text).toBe(fullText);
      expect(buf?.off).toBe(fullText.length);
      expect(buf?.gap).toBe(false);
    }
  });
});

describe("V2Socket", () => {
  let sockets: FakeV2Ws[];

  beforeEach(() => {
    sockets = [];
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  function factory(url: string): V2WsLike {
    const ws = new FakeV2Ws(url);
    sockets.push(ws);
    return ws;
  }

  it("derives ws/wss /v2/ws URL from location", () => {
    expect(defaultV2WsUrl({ protocol: "http:", host: "127.0.0.1:8760" })).toBe(
      "ws://127.0.0.1:8760/v2/ws",
    );
    expect(defaultV2WsUrl({ protocol: "https:", host: "lab.local:9443" })).toBe(
      "wss://lab.local:9443/v2/ws",
    );
  });

  it("sends hello(proto=2) on open, replies pong to ping, and forwards state/caught_up/err", () => {
    const onWelcome = vi.fn();
    const onState = vi.fn();
    const onCaughtUp = vi.fn();
    const onServerError = vi.fn();

    const sock = new V2Socket({
      url: "ws://127.0.0.1:8760/v2/ws",
      wsFactory: factory,
      onWelcome,
      onState,
      onCaughtUp,
      onServerError,
    });
    sock.sub("s_1", 4);
    sock.start();

    expect(sockets).toHaveLength(1);
    const ws = sockets[0]!;
    ws.open();

    expect(ws.sent[0]).toEqual({
      t: "hello",
      proto: 2,
      subs: [{ session_id: "s_1", after: 4 }],
    });

    ws.receive({ t: "welcome", proto: 2, boot_id: "b1", hb_ms: 10_000 });
    expect(onWelcome).toHaveBeenCalledWith({
      t: "welcome",
      proto: 2,
      boot_id: "b1",
      hb_ms: 10_000,
    });
    expect(sock.isConnected()).toBe(true);

    // Sub/unsub after welcome send immediate frames
    sock.sub("s_2", 0);
    expect(ws.sent[1]).toEqual({ t: "sub", session_id: "s_2", after: 0 });
    sock.unsub("s_2");
    expect(ws.sent[2]).toEqual({ t: "unsub", session_id: "s_2" });

    // Ping -> Pong
    ws.receive({ t: "ping", n: 42 });
    expect(ws.sent[3]).toEqual({ t: "pong", n: 42 });

    // State, caught_up, and cursor_ahead err
    const st: WsState = {
      t: "state",
      session_id: "s_1",
      turn: "t_1",
      auto: null,
      kernel: "busy",
      pending: 1,
    };
    ws.receive(st);
    expect(onState).toHaveBeenCalledWith(st);

    ws.receive({ t: "caught_up", session_id: "s_1", seq: 4 });
    expect(onCaughtUp).toHaveBeenCalledWith({
      t: "caught_up",
      session_id: "s_1",
      seq: 4,
    });

    ws.receive({
      t: "err",
      code: "cursor_ahead",
      message: "Cursor 99 is ahead of session last_seq 4.",
      session_id: "s_1",
    });
    expect(onServerError).toHaveBeenCalledWith({
      t: "err",
      code: "cursor_ahead",
      message: "Cursor 99 is ahead of session last_seq 4.",
      session_id: "s_1",
    });

    sock.stop();
  });

  it("clears live buffers and invokes onBootChange when boot_id changes while preserving durable cursors", () => {
    const onBootChange = vi.fn();
    const liveUpdates: V2LiveUpdate[] = [];
    const sock = new V2Socket({
      url: "ws://127.0.0.1:8760/v2/ws",
      wsFactory: factory,
      random: () => 0,
      onBootChange,
      onLive: (u) => liveUpdates.push(u),
      onItem: () => {},
    });
    sock.sub("s_1", 0);
    sock.start();

    const ws1 = sockets[0]!;
    ws1.open();
    ws1.receive({ t: "welcome", proto: 2, boot_id: "boot-A", hb_ms: 15_000 });
    ws1.receive({
      t: "ev",
      session_id: "s_1",
      seq: 1,
      item: makeItem(1, { kind: "user_msg" }, { text: "hi" }),
    });
    ws1.receive({
      t: "live",
      session_id: "s_1",
      stream: "t_1",
      off: 0,
      text: "partial😀",
    });
    expect(sock.getCursor("s_1")).toBe(1);
    expect(sock.getLiveBuffer("s_1", "t_1")).toEqual({
      off: 9,
      text: "partial😀",
      gap: false,
    });

    // Drop and reconnect to a restarted daemon with boot-B
    ws1.serverClose(1006);
    vi.advanceTimersByTime(1000);
    expect(sockets).toHaveLength(2);
    const ws2 = sockets[1]!;
    ws2.open();
    // Durable cursor preserved in hello
    expect(ws2.sent[0]).toEqual({
      t: "hello",
      proto: 2,
      subs: [{ session_id: "s_1", after: 1 }],
    });

    ws2.receive({ t: "welcome", proto: 2, boot_id: "boot-B", hb_ms: 15_000 });
    expect(onBootChange).toHaveBeenCalledWith("boot-B", "boot-A");
    // Ephemeral live buffer cleared, durable cursor kept!
    expect(sock.getLiveBuffer("s_1", "t_1")).toBeUndefined();
    expect(sock.getCursor("s_1")).toBe(1);

    sock.stop();
  });

  it("ignores seq <= cursor and enforces poison-pill single replay then skip", () => {
    const applied: number[] = [];
    const skipped: Array<{ seq: number; error: unknown }> = [];
    let failCount = 0;

    const sock = new V2Socket({
      url: "ws://127.0.0.1:8760/v2/ws",
      wsFactory: factory,
      random: () => 0,
      onItem: (item) => {
        if (item.seq === 2) {
          failCount += 1;
          throw new Error(`poison boom #${failCount}`);
        }
        applied.push(item.seq);
      },
      onItemSkipped: (item, err) => {
        skipped.push({ seq: item.seq, error: err });
      },
    });
    sock.sub("s_1", 0);
    sock.start();

    const ws1 = sockets[0]!;
    ws1.open();
    ws1.receive({ t: "welcome", proto: 2, boot_id: "b1", hb_ms: 15_000 });

    // seq 1 succeeds
    ws1.receive({
      t: "ev",
      session_id: "s_1",
      seq: 1,
      item: makeItem(1, { kind: "user_msg" }, { text: "ok" }),
    });
    // duplicate seq 1 ignored
    ws1.receive({
      t: "ev",
      session_id: "s_1",
      seq: 1,
      item: makeItem(1, { kind: "user_msg" }, { text: "dup" }),
    });
    expect(applied).toEqual([1]);
    expect(sock.getCursor("s_1")).toBe(1);

    // seq 2 throws on attempt 1 -> cursor stays at 1, forces reconnect for 1 replay
    ws1.receive({
      t: "ev",
      session_id: "s_1",
      seq: 2,
      item: makeItem(2, { kind: "assistant_msg" }, { text: "bad" }),
    });
    expect(sock.getCursor("s_1")).toBe(1);
    expect(skipped).toHaveLength(0);
    expect(ws1.closeCalls).toHaveLength(1);

    // Reconnect replays from after: 1
    vi.advanceTimersByTime(1000);
    expect(sockets).toHaveLength(2);
    const ws2 = sockets[1]!;
    ws2.open();
    expect(ws2.sent[0]).toEqual({
      t: "hello",
      proto: 2,
      subs: [{ session_id: "s_1", after: 1 }],
    });
    ws2.receive({ t: "welcome", proto: 2, boot_id: "b1", hb_ms: 15_000 });

    // seq 2 throws a second time -> skipped, cursor advances to 2, onItemSkipped fires
    ws2.receive({
      t: "ev",
      session_id: "s_1",
      seq: 2,
      item: makeItem(2, { kind: "assistant_msg" }, { text: "bad" }),
    });
    expect(failCount).toBe(2);
    expect(sock.getCursor("s_1")).toBe(2);
    expect(skipped).toHaveLength(1);
    expect(skipped[0]?.seq).toBe(2);

    // seq 3 processes normally without dropping the socket
    ws2.receive({
      t: "ev",
      session_id: "s_1",
      seq: 3,
      item: makeItem(3, { kind: "turn_end", status: "done" }),
    });
    expect(applied).toEqual([1, 3]);
    expect(sock.getCursor("s_1")).toBe(3);

    // Unsubscribed session ignores stale in-flight ev without resurrecting cursor
    sock.unsub("s_1");
    ws2.receive({
      t: "ev",
      session_id: "s_1",
      seq: 4,
      item: makeItem(4, { kind: "user_msg" }, { text: "stale" }),
    });
    expect(sock.getCursor("s_1")).toBeUndefined();
    expect(applied).toEqual([1, 3]);

    sock.stop();
  });

  it("recovers cleanly when a transient onItem failure succeeds on single replay", () => {
    const applied: number[] = [];
    const onItemSkipped = vi.fn();
    let failedOnce = false;

    const sock = new V2Socket({
      url: "ws://127.0.0.1:8760/v2/ws",
      wsFactory: factory,
      random: () => 0,
      onItem: (item) => {
        if (item.seq === 1 && !failedOnce) {
          failedOnce = true;
          throw new Error("transient glitch");
        }
        applied.push(item.seq);
      },
      onItemSkipped,
    });
    sock.sub("s_1", 0);
    sock.start();

    const ws1 = sockets[0]!;
    ws1.open();
    ws1.receive({ t: "welcome", proto: 2, boot_id: "b1", hb_ms: 15_000 });
    ws1.receive({
      t: "ev",
      session_id: "s_1",
      seq: 1,
      item: makeItem(1, { kind: "user_msg" }, { text: "retry me" }),
    });
    expect(sock.getCursor("s_1")).toBe(0);

    vi.advanceTimersByTime(1000);
    const ws2 = sockets[1]!;
    ws2.open();
    ws2.receive({ t: "welcome", proto: 2, boot_id: "b1", hb_ms: 15_000 });
    ws2.receive({
      t: "ev",
      session_id: "s_1",
      seq: 1,
      item: makeItem(1, { kind: "user_msg" }, { text: "retry me" }),
    });

    expect(applied).toEqual([1]);
    expect(sock.getCursor("s_1")).toBe(1);
    expect(onItemSkipped).not.toHaveBeenCalled();

    sock.stop();
  });

  it("handles watchdog timeout at 2.5*hb_ms, capped exponential backoff, and wake()", () => {
    const sock = new V2Socket({
      url: "ws://127.0.0.1:8760/v2/ws",
      wsFactory: factory,
      random: () => 1, // deterministic upper edge of jitter: exact raw delay
      initialBackoffMs: 1_000,
      maxBackoffMs: 30_000,
    });
    sock.start();
    const ws1 = sockets[0]!;
    ws1.open();
    ws1.receive({ t: "welcome", proto: 2, boot_id: "b1", hb_ms: 4_000 });

    // 2.5 * 4000 = 10_000ms; silent for 9_999ms stays open
    vi.advanceTimersByTime(9_999);
    expect(ws1.closeCalls).toHaveLength(0);

    // At 10_000ms watchdog triggers close + schedules reconnect in 1_000ms
    vi.advanceTimersByTime(1);
    expect(ws1.closeCalls).toHaveLength(1);

    // Repeated watchdog timeouts without receiving welcome back off 1s, 2s, 4s, 8s, 16s, 30s, 30s
    const expectedDelays = [1_000, 2_000, 4_000, 8_000, 16_000, 30_000, 30_000];
    let expectedSockets = 1;
    for (const delay of expectedDelays) {
      vi.advanceTimersByTime(delay - 1);
      expect(sockets).toHaveLength(expectedSockets);
      vi.advanceTimersByTime(1);
      expectedSockets += 1;
      expect(sockets).toHaveLength(expectedSockets);
      const latest = sockets[sockets.length - 1]!;
      latest.open();
      // Silence for 2.5 * 4000 = 10_000ms triggers next watchdog close without resetting backoff
      vi.advanceTimersByTime(10_000);
      expect(latest.closeCalls).toHaveLength(1);
    }

    // wake() cancels pending 30s backoff and reconnects immediately
    const beforeWake = sockets.length;
    sock.wake();
    expect(sockets).toHaveLength(beforeWake + 1);
    sock.stop();
  });

  it("handles close codes 4401 (auth lost), 4400/4403 (fatal), and !welcomed + isSignedOut", async () => {
    // 4401 -> onAuthLost, no reconnect
    const onAuthLost1 = vi.fn();
    const s1 = new V2Socket({
      url: "ws://127.0.0.1:8760/v2/ws",
      wsFactory: factory,
      onAuthLost: onAuthLost1,
    });
    s1.start();
    sockets[sockets.length - 1]!.serverClose(V2_WS_CLOSE_UNAUTHORIZED, "not signed in");
    expect(onAuthLost1).toHaveBeenCalledTimes(1);
    const lenAfter4401 = sockets.length;
    vi.advanceTimersByTime(60_000);
    expect(sockets.length).toBe(lenAfter4401);

    // 4403 -> onFatal(4403), no reconnect
    const onFatal4403 = vi.fn();
    const s2 = new V2Socket({
      url: "ws://127.0.0.1:8760/v2/ws",
      wsFactory: factory,
      onFatal: onFatal4403,
    });
    s2.start();
    sockets[sockets.length - 1]!.serverClose(V2_WS_CLOSE_FORBIDDEN_ORIGIN, "wrong origin");
    expect(onFatal4403).toHaveBeenCalledWith(4403, "wrong origin");
    const lenAfter4403 = sockets.length;
    vi.advanceTimersByTime(60_000);
    expect(sockets.length).toBe(lenAfter4403);

    // 4400 -> onFatal(4400), no reconnect
    const onFatal4400 = vi.fn();
    const s3 = new V2Socket({
      url: "ws://127.0.0.1:8760/v2/ws",
      wsFactory: factory,
      onFatal: onFatal4400,
    });
    s3.start();
    sockets[sockets.length - 1]!.serverClose(V2_WS_CLOSE_BAD_FRAME, "bad frame");
    expect(onFatal4400).toHaveBeenCalledWith(4400, "bad frame");

    // !welcomed && isSignedOut() === true -> onAuthLost, no reconnect
    const onAuthLost4 = vi.fn();
    const s4 = new V2Socket({
      url: "ws://127.0.0.1:8760/v2/ws",
      wsFactory: factory,
      isSignedOut: async () => true,
      onAuthLost: onAuthLost4,
    });
    s4.start();
    sockets[sockets.length - 1]!.serverClose(1006);
    await vi.runAllTimersAsync();
    expect(onAuthLost4).toHaveBeenCalledTimes(1);
  });
});

describe("v2Bridge", () => {
  afterEach(() => {
    resetWsHandlers();
  });

  it("maps every ItemPayload kind to the expected legacy event shapes", () => {
    // 1. user_msg
    const u = mapV2ItemToEvents(
      makeItem(
        1,
        {
          kind: "user_msg",
          attachments: [{ path: "data.csv", sha256: "a".repeat(64), size: 42 }],
        },
        { actor: "user", text: "Analyze data.csv" },
      ),
    );
    expect(u.events).toEqual([
      expect.objectContaining({
        type: "user_message",
        root_frame_id: "s_1",
        frame_id: "s_1",
        seq: 1,
        text: "Analyze data.csv",
        attachments: [{ path: "data.csv", sha256: "a".repeat(64), size: 42 }],
      }),
    ]);

    // 2. assistant_msg (non-streamed replay)
    const a1 = mapV2ItemToEvents(
      makeItem(
        2,
        {
          kind: "assistant_msg",
          bindings: [{ start: 0, end: 4, name: "mean", value_id: 7, shown: "3.14" }],
          partial: false,
        },
        { text: "3.14 is the mean." },
      ),
    );
    expect(a1.commitLive).toEqual([
      { session_id: "s_1", stream: "t_1" },
      { session_id: "s_1", stream: "thinking:t_1" },
      { session_id: "s_1", stream: "reasoning:t_1" },
    ]);
    expect(a1.events.map((e) => e.type)).toEqual(["text_chunk", "assistant_message"]);

    // 2b. assistant_msg when already live-streamed -> no duplicate text_chunk
    const aStreamed = mapV2ItemToEvents(
      makeItem(2, { kind: "assistant_msg" }, { text: "Hello" }),
      { liveStreamed: true },
    );
    expect(aStreamed.events.map((e) => e.type)).toEqual(["assistant_message"]);

    // 2c. assistant_msg fixing an earlier item -> review_status v2 replacement
    const aFix = mapV2ItemToEvents(
      makeItem(3, { kind: "assistant_msg", fixes_item: 102 }, { text: "Revised answer" }),
    );
    expect(aFix.events).toEqual([
      expect.objectContaining({
        type: "review_status",
        version: "v2",
        v1_message_id: "102",
        updated_message_id: "103",
        updated_text: "Revised answer",
      }),
    ]);

    // 3. llm_call
    const llm = mapV2ItemToEvents(
      makeItem(4, {
        kind: "llm_call",
        provider: "openai",
        model: "gpt-5.4",
        purpose: "chat",
        prompt_sha256: "b".repeat(64),
        ms: 350,
        stop: "end",
        tokens_in: 100,
        tokens_out: 40,
      }),
    );
    expect(llm.events[0]).toMatchObject({ type: "llm_call", model: "gpt-5.4", tokens_out: 40 });

    // 4. tool_call
    const tc = mapV2ItemToEvents(
      makeItem(5, {
        kind: "tool_call",
        call_id: "call_1",
        name: "read_file",
        args: { path: "notes.md" },
      }),
    );
    expect(tc.events[0]).toMatchObject({
      type: "step",
      step_id: "call_1",
      kind: "read",
      title: "read_file",
      input: { path: "notes.md" },
      status: "running",
    });

    // 5. tool_result (ok and error)
    const trOk = mapV2ItemToEvents(
      makeItem(6, {
        kind: "tool_result",
        call_id: "call_1",
        status: "ok",
        preview: "done",
        sources: ["doi:10.1000/xyz"],
      }),
    );
    expect(trOk.events[0]).toMatchObject({
      type: "step_update",
      step_id: "call_1",
      status: "done",
      output: { preview: "done", sources: ["doi:10.1000/xyz"] },
    });

    const trErr = mapV2ItemToEvents(
      makeItem(7, {
        kind: "tool_result",
        call_id: "call_2",
        status: "error",
        preview: "File missing",
      }),
    );
    expect(trErr.events[0]).toMatchObject({
      type: "step_update",
      step_id: "call_2",
      status: "error",
      output: { error: "File missing" },
    });

    // 6. code
    const code = mapV2ItemToEvents(
      makeItem(
        8,
        { kind: "code", lang: "python", code_sha256: "c".repeat(64), call_id: "call_3" },
        { run_id: "r_1", text: "print(1)" },
      ),
    );
    expect(code.events[0]).toMatchObject({
      type: "notebook_cell_start",
      producing_cell_id: "r_1",
      language: "python",
      source: "print(1)",
      origin: "agent",
    });

    // 7. code_result
    const cr = mapV2ItemToEvents(
      makeItem(
        9,
        {
          kind: "code_result",
          status: "ok",
          ms: 120,
          reported: ["mean"],
          outputs: [{ path: "fig.png", sha256: "d".repeat(64), size: 999 }],
        },
        { run_id: "r_1", text: "1\n" },
      ),
    );
    expect(cr.events[0]).toMatchObject({
      type: "notebook_cell_finished",
      producing_cell_id: "r_1",
      status: "ok",
      stdout: "1\n",
      files_written: ["fig.png"],
    });
    expect(cr.commitLive?.[0]).toEqual({ session_id: "s_1", stream: "run:r_1" });

    // 8. artifact
    const art = mapV2ItemToEvents(
      makeItem(
        10,
        {
          kind: "artifact",
          artifact_version_id: "av_1",
          path: "fig.png",
          sha256: "e".repeat(64),
          version_no: 2,
        },
        { run_id: "r_1" },
      ),
    );
    expect(art.events[0]).toMatchObject({
      type: "artifact_created",
      artifact_id: "av_1",
      filename: "fig.png",
      producing_cell_id: "r_1",
      artifact: {
        id: "av_1",
        version_id: "av_1",
        version_no: 2,
        filename: "fig.png",
        checksum: "e".repeat(64),
      },
    });

    // 9. approval_ask
    const ask = mapV2ItemToEvents(
      makeItem(
        11,
        {
          kind: "approval_ask",
          approval_id: "ap_1",
          trigger: "network",
          action_sha256: "f".repeat(64),
        },
        { text: "Fetch api.crossref.org" },
      ),
    );
    expect(ask.events[0]).toMatchObject({
      type: "await_permission",
      decision_id: "ap_1",
      tool: "network",
      title: "Fetch api.crossref.org",
      action_sha256: "f".repeat(64),
    });

    // 10. approval_answer
    const ans = mapV2ItemToEvents(
      makeItem(12, {
        kind: "approval_answer",
        approval_id: "ap_1",
        decision: "approved",
        scope: "session",
      }),
    );
    expect(ans.events[0]).toMatchObject({
      type: "permission_resolved",
      decision_id: "ap_1",
      allow: true,
      decision: "approved",
      scope: "session",
    });

    // 11. review
    const rev = mapV2ItemToEvents(
      makeItem(
        13,
        {
          kind: "review",
          review_id: "rv_1",
          subject_sha256: "1".repeat(64),
          badge: "needs_attention",
          open_findings: 2,
        },
        { actor: "reviewer" },
      ),
    );
    expect(rev.events[0]).toMatchObject({
      type: "review_status",
      review_id: "rv_1",
      badge: "needs_attention",
      open_findings: 2,
      review_state: "completed_with_issues",
    });

    // 12. auto_state (running & terminal)
    const autoRun = mapV2ItemToEvents(
      makeItem(14, {
        kind: "auto_state",
        auto_run_id: "au_1",
        old: null,
        new: "running",
        step: 1,
        spent_uusd: 500,
      }),
    );
    expect(autoRun.events[0]).toMatchObject({
      type: "auto_run_started",
      auto_run_id: "au_1",
      state: "running",
    });

    const autoDone = mapV2ItemToEvents(
      makeItem(15, {
        kind: "auto_state",
        auto_run_id: "au_1",
        old: "running",
        new: "done",
        reason: "goal_met",
      }),
    );
    expect(autoDone.events[0]).toMatchObject({
      type: "auto_run_terminal",
      auto_run_id: "au_1",
      state: "done",
      reason: "goal_met",
    });

    // 13. compaction
    const comp = mapV2ItemToEvents(
      makeItem(
        16,
        { kind: "compaction", through_seq: 15, keep_run_ids: ["r_1"] },
        { actor: "system", text: "Compacted summary" },
      ),
    );
    expect(comp.events[0]).toMatchObject({
      type: "compaction",
      through_seq: 15,
      keep_run_ids: ["r_1"],
      summary: "Compacted summary",
    });

    // 14. turn_end (done & interrupted)
    const teDone = mapV2ItemToEvents(
      makeItem(17, { kind: "turn_end", status: "done", stop_reason: "end" }, { actor: "system" }),
    );
    expect(teDone.events[0]).toMatchObject({
      type: "frame_update",
      status: "completed",
      raw_status: "done",
      execution_id: "t_1",
    });

    const teInt = mapV2ItemToEvents(
      makeItem(
        18,
        { kind: "turn_end", status: "interrupted", stop_reason: "restart" },
        { actor: "system" },
      ),
    );
    expect(teInt.events[0]).toMatchObject({
      type: "frame_update",
      status: "cancelled",
      raw_status: "interrupted",
    });

    // 15. note: regular, kernel_restart, and redaction refetch
    const noteReg = mapV2ItemToEvents(
      makeItem(19, { kind: "note", code: "tool_call_truncated", args: { error: "eof" } }, { actor: "system" }),
    );
    expect(noteReg.refetchSession).toBeUndefined();
    expect(noteReg.events[0]).toMatchObject({
      type: "session_note",
      code: "tool_call_truncated",
      refetch: false,
    });

    const noteKernel = mapV2ItemToEvents(
      makeItem(
        20,
        {
          kind: "note",
          code: "kernel_restart",
          args: { kernel_id: "k_s_1_python", lang: "python", kernel_epoch: 2 },
        },
        { actor: "system" },
      ),
    );
    expect(noteKernel.events.map((e) => e.type)).toEqual(["kernel_status", "session_note"]);

    const noteRedact = mapV2ItemToEvents(
      makeItem(21, { kind: "note", code: "redacted", args: { seqs: [1, 2] } }, { actor: "system" }),
    );
    expect(noteRedact.refetchSession).toBe("s_1");
    expect(noteRedact.events[0]).toMatchObject({
      type: "session_note",
      code: "redacted",
      refetch: true,
    });
  });

  it("maps Live and State frames and integrates V2Socket with registry onEvent", () => {
    // Live mapping across prose, reasoning, and cell streams
    expect(
      mapV2LiveToEvents({
        session_id: "s_1",
        stream: "t_1",
        delta: "Hi😀",
        off: 4,
        gap: false,
      }),
    ).toEqual([
      expect.objectContaining({
        type: "text_chunk",
        root_frame_id: "s_1",
        turn_id: "t_1",
        chunk: "Hi😀",
        gap: false,
      }),
    ]);

    expect(
      mapV2LiveToEvents({
        session_id: "s_1",
        stream: "thinking:t_1",
        delta: "ponder",
        off: 6,
        gap: true,
      }),
    ).toEqual([
      expect.objectContaining({
        type: "reasoning_chunk",
        turn_id: "t_1",
        chunk: "ponder",
        gap: true,
      }),
    ]);

    expect(
      mapV2LiveToEvents({
        session_id: "s_1",
        stream: "run:r_1:stderr",
        delta: "warn\n",
        off: 5,
        gap: false,
      }),
    ).toEqual([
      expect.objectContaining({
        type: "notebook_cell_chunk",
        producing_cell_id: "r_1",
        stream: "stderr",
        chunk: "warn\n",
        chunk_id: 5,
      }),
    ]);

    // State mapping
    const stateEvents = mapV2StateToEvents({
      t: "state",
      session_id: "s_1",
      turn: "t_9",
      auto: "running",
      kernel: "busy",
      pending: 2,
    });
    expect(stateEvents.map((e) => e.type)).toEqual([
      "frame_update",
      "kernel_status",
      "auto_run_started",
    ]);
    expect(stateEvents[0]).toMatchObject({
      status: "processing",
      execution_id: "t_9",
      pending_approvals: 2,
    });

    // End-to-end V2Socket + createV2Bridge + registry.ts onEvent
    const seen: WsMessage[] = [];
    for (const type of ["text_chunk", "assistant_message", "session_note", "frame_update"]) {
      registerWsHandler(type, (m) => seen.push(m));
    }

    const refetches: string[] = [];
    const created: FakeV2Ws[] = [];
    const sock = new V2Socket({
      url: "ws://127.0.0.1:8760/v2/ws",
      wsFactory: (u) => {
        const ws = new FakeV2Ws(u);
        created.push(ws);
        return ws;
      },
      onItem: (item) => bridge.handleItem(item),
      onLive: (u) => bridge.handleLive(u),
      onState: (st) => bridge.handleState(st),
    });

    const commitSpy = vi.spyOn(sock, "commitLive");
    const bridge = createV2Bridge({
      dispatch: onEvent,
      commitLive: (sid, stream) => sock.commitLive(sid, stream),
      onRefetchSession: (sid) => refetches.push(sid),
    });

    sock.sub("s_1", 0);
    sock.start();
    const ws = created[0]!;
    ws.open();
    ws.receive({ t: "welcome", proto: 2, boot_id: "b1", hb_ms: 15_000 });

    // Stream live chunk then commit via assistant_msg
    ws.receive({ t: "live", session_id: "s_1", stream: "t_1", off: 0, text: "Hello " });
    ws.receive({ t: "live", session_id: "s_1", stream: "t_1", off: 6, text: "world" });
    expect(sock.getLiveBuffer("s_1", "t_1")?.text).toBe("Hello world");

    ws.receive({
      t: "ev",
      session_id: "s_1",
      seq: 1,
      item: makeItem(1, { kind: "assistant_msg" }, { text: "Hello world" }),
    });

    expect(commitSpy).toHaveBeenCalledWith("s_1", "t_1");
    expect(sock.getLiveBuffer("s_1", "t_1")).toBeUndefined();
    // Only the 2 live text_chunks + 1 assistant_message (no duplicate 3rd text_chunk)
    expect(seen.filter((m) => m.type === "text_chunk")).toHaveLength(2);
    expect(seen.filter((m) => m.type === "assistant_message")).toHaveLength(1);

    // Redaction note triggers refetch callback
    ws.receive({
      t: "ev",
      session_id: "s_1",
      seq: 2,
      item: makeItem(2, { kind: "note", code: "redaction", args: { count: 1 } }, { actor: "system" }),
    });
    expect(refetches).toEqual(["s_1"]);

    sock.stop();
  });
});
