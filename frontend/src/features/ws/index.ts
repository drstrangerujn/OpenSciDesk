import type { WindowExportsTarget } from "../../compat/window-exports";
import { connectWS, type ConnectWsOptions } from "./connect";
import { registerBuiltinHandlers } from "./handlers";
import { onEvent } from "./registry";

export type { WsHandler, WsMessage } from "./types";
export { eventFrameId, isStaleTurnEvent, mine, tryLane } from "./guards";
export {
  onEvent,
  registerWsHandler,
  hasWsHandler,
  resetWsHandlers,
} from "./registry";
export {
  WS_PING_MS,
  WS_PONG_TIMEOUT_MS,
  WS_RECONNECT_MS,
  clearWsPing,
  connectWS,
  disconnectWS,
  getV2Bridge,
  getV2Socket,
  handleIncomingMessage,
  setWebSocketImpl,
  sub,
  unsub,
  wsUrl,
} from "./connect";
export type { ConnectWsOptions, WsConstructor, WsSocket } from "./connect";
export {
  V2Socket,
  V2_WS_CLOSE_BAD_FRAME,
  V2_WS_CLOSE_FORBIDDEN_ORIGIN,
  V2_WS_CLOSE_TIMEOUT,
  V2_WS_CLOSE_UNAUTHORIZED,
  applyLive,
  defaultV2WsUrl,
} from "./v2Socket";
export type {
  V2LiveUpdate,
  V2SocketOptions,
  V2WsCloseEvent,
  V2WsFactory,
  V2WsLike,
} from "./v2Socket";
export {
  createV2Bridge,
  mapV2ItemToEvents,
  mapV2LiveToEvents,
  mapV2StateToEvents,
} from "./v2Bridge";
export type {
  MapV2ItemOptions,
  V2Bridge,
  V2BridgeCommit,
  V2BridgeDeps,
  V2BridgeItemResult,
} from "./v2Bridge";
export {
  LOAD_ARTIFACTS_DEBOUNCE_MS,
  LOAD_SESSIONS_DEBOUNCE_MS,
  clearWsDebouncers,
  patchSessionFromFrameUpdate,
  registerBuiltinHandlers,
  scheduleLoadArtifacts,
  scheduleLoadSessions,
  setArtifactCreatedSideEffects,
  setFrameUpdateTurnHandler,
  setLoadArtifactsImpl,
  setLoadSessionsImpl,
  upsertArtifactFromEvent,
} from "./handlers";

/**
 * Register the WS-owned handlers and export `onEvent` onto `target`
 * (browser `window`, or a Vitest object). Does not open a socket — call
 * `connectWS` from the boot path after `ensureSession()` succeeds.
 */
export function installWs(
  target: WindowExportsTarget = globalThis as unknown as WindowExportsTarget,
): void {
  registerBuiltinHandlers();
  target.onEvent = onEvent;
}

/** Boot the v2 WebSocket + V2Bridge after session authentication is ready. */
export function bootWs(
  target: WindowExportsTarget = globalThis as unknown as WindowExportsTarget,
  opts: ConnectWsOptions = {},
): void {
  installWs(target);
  if (typeof WebSocket === "function" && import.meta.env.MODE !== "test") {
    connectWS(opts);
  }
}
