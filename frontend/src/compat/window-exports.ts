import { contractStub } from "./stub";
export { contractStub, isContractStub, isReady } from "./stub";

import { createSProxy } from "../stores/registry";

/**
 * Retained bare window globals for v1.0 cutover, sorted by name.
 * Legacy timeline, delegation, admission, and execution-inspector globals
 * were removed per O20b §2.6.
 */
export const CONTRACT_GLOBAL_NAMES = [
  "S",
  "annotationStatus",
  "buildStepCard",
  "custTab",
  "fetchAllMessages",
  "fetchOlderMessages",
  "fetchRecentMessages",
  "highlightTraceback",
  "loadAnnotations",
  "notebookExportLink",
  "onEvent",
  "openAnnotations",
  "openConversation",
  "openCust",
  "openKetcher",
  "openPinPop",
  "openViewer",
  "parseTable",
  "renderAttachmentProblems",
  "renderComposerRefChips",
  "renderMd",
  "renderMessageRefChips",
  "renderPins",
  "renderRefProblems",
  "renderSheet",
  "searchResultHttpUrl",
  "send",
  "setActiveTab",
  "t",
] as const;

export type ContractGlobalName = (typeof CONTRACT_GLOBAL_NAMES)[number];

export type WindowExportsTarget = Record<string, unknown>;

/**
 * Install the window export surface onto `target` (browser `window`,
 * or a fresh object in Vitest). Always writes `S`. Function names are filled
 * only when missing so a lane that already assigned a real implementation is kept.
 */
export function installWindowExports(
  target: WindowExportsTarget = globalThis as unknown as WindowExportsTarget,
): WindowExportsTarget {
  target.S = createSProxy();
  for (const name of CONTRACT_GLOBAL_NAMES) {
    if (name === "S") continue;
    if (target[name] == null) target[name] = contractStub(name);
  }
  return target;
}

const browserWindow = (globalThis as unknown as { window?: WindowExportsTarget }).window;
if (browserWindow) installWindowExports(browserWindow);

// === lane additions ===
// Later lanes may append one window export assignment per line below.
// Do not edit anything above this marker.
// F-06: window.onEvent is assigned by bootWs() in features/ws (imported from main.tsx).
// F-07: window.t / window.tOptional are assigned by the i18n module.
// F-10: window.openConversation / down assigned by features/messages.
// F-13: fetchAllMessages / fetchOlderMessages / fetchRecentMessages /
//   renderMessageRefChips / renderComposerRefChips / hint assigned by
//   features/sessions.
// F-14: window.highlightTraceback / window.notebookExportLink are assigned by features/notebook.
// F-17: window.parseTable / window.renderSheet are assigned by bootArtifacts() in features/artifacts.
// F-19: window.openCust / window.custTab are assigned by bootCustomize() in features/customize.
// F-20: window.openModalEl / closeModalEl / trapModalKeydown / openPalette /
// closePalette / applyLayout / setLayout / uploadFiles / micDictate
// are assigned by bootChrome() in features/chrome.
// F-12: window.ac / edacTeardown / bindEditorAutocomplete are assigned by features/autocomplete.
// F-11: window.send / buildStepCard / renderAttachmentProblems /
//   renderRefProblems / searchResultHttpUrl are assigned by features/send.
// Provenance: window.showProvenance / renderProvenanceInto / renderNotebook
//   are assigned by bootProvenance() in features/artifacts/provenance.
// M-01: first-run wizard is mounted by bootOnboarding() in features/onboarding.
// F-18: window.molecule / renderAnnotatableImage / annotationStatus /
//   openAnnotations / loadAnnotations / renderPins / openPinPop /
//   openKetcher / renderLocatorComments assigned by bootIslands() in islands.
