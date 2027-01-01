import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ServerFrame } from "../../api/v2Types";
import { currentId } from "../../stores/session";
import { resetStoreFields } from "../../stores/signal-field";
import { _seqSeen, _streamEpoch, ws as wsSignal } from "../../stores/stream";
import {
  clearWsPing,
  connectWS,
  getV2Socket,
  handleIncomingMessage,
  setWebSocketImpl,
  sub,
  unsub,
  wsUrl,
  type WsSocket,
} from "./connect";
import { registerWsHandler, resetWsHandlers } from "./registry";

class FakeV2WebSocket implements WsSocket {
  static instances: FakeV2WebSocket[] = [];
  url: string;
  readyState = 0;
  sent: string[] = [];
  closed = false;
  onopen: ((ev?: unknown) => void) | null = null;
  onclose: ((ev?: unknown) => void) | null = null;
  onmessage: ((ev: { data: unknown }) => void) | null = null;
  onerror: ((ev?: unknown) => void) | null = null;

  constructor(url: string) {
    this.url = url;
    FakeV2WebSocket.instances.push(this);
  }

  send(data: string): void {
    this.sent.push(data);
  }

  close(): void {
    this.closed = true;
    this.readyState = 3;
  }

  open(): void {
    this.readyState = 1;
    this.onopen?.({});
  }

  drop(code = 1006, reason = ""): void {
    this.readyState = 3;
    this.onclose?.({ code, reason });
  }

  receive(frame: ServerFrame): void {
    this.onmessage?.({ data: JSON.stringify(frame) });
  }
}

describe("connectWS (V2Socket + V2Bridge wiring)", () => {
  beforeEach(() => {
    resetStoreFields();
    resetWsHandlers();
    FakeV2WebSocket.instances = [];
    setWebSocketImpl(FakeV2WebSocket);
    vi.stubGlobal("location", { protocol: "http:", host: "example.test:8760" });
    vi.useFakeTimers();
  });

  afterEach(() => {
    clearWsPing();
    setWebSocketImpl(undefined);
    vi.clearAllTimers();
    vi.unstubAllGlobals();
    vi.useRealTimers();
    resetWsHandlers();
  });

  it("builds the /v2/ws URL for http and https", () => {
    expect(wsUrl({ protocol: "http:", host: "h" })).toBe("ws://h/v2/ws");
    expect(wsUrl({ protocol: "https:", host: "h" })).toBe("wss://h/v2/ws");
  });

  it("connects to /v2/ws, sends v2 hello with active cursor, and tracks boot_id", () => {
    currentId.value = "sid-1";
    _seqSeen.value["sid-1"] = 7;
    connectWS({ isSignedOut: async () => false });

    const socket = FakeV2WebSocket.instances[0];
    expect(socket).toBeDefined();
    expect(socket!.url).toBe("ws://example.test:8760/v2/ws");
    expect(wsSignal.value).toBe(getV2Socket());

    socket!.open();
    expect(JSON.parse(socket!.sent[0]!)).toEqual({
      t: "hello",
      proto: 2,
      subs: [{ session_id: "sid-1", after: 7 }],
    });

    socket!.receive({ t: "welcome", proto: 2, boot_id: "boot-abc", hb_ms: 15_000 });
    expect(_streamEpoch.value).toBe("boot-abc");
  });

  it("routes sub(sid, maxSeq) and unsub(sid) directly onto V2Socket", () => {
    connectWS({ isSignedOut: async () => false });
    const socket = FakeV2WebSocket.instances[0]!;
    socket.open();
    socket.receive({ t: "welcome", proto: 2, boot_id: "boot-1", hb_ms: 15_000 });

    sub("sid-42", 19);
    expect(_seqSeen.value["sid-42"]).toBe(19);
    expect(JSON.parse(socket.sent[1]!)).toEqual({
      t: "sub",
      session_id: "sid-42",
      after: 19,
    });

    unsub("sid-42");
    expect(JSON.parse(socket.sent[2]!)).toEqual({
      t: "unsub",
      session_id: "sid-42",
    });
  });

  it("bridges v2 ev/live/state frames onto registry handlers and advances _seqSeen after dispatch", () => {
    const events: Array<{ type: string; seq?: number; chunk?: string }> = [];
    registerWsHandler("assistant_message", (m) =>
      events.push({ type: String(m.type), seq: Number(m.seq) }),
    );
    registerWsHandler("text_chunk", (m) =>
      events.push({ type: String(m.type), chunk: String(m.chunk ?? "") }),
    );
    registerWsHandler("kernel_status", (m) =>
      events.push({ type: String(m.type) }),
    );

    connectWS({ isSignedOut: async () => false });
    const socket = FakeV2WebSocket.instances[0]!;
    socket.open();
    socket.receive({ t: "welcome", proto: 2, boot_id: "boot-1", hb_ms: 15_000 });
    sub("sid-1", 0);

    socket.receive({
      t: "live",
      session_id: "sid-1",
      stream: "turn-1",
      off: 0,
      text: "Hello ",
    });
    socket.receive({
      t: "ev",
      session_id: "sid-1",
      seq: 3,
      item: {
        id: 101,
        session_id: "sid-1",
        seq: 3,
        actor: "assistant",
        turn_id: "turn-1",
        run_id: null,
        ts: 1700000000,
        data: { kind: "assistant_msg", bindings: [], partial: false, fixes_item: null },
        text: "Hello world",
      },
    });
    socket.receive({
      t: "state",
      session_id: "sid-1",
      turn: null,
      auto: null,
      kernel: "idle",
      pending: 0,
    });

    expect(_seqSeen.value["sid-1"]).toBe(3);
    expect(events).toEqual([
      { type: "text_chunk", chunk: "Hello " },
      { type: "assistant_message", seq: 3 },
      { type: "kernel_status" },
    ]);
  });

  it("invokes onAuthLost on 4401 unauthorized close without reconnecting", () => {
    const onAuthLost = vi.fn();
    connectWS({ onAuthLost, isSignedOut: async () => true });
    const socket = FakeV2WebSocket.instances[0]!;
    socket.drop(4401, "unauthorized");
    expect(onAuthLost).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(60_000);
    expect(FakeV2WebSocket.instances).toHaveLength(1);
  });

  it("handleIncomingMessage advances _seqSeen after onEvent and drops duplicates", () => {
    const applied: string[] = [];
    registerWsHandler("custom_ev", (m) => applied.push(`${String(m.seq)}:${String(m.status)}`));
    handleIncomingMessage(JSON.stringify({ type: "custom_ev", root_frame_id: "fid", seq: 5, status: "processing" }));
    handleIncomingMessage(JSON.stringify({ type: "custom_ev", root_frame_id: "fid", seq: 5, status: "processing" }));
    handleIncomingMessage(JSON.stringify({ type: "custom_ev", root_frame_id: "fid", seq: 4, status: "failed" }));
    handleIncomingMessage(JSON.stringify({ type: "custom_ev", root_frame_id: "fid", seq: 6, status: "completed" }));
    expect(applied).toEqual(["5:processing", "6:completed"]);
    expect(_seqSeen.value.fid).toBe(6);
  });
});
