/**
 * Ketcher iframe. Port of app.js:8913-8920 and 10834.
 *
 * `/ketcher` is a first-party document served with embeddable_security_headers
 * (`frame-ancestors 'self'`). The iframe must not carry a sandbox attribute.
 */

import { beginPreviewRead, fetchArtifactText } from "../features/artifacts/api";
import { artifactMetadataTarget, artUrl } from "../features/artifacts/cache";
import { openModalEl } from "../features/chrome/modal";
import type { ArtifactRow } from "../features/artifacts/types";
import { $, el } from "./dom";
import { applyKetcherFrame } from "./frames";
import { translate } from "./host";

/** app.js:10834 + workbench path 8918 (`?artifact_id=` when an artifact is open). */
export function openKetcher(a?: ArtifactRow | null, record?: number): void {
  if (typeof document === "undefined") return;
  const title = $("#modal-title");
  if (title) title.textContent = translate("ketcher.modalTitle");
  const dl = $("#modal-download");
  if (dl) dl.style.display = "none";
  const body = $("#modal-body");
  if (!body) return;
  const signal = beginPreviewRead(body);
  body.replaceChildren();
  const frame = el("iframe");
  const target = a ? artifactMetadataTarget(a) : null;
  const snapshot = target && (target.version_id || record != null) ? target : null;
  // The legacy host interprets artifact_id as permission to load and save the head.
  // Seed the editor separately when editing a snapshot or an individual SDF record.
  applyKetcherFrame(frame, snapshot ? null : a?.id);
  if (snapshot) {
    const query = new URLSearchParams({ source_artifact_id: snapshot.id });
    if (snapshot.version_id) query.set("version_id", snapshot.version_id);
    if (snapshot.checksum) query.set("checksum", snapshot.checksum);
    if (record != null) query.set("record", String(record));
    frame.src = '/ketcher?' + query;
    const note = el("div", "renderer-note", "编辑副本 · 下载修订后的 MOL");
    const exportMol = el("button", "outline-btn small", "下载 MOL");
    exportMol.disabled = true;
    body.appendChild(note);
    body.appendChild(exportMol);
    const editor = () => {
      const inner = frame.contentDocument?.querySelector<HTMLIFrameElement>("#ketcher-frame");
      return (inner?.contentWindow as (Window & { ketcher?: {
        setMolecule: (source: string) => Promise<void>;
        getMolfile: () => Promise<string>;
      } }) | null)?.ketcher;
    };
    void fetchArtifactText(artUrl(snapshot), { signal }).then(async (text) => {
      const source = text.split(/^\s*\$\$\$\$[ \t]*$/m)[record ?? 0]?.trimEnd();
      if (!source?.trim()) throw new Error("没有该结构记录");
      for (let attempt = 0; attempt < 100 && !signal.aborted && frame.isConnected; attempt++) {
        const instance = editor();
        if (instance?.setMolecule) {
          await instance.setMolecule(source);
          if (signal.aborted) return;
          exportMol.disabled = false;
          exportMol.onclick = async () => {
            try {
              const mol = await instance.getMolfile();
              const href = URL.createObjectURL(new Blob([mol], { type: "chemical/x-mdl-molfile" }));
              const link = el("a");
              link.href = href;
              link.download = `${(snapshot.filename || "structure").replace(/\.[^.]+$/, "")}.edited.mol`;
              link.click();
              setTimeout(() => URL.revokeObjectURL(href), 1000);
            } catch (error) {
              if (!signal.aborted) note.textContent = String(error);
            }
          };
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, 150));
      }
      if (!signal.aborted) throw new Error("Ketcher 未就绪");
    }).catch((error: unknown) => {
      if (!signal.aborted) note.textContent = String(error);
    });
  }
  body.appendChild(frame);
  openModalEl($("#modal"));
}
