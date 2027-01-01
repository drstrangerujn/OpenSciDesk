/**
 * Auto Mode WebSocket event hints routed to lean `/v2/sessions/{sid}/auto` reads.
 *
 * `features/send/handlers.ts` calls `autoModeHint(m)` on `candidate_ready` and
 * `auto_run_terminal`; this module registers the remaining five event types.
 * Every hint only schedules a debounced GET — no event fields are written directly.
 */

import { effect, untracked } from "@preact/signals";
import { _openGen, currentId } from "../../stores/session";
import { ws as wsSignal } from "../../stores/stream";
import { mine } from "../ws/guards";
import { registerWsHandler } from "../ws/registry";
import type { WsMessage } from "../ws/types";
import { autoPanelVisible, refreshAutoMode, syncAutoModeContext } from "./store";
import { CANONICAL_AUTO_EVENTS } from "./types";

export const AUTO_MODE_HINT_TYPES = [
  "auto_run_started",
  "auto_audit_started",
  "auto_audit_completed",
  "repair_started",
  "repair_completed",
] as const;

const STATUS_DEBOUNCE_MS = 50;

let statusTimer: ReturnType<typeof setTimeout> | null = null;
let installed = false;
let disposers: Array<() => void> = [];
let watchedSocket: unknown = null;

export function scheduleAutoModeStatusRefresh(): void {
  if (statusTimer !== null) clearTimeout(statusTimer);
  statusTimer = setTimeout(() => {
    statusTimer = null;
    if (autoPanelVisible.value && currentId.value) {
      void refreshAutoMode(currentId.value);
    }
  }, STATUS_DEBOUNCE_MS);
}

/** Never throws: send handlers call this inside `finally` / guard paths. */
export function autoModeHint(m: WsMessage | null | undefined): void {
  try {
    if (!m || typeof m.type !== "string" || !CANONICAL_AUTO_EVENTS.has(m.type)) {
      return;
    }
    if (!mine(m.root_frame_id)) return;
    scheduleAutoModeStatusRefresh();
  } catch {
    /* A lost hint is recovered by the next GET. */
  }
}

export function registerAutoModeHandlers(): void {
  if (installed) return;
  for (const type of AUTO_MODE_HINT_TYPES) {
    registerWsHandler(type, autoModeHint);
  }
  installed = true;
}

function onSocketOpen(): void {
  scheduleAutoModeStatusRefresh();
}

export function watchAutoModeLifecycle(): () => void {
  const stopContext = effect(() => {
    void currentId.value;
    void _openGen.value;
    untracked(() => {
      if (!syncAutoModeContext()) return;
      if (autoPanelVisible.value && currentId.value) {
        void refreshAutoMode(currentId.value);
      }
    });
  });
  const stopSocket = effect(() => {
    const socket = wsSignal.value as {
      addEventListener?: (type: string, fn: () => void) => void;
    } | null;
    untracked(() => {
      if (!socket || socket === watchedSocket) return;
      const reconnect = watchedSocket !== null;
      watchedSocket = socket;
      if (!reconnect || typeof socket.addEventListener !== "function") return;
      socket.addEventListener("open", onSocketOpen);
    });
  });
  return () => {
    stopContext();
    stopSocket();
  };
}

export function installAutoModeHints(): void {
  registerAutoModeHandlers();
  if (!disposers.length) {
    disposers = [watchAutoModeLifecycle()];
  }
}

export function resetAutoModeHints(): void {
  if (statusTimer !== null) clearTimeout(statusTimer);
  statusTimer = null;
  for (const dispose of disposers) dispose();
  disposers = [];
  installed = false;
  watchedSocket = null;
}
