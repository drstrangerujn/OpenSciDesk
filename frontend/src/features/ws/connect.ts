import { currentId, project } from "../../stores/session";
import { _seqSeen, _streamEpoch, ws as wsSignal } from "../../stores/stream";
import { scheduleLoadArtifacts } from "./handlers";
import { onEvent } from "./registry";
import type { WsMessage } from "./types";
import { createV2Bridge, type V2Bridge } from "./v2Bridge";
import {
  DEFAULT_HB_MS,
  DEFAULT_INITIAL_BACKOFF_MS,
  DEFAULT_MAX_BACKOFF_MS,
  V2Socket,
  WATCHDOG_MULTIPLIER,
  defaultV2WsUrl,
  type V2WsLike,
} from "./v2Socket";

export const WS_PING_MS = DEFAULT_HB_MS;
export const WS_PONG_TIMEOUT_MS = Math.round(DEFAULT_HB_MS * WATCHDOG_MULTIPLIER);
export const WS_RECONNECT_MS = DEFAULT_INITIAL_BACKOFF_MS;
export const WS_RECONNECT_MAX_MS = DEFAULT_MAX_BACKOFF_MS;
export const WS_RECONNECT_JITTER_MS = 500;

export type WsSocket = {
  readyState: number;
  send: (data: string) => void;
  close?: (code?: number, reason?: string) => void;
  onopen: ((ev?: unknown) => void) | null;
  onclose: ((ev?: unknown) => void) | null;
  onmessage: ((ev: { data: unknown }) => void) | null;
  onerror?: ((ev?: unknown) => void) | null;
};

export type WsConstructor = new (url: string) => WsSocket;

export interface ConnectWsOptions {
  url?: string;
  onAuthLost?: () => void;
  onFatal?: (code: number, reason: string) => void;
  isSignedOut?: () => Promise<boolean>;
}

type ConnectWS = ((opts?: ConnectWsOptions) => void) & {
  _p?: ReturnType<typeof setInterval>;
};

let wsCtor: WsConstructor | undefined;
let activeSocket: V2Socket | null = null;
let activeBridge: V2Bridge | null = null;
let hasConnected = false;
let removeWakeListeners: (() => void) | null = null;

export function setWebSocketImpl(ctor: WsConstructor | undefined): void {
  wsCtor = ctor;
}

export function getV2Socket(): V2Socket | null {
  return activeSocket;
}

export function getV2Bridge(): V2Bridge | null {
  return activeBridge;
}

function pageLocation(): { protocol: string; host: string } {
  if (typeof location !== "undefined") return location;
  return { protocol: "http:", host: "127.0.0.1:8760" };
}

export function wsUrl(
  loc: { protocol: string; host: string } = pageLocation(),
): string {
  return defaultV2WsUrl(loc);
}

function conn(on: boolean): void {
  try {
    const d = document.querySelector("#conn-dot");
    if (d) d.className = "dot " + (on ? "on" : "off");
  } catch {
    /* unit tests have no document */
  }
}

function triggerSessionRefetch(sessionId: string): void {
  const host = globalThis as Record<string, unknown>;
  const recover = host.recoverConversation;
  if (typeof recover === "function") {
    void (recover as (sid: string) => unknown)(sessionId);
    return;
  }
  const open = host.openConversation;
  if (typeof open === "function") {
    void (open as (sid: string, pid?: string | null) => unknown)(
      sessionId,
      project.value,
    );
  }
}

/**
 * Subscribe a session on the v2 multiplexed WebSocket starting from `after`
 * (or the highest `seq` already seen for `sessionId`).
 */
export function sub(sessionId: string, after?: number): void {
  if (!sessionId) return;
  const seen = _seqSeen.value;
  const existing = typeof seen[sessionId] === "number" && Number.isFinite(seen[sessionId])
    ? seen[sessionId]
    : 0;
  const cursor =
    after !== undefined && Number.isFinite(after) && after >= 0
      ? Math.max(existing, Math.floor(after))
      : existing;
  if (cursor > existing) {
    seen[sessionId] = cursor;
  }
  if (activeSocket) {
    activeSocket.sub(sessionId, cursor);
    return;
  }
  try {
    const socket = wsSignal.value as WsSocket | null;
    if (socket && socket.readyState === 1 && typeof socket.send === "function") {
      socket.send(
        JSON.stringify({ t: "sub", session_id: sessionId, after: cursor }),
      );
    }
  } catch {
    /* closed / mid-handshake */
  }
}

/** Unsubscribe a session from the v2 multiplexed WebSocket. */
export function unsub(sessionId: string): void {
  if (!sessionId) return;
  if (activeSocket) {
    activeSocket.unsub(sessionId);
    return;
  }
  try {
    const socket = wsSignal.value as WsSocket | null;
    if (socket && socket.readyState === 1 && typeof socket.send === "function") {
      socket.send(JSON.stringify({ t: "unsub", session_id: sessionId }));
    }
  } catch {
    /* closed / mid-handshake */
  }
}

const UNSEQUENCED_TYPES = new Set([
  "replay_begin",
  "replay_end",
  "await_permission",
]);

/**
 * Apply one parsed legacy or bridged WsMessage and record its cursor after
 * dispatch. Used directly by unit tests that inject synthetic frames.
 */
export function handleIncomingMessage(data: unknown): void {
  let m: WsMessage;
  try {
    m = JSON.parse(data as string) as WsMessage;
  } catch {
    return;
  }
  const rid = m && m.root_frame_id;
  const raw = m && m.seq;
  const sq =
    typeof raw === "number" && Number.isFinite(raw) && raw > 0 ? raw : 0;
  if (
    rid &&
    sq &&
    !UNSEQUENCED_TYPES.has(String(m.type)) &&
    sq <= (_seqSeen.value[rid] || 0)
  ) {
    return;
  }
  onEvent(m);
  const seen = _seqSeen.value;
  if (rid && sq > (seen[rid] || 0)) seen[rid] = sq;
}

function ensureWakeListeners(): void {
  if (removeWakeListeners) return;
  const offs: Array<() => void> = [];
  const wake = () => {
    if (typeof navigator !== "undefined" && navigator.onLine === false) return;
    activeSocket?.wake();
  };
  const onVisibility = () => {
    const state =
      typeof document !== "undefined" ? document.visibilityState : undefined;
    if (state === "hidden") return;
    wake();
  };
  const win = typeof window !== "undefined" ? window : null;
  const doc = typeof document !== "undefined" ? document : null;
  if (
    win &&
    typeof win.addEventListener === "function" &&
    typeof win.removeEventListener === "function"
  ) {
    win.addEventListener("online", wake);
    win.addEventListener("pageshow", wake);
    offs.push(() => {
      win.removeEventListener("online", wake);
      win.removeEventListener("pageshow", wake);
    });
  }
  if (
    doc &&
    typeof doc.addEventListener === "function" &&
    typeof doc.removeEventListener === "function"
  ) {
    doc.addEventListener("visibilitychange", onVisibility);
    offs.push(() => doc.removeEventListener("visibilitychange", onVisibility));
  }
  removeWakeListeners = offs.length
    ? () => offs.forEach((off) => off())
    : () => {};
}

export const connectWS: ConnectWS = (opts: ConnectWsOptions = {}) => {
  if (activeSocket) {
    activeSocket.stop();
    activeSocket = null;
  }
  activeBridge?.reset();
  ensureWakeListeners();

  const bridge = createV2Bridge({
    dispatch: onEvent,
    commitLive: (sid, stream) => activeSocket?.commitLive(sid, stream),
    onRefetchSession: (sid) => triggerSessionRefetch(sid),
  });
  activeBridge = bridge;

  const customCtor = wsCtor;
  const socket = new V2Socket({
    url: opts.url ?? wsUrl(),
    wsFactory: customCtor
      ? (url: string) => new customCtor(url) as unknown as V2WsLike
      : undefined,
    isSignedOut: opts.isSignedOut,
    onWelcome: (frame) => {
      const reconnected = hasConnected;
      hasConnected = true;
      _streamEpoch.value = frame.boot_id;
      if (currentId.value && socket.getCursor(currentId.value) === undefined) {
        socket.sub(currentId.value, _seqSeen.value[currentId.value] || 0);
      }
      if (reconnected && currentId.value) {
        scheduleLoadArtifacts();
      }
    },
    onBootChange: (nextBootId) => {
      _streamEpoch.value = nextBootId;
      bridge.reset();
      if (currentId.value) {
        scheduleLoadArtifacts();
      }
    },
    onConnectionChange: (connected) => {
      conn(connected);
    },
    onItem: (item, frame) => {
      bridge.handleItem(item);
      const seen = _seqSeen.value;
      if (
        frame.session_id &&
        typeof frame.seq === "number" &&
        Number.isFinite(frame.seq) &&
        frame.seq > (seen[frame.session_id] || 0)
      ) {
        seen[frame.session_id] = frame.seq;
      }
    },
    onLive: (update) => {
      bridge.handleLive(update);
    },
    onState: (state) => {
      bridge.handleState(state);
    },
    onAuthLost: () => {
      conn(false);
      opts.onAuthLost?.();
    },
    onFatal: (code, reason) => {
      conn(false);
      opts.onFatal?.(code, reason);
    },
  });

  activeSocket = socket;
  wsSignal.value = socket;
  if (currentId.value) {
    socket.sub(currentId.value, _seqSeen.value[currentId.value] || 0);
  }
  socket.start();
};

export function disconnectWS(): void {
  if (activeSocket) {
    activeSocket.stop();
    activeSocket = null;
  }
  if (activeBridge) {
    activeBridge.reset();
    activeBridge = null;
  }
  wsSignal.value = null;
  hasConnected = false;
  if (removeWakeListeners) {
    removeWakeListeners();
    removeWakeListeners = null;
  }
}

export function clearWsPing(): void {
  clearInterval(connectWS._p);
  connectWS._p = undefined;
  disconnectWS();
}
