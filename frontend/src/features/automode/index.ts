import "./automode.css";
import { installAutoModeHints } from "./hints";

export * from "./types";
export * from "./api";
export * from "./store";
export { AutoModePanel, type AutoModePanelProps } from "./panel";
export { autoModeT, autoModeCopyKeys } from "./copy";
export {
  autoModeHint,
  registerAutoModeHandlers,
  installAutoModeHints,
  scheduleAutoModeStatusRefresh,
  watchAutoModeLifecycle,
  resetAutoModeHints,
  AUTO_MODE_HINT_TYPES,
} from "./hints";
export {
  openAutoModeAudits,
  closeAutoModeAudits,
  autoModeAuditsOpen,
} from "./audits";

/** Boot Auto Mode WebSocket refresh hints and lifecycle watchers. */
export function installAutoMode(): void {
  installAutoModeHints();
}
