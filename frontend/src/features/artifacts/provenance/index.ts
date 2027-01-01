import { isReady } from "../../../compat/stub";
import { setShowProvenance } from "../../notebook/cells";
import { renderNotebook } from "../../notebook/Notebook";
import { setNotebookRenderImpl } from "../../notebook/scroll";
import {
  decorateViewerWithProvenance,
  renderProvenanceInto,
  showProvenance,
} from "./provenance";

export {
  asLineage,
  captureInRootNotebook,
  emptyLineage,
  envPackageCount,
  envPythonChip,
  envSnapshotHonesty,
  lineageCaptures,
  lineageCell,
  lineageCellInputs,
  lineageMappedInputs,
  lineageReviewModel,
} from "./lineage";
export {
  decorateViewerWithProvenance,
  loadLineage,
  renderProvenanceInto,
  renderProvReview,
  showProvenance,
} from "./provenance";
export { validateEnvironment, validateLineage } from "./validation";
export { provenanceT } from "./copy";
export type {
  EnvHonesty,
  EnvSnapshot,
  LineageCapture,
  LineagePayload,
  LineageReviewModel,
} from "./types";

type Target = Record<string, unknown>;

function hostTarget(target?: Target): Target | null {
  if (target) return target;
  const w = (globalThis as unknown as { window?: Target }).window;
  return w || null;
}

function wrapAfter(host: Target, name: string, after: () => void): void {
  const orig = host[name];
  if (!isReady(orig)) return;
  if ((orig as { __provWrapped?: boolean }).__provWrapped) return;
  const wrapped = (...args: unknown[]) => {
    const result = (orig as (...a: unknown[]) => unknown)(...args);
    after();
    return result;
  };
  Object.defineProperty(wrapped, "__provWrapped", { value: true });
  host[name] = wrapped;
}

export function installProvenance(target?: Target): void {
  const host = hostTarget(target);
  if (host) {
    host.showProvenance = showProvenance;
    host.renderProvenanceInto = renderProvenanceInto;
    host.renderNotebook = renderNotebook;
    wrapAfter(host, "renderViewer", decorateViewerWithProvenance);
    wrapAfter(host, "setActiveTab", decorateViewerWithProvenance);
    wrapAfter(host, "openViewer", decorateViewerWithProvenance);
  }
  setShowProvenance(showProvenance);
  setNotebookRenderImpl(renderNotebook);
}

export function bootProvenance(target?: Target): void {
  installProvenance(target);
}
