/**
 * Thin compatibility entrypoint kept for `features/osd/ReviewStyleTab.tsx`.
 * Opens the lean v1 Auto Mode panel inside the shared `#modal` dialog instead
 * of querying the removed legacy auto-audits route.
 */
import { h, render } from "preact";
import { currentId } from "../../stores/session";
import { _modalMode } from "../../stores/ui";
import { closeModalEl, openModalEl } from "../chrome/modal";
import { $ } from "../sessions/dom";
import { autoModeT } from "./copy";
import { AutoModePanel } from "./panel";
import { autoPanelVisible, refreshAutoMode } from "./store";

const MODE_PREFIX = "auto-mode:";

export function autoModeAuditsOpen(sessionId?: string): boolean {
  if (!autoPanelVisible.value) return false;
  const mode = _modalMode.value;
  if (typeof mode !== "string" || !mode.startsWith(MODE_PREFIX)) return false;
  if (sessionId !== undefined && mode !== MODE_PREFIX + sessionId) {
    return false;
  }
  const box = $("#modal");
  return !!box && !box.classList.contains("hidden");
}

export function closeAutoModeAudits(): void {
  autoPanelVisible.value = false;
  const body = $("#modal-body");
  if (body) render(null, body);
  closeModalEl($("#modal"));
}

export async function openAutoModeAudits(sessionId?: string): Promise<void> {
  const sid = sessionId ?? currentId.value;
  if (!sid) return;
  _modalMode.value = MODE_PREFIX + sid;
  autoPanelVisible.value = true;
  const title = $("#modal-title");
  if (title) title.textContent = autoModeT("autoMode.title");
  const download = $("#modal-download");
  if (download) download.style.display = "none";
  const body = $("#modal-body");
  if (!body) return;
  render(
    h(AutoModePanel, {
      sessionId: sid,
      onClose: closeAutoModeAudits,
    }),
    body,
  );
  openModalEl($("#modal"));
  await refreshAutoMode(sid);
}
