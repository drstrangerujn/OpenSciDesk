import type {
  CaughtUp,
  ClientFrame,
  Error as WsServerError,
  Event as WsEvent,
  Item,
  LiveBuf,
  ServerFrame,
  State as WsState,
  Welcome,
} from "../../api/v2Types";

export const V2_WS_CLOSE_BAD_FRAME = 4400;
export const V2_WS_CLOSE_UNAUTHORIZED = 4401;
export const V2_WS_CLOSE_FORBIDDEN_ORIGIN = 4403;
export const V2_WS_CLOSE_TIMEOUT = 4408;

export const DEFAULT_HB_MS = 15_000;
export const WATCHDOG_MULTIPLIER = 2.5;
export const DEFAULT_INITIAL_BACKOFF_MS = 1_000;
export const DEFAULT_MAX_BACKOFF_MS = 30_000;

export interface V2WsCloseEvent {
  code?: number;
  reason?: string;
}

export interface V2WsLike {
  readyState: number;
  send(data: string): void;
  close(code?: number, reason?: string): void;
  onopen: ((ev?: unknown) => void) | null;
  onclose: ((ev?: V2WsCloseEvent) => void) | null;
  onmessage: ((ev: { data: unknown }) => void) | null;
  onerror: ((ev?: unknown) => void) | null;
}

export type V2WsFactory = (url: string) => V2WsLike;

export interface V2LiveUpdate {
  session_id: string;
  stream: string;
  delta: string;
  text: string;
  off: number;
  gap: boolean;
}

export interface V2SocketOptions {
  /** Override WebSocket URL (defaults to `ws(s)://<origin>/v2/ws`). */
  url?: string;
  /** Injectable WebSocket constructor/factory for tests. */
  wsFactory?: V2WsFactory;
  /**
   * Called when the socket closes before `welcome` to distinguish auth loss
   * from a transient network error. Defaults to checking `GET /v2/boot` for 401.
   */
  isSignedOut?: () => Promise<boolean>;
  /** Injectable RNG in `[0, 1)` for deterministic backoff jitter tests. */
  random?: () => number;
  initialBackoffMs?: number;
  maxBackoffMs?: number;
  onWelcome?: (frame: Welcome) => void;
  onItem?: (item: Item, frame: WsEvent) => void;
  onItemSkipped?: (item: Item, error: unknown) => void;
  onLive?: (update: V2LiveUpdate) => void;
  onState?: (frame: WsState) => void;
  onCaughtUp?: (frame: CaughtUp) => void;
  onServerError?: (frame: WsServerError) => void;
  onBootChange?: (nextBootId: string, prevBootId: string) => void;
  onAuthLost?: () => void;
  onFatal?: (code: number, reason: string) => void;
  onConnectionChange?: (connected: boolean) => void;
}

/**
 * Apply one ephemeral `Live` frame onto a `LiveBuf` using UTF-16 code-unit
 * offsets (`f.text.length`, matching Python `ws_pump.u16_len`).
 *
 * - Drops duplicate or already-covered ranges (`end <= cur`).
 * - Slices overlapping prefixes at the exact UTF-16 boundary (`cur - f.off`).
 * - Inserts `"…"` and marks `gap: true` when `f.off > cur`.
 */
export function applyLive(
  buf: LiveBuf | undefined,
  f: { off: number; text: string },
): LiveBuf {
  const cur = buf?.off ?? 0;
  const prevText = buf?.text ?? "";
  const prevGap = buf?.gap ?? false;
  const off = Math.max(0, f.off);
  const end = off + f.text.length;

  if (end <= cur) {
    return buf
      ? { off: cur, text: prevText, gap: prevGap }
      : { off: 0, text: "", gap: false };
  }

  if (off > cur) {
    return {
      off: end,
      text: `${prevText}…${f.text}`,
      gap: true,
    };
  }

  const added = off < cur ? f.text.slice(cur - off) : f.text;
  return {
    off: end,
    text: prevText + added,
    gap: prevGap,
  };
}

export function defaultV2WsUrl(
  loc?: { protocol: string; host: string },
): string {
  const resolved =
    loc ??
    (typeof location !== "undefined"
      ? location
      : { protocol: "http:", host: "127.0.0.1:8760" });
  const scheme = resolved.protocol === "https:" ? "wss:" : "ws:";
  return `${scheme}//${resolved.host}/v2/ws`;
}

async function defaultIsSignedOut(): Promise<boolean> {
  if (typeof fetch !== "function") return false;
  try {
    const res = await fetch("/v2/boot", { credentials: "same-origin" });
    return res.status === 401;
  } catch {
    return false;
  }
}

function defaultWsFactory(url: string): V2WsLike {
  if (typeof WebSocket !== "function") {
    throw new Error("WebSocket is not available");
  }
  return new WebSocket(url) as unknown as V2WsLike;
}

function liveKey(sessionId: string, stream: string): string {
  return `${sessionId}\0${stream}`;
}

function poisonKey(sessionId: string, seq: number): string {
  return `${sessionId}:${seq}`;
}

/**
 * Resumable multiplexed `/v2/ws` client implementing OpenSciDesk v2 protocol:
 * hello/welcome handshake, ping/pong, 2.5x heartbeat watchdog, capped jittered
 * exponential reconnect, boot_id live-buffer reset, and poison-pill single
 * replay then skip.
 */
export class V2Socket {
  private readonly opts: V2SocketOptions;
  private readonly wsFactory: V2WsFactory;
  private readonly isSignedOutFn: () => Promise<boolean>;
  private readonly randomFn: () => number;
  private readonly initialBackoffMs: number;
  private readonly maxBackoffMs: number;

  private ws: V2WsLike | null = null;
  private stopped = true;
  private welcomed = false;
  private bootId: string | null = null;
  private hbMs = DEFAULT_HB_MS;
  private reconnectAttempt = 0;

  private watchdogTimer: ReturnType<typeof setTimeout> | null = null;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;

  private readonly cursors = new Map<string, number>();
  private readonly liveBuffers = new Map<string, LiveBuf>();
  private readonly poisoned = new Set<string>();

  constructor(opts: V2SocketOptions = {}) {
    this.opts = opts;
    this.wsFactory = opts.wsFactory ?? defaultWsFactory;
    this.isSignedOutFn = opts.isSignedOut ?? defaultIsSignedOut;
    this.randomFn = opts.random ?? Math.random;
    this.initialBackoffMs = opts.initialBackoffMs ?? DEFAULT_INITIAL_BACKOFF_MS;
    this.maxBackoffMs = opts.maxBackoffMs ?? DEFAULT_MAX_BACKOFF_MS;
  }

  start(): void {
    this.stopped = false;
    if (this.ws && (this.ws.readyState === 0 || this.ws.readyState === 1)) {
      return;
    }
    this.clearReconnectTimer();
    this.connect();
  }

  stop(): void {
    this.stopped = true;
    this.welcomed = false;
    this.clearWatchdog();
    this.clearReconnectTimer();
    this.poisoned.clear();
    const sock = this.ws;
    this.ws = null;
    if (sock) {
      this.detachSocket(sock);
      try {
        sock.close(1000, "client stop");
      } catch {
        // Ignore close errors on already-closed sockets.
      }
    }
  }

  sub(sessionId: string, after?: number): void {
    const nextAfter =
      after !== undefined
        ? Math.max(0, Math.floor(after))
        : (this.cursors.get(sessionId) ?? 0);
    this.cursors.set(sessionId, nextAfter);
    if (this.welcomed && this.ws && this.ws.readyState === 1) {
      this.sendFrame({ t: "sub", session_id: sessionId, after: nextAfter });
    }
  }

  unsub(sessionId: string): void {
    this.cursors.delete(sessionId);
    this.commitLive(sessionId);
    const prefix = `${sessionId}:`;
    for (const key of this.poisoned) {
      if (key.startsWith(prefix)) {
        this.poisoned.delete(key);
      }
    }
    if (this.welcomed && this.ws && this.ws.readyState === 1) {
      this.sendFrame({ t: "unsub", session_id: sessionId });
    }
  }

  /**
   * Drop ephemeral live buffer(s) once durable content replaces them.
   */
  commitLive(sessionId: string, stream?: string): void {
    if (stream !== undefined) {
      this.liveBuffers.delete(liveKey(sessionId, stream));
      return;
    }
    const prefix = `${sessionId}\0`;
    for (const key of this.liveBuffers.keys()) {
      if (key.startsWith(prefix)) {
        this.liveBuffers.delete(key);
      }
    }
  }

  /**
   * Immediately attempt reconnection (e.g. on browser `online` or tab focus)
   * if active and not currently connected.
   */
  wake(): void {
    if (this.stopped) return;
    if (this.ws && (this.ws.readyState === 0 || this.ws.readyState === 1)) {
      return;
    }
    this.clearReconnectTimer();
    this.reconnectAttempt = 0;
    this.connect();
  }

  getCursor(sessionId: string): number | undefined {
    return this.cursors.get(sessionId);
  }

  getLiveBuffer(sessionId: string, stream: string): LiveBuf | undefined {
    return this.liveBuffers.get(liveKey(sessionId, stream));
  }

  isConnected(): boolean {
    return this.welcomed && this.ws !== null && this.ws.readyState === 1;
  }

  private connect(): void {
    if (this.stopped) return;
    this.clearWatchdog();

    const prev = this.ws;
    if (prev) {
      this.detachSocket(prev);
      try {
        prev.close(1000, "superseded");
      } catch {
        // Ignore already-closed sockets.
      }
    }

    const url = this.opts.url ?? defaultV2WsUrl();
    const sock = this.wsFactory(url);
    this.ws = sock;
    this.welcomed = false;

    sock.onopen = () => {
      if (this.ws !== sock || this.stopped) return;
      const subs = Array.from(this.cursors.entries()).map(([session_id, after]) => ({
        session_id,
        after,
      }));
      this.sendFrame({ t: "hello", proto: 2, subs });
      this.armWatchdog();
    };

    sock.onmessage = (ev) => {
      if (this.ws !== sock || this.stopped) return;
      this.handleRawMessage(ev.data);
    };

    sock.onerror = () => {
      // Close event handles state transitions and reconnection.
    };

    sock.onclose = (ev) => {
      if (this.ws !== sock) return;
      this.ws = null;
      this.clearWatchdog();
      const wasWelcomed = this.welcomed;
      this.welcomed = false;
      this.opts.onConnectionChange?.(false);

      if (this.stopped) return;

      const code = typeof ev?.code === "number" ? ev.code : 1006;
      const reason = typeof ev?.reason === "string" ? ev.reason : "";

      if (code === V2_WS_CLOSE_UNAUTHORIZED) {
        this.stopped = true;
        this.opts.onAuthLost?.();
        return;
      }

      if (
        code === V2_WS_CLOSE_BAD_FRAME ||
        code === V2_WS_CLOSE_FORBIDDEN_ORIGIN
      ) {
        this.stopped = true;
        this.opts.onFatal?.(code, reason);
        return;
      }

      if (!wasWelcomed) {
        void this.handlePreWelcomeClose();
        return;
      }

      this.scheduleReconnect();
    };
  }

  private async handlePreWelcomeClose(): Promise<void> {
    let signedOut = false;
    try {
      signedOut = await this.isSignedOutFn();
    } catch {
      signedOut = false;
    }
    if (this.stopped) return;
    if (signedOut) {
      this.stopped = true;
      this.opts.onAuthLost?.();
      return;
    }
    this.scheduleReconnect();
  }

  private handleRawMessage(raw: unknown): void {
    if (typeof raw !== "string") return;
    let frame: ServerFrame;
    try {
      frame = JSON.parse(raw) as ServerFrame;
    } catch {
      return;
    }
    if (!frame || typeof frame !== "object" || typeof frame.t !== "string") {
      return;
    }

    this.armWatchdog();

    switch (frame.t) {
      case "welcome": {
        this.welcomed = true;
        this.reconnectAttempt = 0;
        if (typeof frame.hb_ms === "number" && frame.hb_ms > 0) {
          this.hbMs = frame.hb_ms;
        }
        this.armWatchdog();

        if (this.bootId !== null && this.bootId !== frame.boot_id) {
          const prevBootId = this.bootId;
          this.bootId = frame.boot_id;
          // Daemon restarted: drop ephemeral live buffers but keep durable cursors.
          this.liveBuffers.clear();
          this.opts.onBootChange?.(frame.boot_id, prevBootId);
        } else {
          this.bootId = frame.boot_id;
        }

        this.opts.onConnectionChange?.(true);
        this.opts.onWelcome?.(frame);
        break;
      }

      case "ping": {
        this.sendFrame({ t: "pong", n: frame.n });
        break;
      }

      case "ev": {
        if (!this.cursors.has(frame.session_id)) {
          return;
        }
        const cur = this.cursors.get(frame.session_id) ?? 0;
        if (frame.seq <= cur) {
          return;
        }
        const pKey = poisonKey(frame.session_id, frame.seq);
        try {
          this.opts.onItem?.(frame.item, frame);
        } catch (err) {
          if (this.poisoned.has(pKey)) {
            this.poisoned.delete(pKey);
            this.cursors.set(frame.session_id, frame.seq);
            this.opts.onItemSkipped?.(frame.item, err);
            return;
          }
          this.poisoned.add(pKey);
          this.forceReconnect("poison replay");
          return;
        }
        this.poisoned.delete(pKey);
        this.cursors.set(frame.session_id, frame.seq);
        break;
      }

      case "live": {
        if (!this.cursors.has(frame.session_id)) {
          return;
        }
        const key = liveKey(frame.session_id, frame.stream);
        const prev = this.liveBuffers.get(key);
        const prevText = prev?.text ?? "";
        const next = applyLive(prev, { off: frame.off, text: frame.text });
        this.liveBuffers.set(key, next);
        const delta = next.text.slice(prevText.length);
        if (delta.length > 0 || (next.gap && !prev?.gap)) {
          this.opts.onLive?.({
            session_id: frame.session_id,
            stream: frame.stream,
            delta,
            text: next.text,
            off: next.off,
            gap: next.gap,
          });
        }
        break;
      }

      case "state": {
        this.opts.onState?.(frame);
        break;
      }

      case "caught_up": {
        this.opts.onCaughtUp?.(frame);
        break;
      }

      case "err": {
        this.opts.onServerError?.(frame);
        break;
      }
    }
  }

  private sendFrame(frame: ClientFrame): void {
    const sock = this.ws;
    if (!sock || sock.readyState !== 1) return;
    try {
      sock.send(JSON.stringify(frame));
    } catch {
      // Closed mid-send; close handler will schedule reconnect.
    }
  }

  private armWatchdog(): void {
    this.clearWatchdog();
    const timeoutMs = Math.round(this.hbMs * WATCHDOG_MULTIPLIER);
    this.watchdogTimer = setTimeout(() => {
      this.watchdogTimer = null;
      this.forceReconnect("watchdog timeout");
    }, timeoutMs);
  }

  private clearWatchdog(): void {
    if (this.watchdogTimer !== null) {
      clearTimeout(this.watchdogTimer);
      this.watchdogTimer = null;
    }
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private forceReconnect(reason: string): void {
    if (this.stopped) return;
    const sock = this.ws;
    this.ws = null;
    this.clearWatchdog();
    const wasWelcomed = this.welcomed;
    this.welcomed = false;
    if (sock) {
      this.detachSocket(sock);
      try {
        sock.close(4000, reason);
      } catch {
        // Ignore close errors.
      }
    }
    if (wasWelcomed) {
      this.opts.onConnectionChange?.(false);
    }
    this.scheduleReconnect();
  }

  private nextBackoffDelay(): number {
    const attempt = this.reconnectAttempt;
    this.reconnectAttempt += 1;
    const raw = Math.min(
      this.maxBackoffMs,
      this.initialBackoffMs * 2 ** attempt,
    );
    const jitterFactor = 0.75 + 0.25 * Math.min(1, Math.max(0, this.randomFn()));
    return Math.max(1, Math.round(raw * jitterFactor));
  }

  private scheduleReconnect(): void {
    if (this.stopped || this.reconnectTimer !== null) return;
    const delay = this.nextBackoffDelay();
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (!this.stopped) {
        this.connect();
      }
    }, delay);
  }

  private detachSocket(sock: V2WsLike): void {
    sock.onopen = null;
    sock.onclose = null;
    sock.onmessage = null;
    sock.onerror = null;
  }
}
