/**
 * Dock Viewer chrome, artifact editor, and version history.
 * Port of app.js:9430-9609 plus retrievalSourcePanel 13105-13124.
 *
 * M-03 deep-link copy + stale-version banner from F-17 are kept.
 */

import { _artBust, _editing, dockArtifact } from "../stores/artifacts";
import { currentId } from "../stores/session";
import { _modalMode, activeTab, openTabs, provMode } from "../stores/ui";
import { abortPreviewReads, api, apiErrorText, beginPreviewRead, bytes } from "../features/artifacts/api";
import { artifactMetadataTarget, artifactMetadataUrl, artifactTabKey, artUrl, syncArtifactVersion } from "../features/artifacts/cache";
import { validateArtifactVersions } from "../features/artifacts/validation";
import { validateLineage } from "../features/artifacts/provenance/validation";
import { filesT } from "../features/artifacts/copy";
import { artifactDeepLinkHref, versionResolveMessage } from "../features/artifacts/deeplink";
import { loadArtifacts } from "../features/artifacts/load";
import { renderHtmlPreview } from "../features/artifacts/preview";
import { mountArtifactPreview, renderArtifactBody } from "../features/artifacts/renderers";
import { compatibilityRendererDescriptor } from "../features/artifacts/catalog";
import {
  PRIMARY_PANE,
  SPLIT_PANE,
  applyViewerPending,
  artifactViewerTarget,
  destroyViewerHost,
  dismissViewerPending,
  domCapablePane,
  getViewerHost,
  setViewerFollowMode,
  setViewerPaneDirty,
  subscribeViewerHost,
  toggleViewerFollowMode,
  viewerSnapshot,
  type FollowMode,
  type ViewerSnapshot,
} from "../features/artifacts/viewer-session";
import type { RendererInstance } from "../features/artifacts/viewer-core/viewer_host.mjs";
import { openArtifactAside } from "./locator";
import { updateAnnotatableImage } from "./annot";
import { scienceSourceStatus } from "../features/artifacts/science-results";
import { publicText } from "../features/scrub/scrub";
import { viewerVersionState } from "../features/artifacts/state";
import type { ArtifactRow } from "../features/artifacts/types";
import { closeTab, OPEN_RICH_DOC_EVENT, openViewer, renderLocalPreviewBody } from "../features/artifacts/ui";
import { detachArtifactEditor, renderArtifactEditor } from "../features/artifacts/editor-view";
import {
  decorateViewerWithProvenance,
  renderProvenanceInto,
} from "../features/artifacts/provenance";
import { edacTeardown } from "../features/autocomplete/editor";
import { copyFailedText, copyText } from "../features/chrome/clipboard";
import { openModalEl } from "../features/chrome/modal";
import { hint, openMenu, type MenuItem } from "../features/sessions/chrome";
import { ago } from "../features/sessions/dom";
import { LANG } from "../i18n/runtime";
import { $, el, ghostIconBtn, icon } from "./dom";
import { callWindow, translate } from "./host";
import { molTeardown } from "./mol";
import "../styles/canvas-tools.css";

type DiffPanel = HTMLElement & { _diffRequest?: number };

type VersionRow = {
  version_id: string;
  ordinal?: number;
  is_latest?: boolean;
  size_bytes?: number;
  created_at?: string;
  retrieval_source?: Record<string, unknown>;
};

const RETRIEVAL_FIELD_ORDER = [
  "database",
  "source",
  "retrieved_at",
  "request_url",
  "query",
  "normalization_version",
  "response_sha256",
  "record_count",
];

export function retrievalSourcePanel(src: Record<string, unknown>): HTMLElement {
  const box = el("div", "ver-src");
  box.appendChild(el("div", "ver-src-head", translate("versions.retrievalSource")));
  // A withheld digest says so instead of rendering marker text a reader cannot
  // interpret; conflicts and normalized legacy aliases are named explicitly
  // rather than silently resolved.
  // F13/S1: `scienceSourceStatus` reads the projection's `alias_conflicts`
  // (sorted canonical field names) and its earlier spellings.
  const status = scienceSourceStatus(src);
  const conflicts = status.conflicts;
  RETRIEVAL_FIELD_ORDER.forEach((field) => {
    if (field === "response_sha256") {
      // Say which digest this is: the retrieval response recorded in the
      // source, not the Artifact file's own checksum. For a dataset source the
      // digest is of the metadata response, which has its own longer label.
      const label = src.dataset
        ? filesT("versions.datasetMetadataFingerprint")
        : filesT("science.field.responseSha256");
      if (status.digestHidden) {
        const row = el("div", "ver-src-row");
        row.appendChild(el("span", "ver-src-k", label));
        row.appendChild(el("span", "ver-src-v", filesT("science.responseHidden")));
        box.appendChild(row);
        box.appendChild(el("div", "ver-src-note", filesT("science.responseHiddenNote")));
        return;
      }
      if (!status.digest) return;
      const row = el("div", "ver-src-row");
      row.appendChild(el("span", "ver-src-k", label));
      row.appendChild(el("span", "ver-src-v", status.digest));
      box.appendChild(row);
      return;
    }
    if (src[field] === undefined || src[field] === null || src[field] === "") return;
    const row = el("div", "ver-src-row");
    row.appendChild(el("span", "ver-src-k", field));
    const value = typeof src[field] === "string" ? publicText(src[field], 2000) : String(src[field]);
    row.appendChild(el("span", "ver-src-v", value));
    box.appendChild(row);
  });
  if (status.aliases.length) {
    box.appendChild(el("div", "ver-src-note", filesT("science.aliasNote", status.aliases.join(", "))));
  }
  if (conflicts.length) {
    box.appendChild(el("div", "ver-src-note", filesT("science.conflictNote", conflicts.join(", "))));
  }
  if (src.dataset && typeof src.dataset === "object" && !Array.isArray(src.dataset)) {
    const dataset = src.dataset as Record<string, unknown>;
    const section = el("div", "ver-src-dataset");
    section.appendChild(el("div", "ver-src-head", filesT("versions.datasetSource")));
    section.appendChild(el("div", "ver-src-note", filesT("versions.datasetRecordedNote")));
    const fields: Array<[string, string]> = [
      ["title", filesT("versions.datasetTitle")],
      ["record_id", filesT("versions.datasetRecord")],
      ["record_doi", filesT("versions.datasetRecordDoi")],
      ["concept_doi", filesT("versions.datasetConceptDoi")],
      ["version", filesT("versions.datasetVersion")],
      ["record_url", filesT("versions.datasetRecordUrl")],
      ["file_key", filesT("versions.datasetFile")],
      ["declared_license", filesT("versions.datasetLicense")],
      ["access_right", filesT("versions.datasetAccess")],
      ["declared_size_bytes", filesT("versions.datasetDeclaredSize")],
      ["declared_checksum", filesT("versions.datasetDeclaredChecksum")],
      ["downloaded_bytes", filesT("versions.datasetRecordedSize")],
      ["local_sha256", filesT("versions.datasetRecordedHash")],
      ["file_verification", filesT("versions.datasetRecordedCheck")],
    ];
    fields.forEach(([field, label]) => {
      if (!(field in dataset)) return;
      const value = dataset[field];
      if (value !== null && typeof value !== "string" && typeof value !== "number") return;
      if (typeof value === "number" && !Number.isFinite(value)) return;
      const row = el("div", "ver-src-row");
      row.appendChild(el("span", "ver-src-k", label));
      const rendered = value === null || value === ""
        ? filesT(field === "file_verification"
          ? "versions.datasetVerificationUnknown"
          : "versions.datasetUnknown")
        : field === "file_verification" && value === "size_and_source_checksum_verified"
          ? filesT("versions.datasetChecksMatched")
          : field === "file_verification" && value === "not_downloaded"
            ? filesT("versions.datasetNotDownloaded")
          : field === "file_key" && typeof value === "string" && value !== value.trim()
            ? JSON.stringify(value)
            : String(value);
      let valueNode: HTMLElement = el("span", "ver-src-v", rendered);
      if (field === "record_url" && typeof value === "string" &&
          !(Array.isArray(dataset.truncated_fields) && dataset.truncated_fields.includes(field)) &&
          !(Array.isArray(dataset.redacted_fields) && dataset.redacted_fields.includes(field))) {
        try {
          const url = new URL(value);
          if (["https:", "http:"].includes(url.protocol) && !url.username && !url.password) {
            const link = el("a", "ver-src-v", rendered) as HTMLAnchorElement;
            link.href = url.href;
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            valueNode = link;
          }
        } catch { /* Keep an invalid recorded URL as text. */ }
      }
      row.appendChild(valueNode);
      section.appendChild(row);
    });
    if (Array.isArray(dataset.truncated_fields) && dataset.truncated_fields.length) {
      // Name a clipped field by the label its row carries, not its wire key.
      const labels = new Map(fields);
      const clipped = dataset.truncated_fields.map((field) => labels.get(String(field)) ?? String(field));
      section.appendChild(el("div", "ver-src-note", translate("versions.retrievalTruncated", clipped.join(", "))));
    }
    if (typeof dataset.undisclosed_field_count === "number" && dataset.undisclosed_field_count > 0)
      section.appendChild(el("div", "ver-src-note", translate("versions.retrievalWithheld", dataset.undisclosed_field_count)));
    box.appendChild(section);
  }
  if (Array.isArray(src.truncated_fields) && src.truncated_fields.length) {
    box.appendChild(
      el(
        "div",
        "ver-src-note",
        translate("versions.retrievalTruncated", (src.truncated_fields as unknown[]).join(", ")),
      ),
    );
  }
  if (src.undisclosed_field_count) {
    box.appendChild(
      el("div", "ver-src-note", translate("versions.retrievalWithheld", src.undisclosed_field_count)),
    );
  }
  return box;
}

/** app.js:9458-9461 */
export function isTextEditable(a: ArtifactRow | null | undefined): boolean {
  if (!a) return false;
  const nm = (a.filename || "").toLowerCase();
  const ct = a.content_type || "";
  if (ct.startsWith("image/") || /\.(png|jpe?g|gif|webp|svg|pdb|cif|mol|mol2|sdf|xyz|pdf)$/i.test(nm))
    return false;
  return (
    /\.(md|markdown|txt|log|csv|tsv|json|py|js|ts|fasta|fa|nwk|treefile|xml|ya?ml|sh|r|tex|html?|css)$/i.test(
      nm,
    ) ||
    ct.startsWith("text/") ||
    /json|csv|xml|javascript/.test(ct)
  );
}

/** app.js:9430-9435 */
export function openArtifact(a: ArtifactRow): void {
  if (typeof document === "undefined") return;
  const title = $("#modal-title");
  if (title) title.textContent = a.filename || translate("modal.title.preview");
  const dl = $("#modal-download") as HTMLAnchorElement | null;
  if (dl) {
    dl.style.display = "";
    dl.href = artUrl(a);
    dl.setAttribute("download", a.filename || "artifact");
  }
  const body = $("#modal-body");
  if (body) renderArtifactBody(body, a);
  openModalEl($("#modal"));
}

/**
 * Copy the Viewer deep link. A refused write puts the link in the status
 * line to copy by hand, instead of claiming a copy nobody made.
 */
async function copyDeepLink(a: ArtifactRow): Promise<boolean> {
  const href = artifactDeepLinkHref(a.id, a._exactVersion ? a.version_id : null);
  if (await copyText(href)) return true;
  hint(copyFailedText() + " " + href, true);
  return false;
}

export function editArtifact(a: ArtifactRow): void {
  if (a._exactVersion || !isTextEditable(a)) return;
  _editing.value = a.id;
  renderViewer();
}

async function renameArtifact(a: ArtifactRow): Promise<void> {
  const name =
    typeof prompt === "function" ? prompt(translate("artifact.rename.prompt"), a.filename || "") : null;
  if (!name || name === a.filename) return;
  try {
    await api(`/artifacts/${encodeURIComponent(a.id)}/rename`, { method: "PATCH", body: JSON.stringify({ filename: name }) });
    a.filename = name;
    if (currentId.value) void loadArtifacts(currentId.value);
    renderViewer();
    hint(translate("artifact.renamed"));
  } catch (e) {
    hint(translate("toast.renameFailed", apiErrorText(e)), true);
  }
}

async function deleteArtifact(a: ArtifactRow): Promise<void> {
  const ok = typeof confirm === "function" ? confirm(translate("artifact.delete.confirm")) : false;
  if (!ok) return;
  try {
    await api(`/artifacts/${encodeURIComponent(a.id)}`, { method: "DELETE" });
    closeTab(artifactTabKey(a));
    if (currentId.value) void loadArtifacts(currentId.value);
    hint(translate("artifact.deleted", a.filename || ""));
  } catch (e) {
    hint(translate("toast.deleteFailed", apiErrorText(e)), true);
  }
}

async function setArtPriority(a: ArtifactRow, p: number, closeAfter?: boolean): Promise<void> {
  try {
    await api(`/artifacts/${encodeURIComponent(a.id)}/priority`, { method: "POST", body: JSON.stringify({ priority: p }) });
    a.priority = p;
    hint(p > 0 ? translate("artifact.starred") : p < 0 ? translate("artifact.hidden") : translate("artifact.unstarred"));
    if (currentId.value) void loadArtifacts(currentId.value);
    if (closeAfter && dockArtifact.value === a) closeTab(artifactTabKey(a));
  } catch (e) {
    hint(translate("artifact.priority.err", apiErrorText(e)), true);
  }
}

async function exportMetadata(a: ArtifactRow): Promise<void> {
  try {
    const target = artifactMetadataTarget({ ...a });
    const [versions, lineage] = await Promise.all([
      api(`/artifacts/${encodeURIComponent(target.id)}/versions`).then((value) => validateArtifactVersions(value, target.id)),
      api(artifactMetadataUrl(target, "lineage")).then((value) => validateLineage(value, target)),
    ]);
    const meta = {
      id: target.id,
      version_id: target._exactVersion ? target.version_id : null,
      filename: target.filename,
      content_type: target.content_type,
      size_bytes: target.size_bytes,
      priority: target.priority || 0,
      versions,
      lineage,
    };
    const blob = new Blob([JSON.stringify(meta, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = (target.filename || "artifact") + ".metadata.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
    hint(translate("artifact.metadataExported"));
  } catch (e) {
    hint(translate("toast.exportFailed", apiErrorText(e)), true);
  }
}

function artifactMenu(anchor: Element, a: ArtifactRow): void {
  const starred = (a.priority || 0) > 0;
  const items: MenuItem[] = [
    { label: translate("menu.versionHistory"), icon: "clock", onClick: () => void showVersions(a) },
    { label: translate("menu.provenance"), icon: "provenance", onClick: () => callWindow("showProvenance", a) },
    { sep: true },
    {
      label: starred ? translate("menu.unstar") : translate("menu.star"),
      icon: "star",
      onClick: () => void setArtPriority(a, starred ? 0 : 1),
    },
    { label: translate("menu.hideFromList"), icon: "eye-off", onClick: () => void setArtPriority(a, -1, true) },
    {
      label: translate("menu.copyLink"),
      icon: "link",
      onClick: () => {
        void copyDeepLink(a).then((ok) => {
          if (ok) hint(translate("artifact.linkCopied"));
        });
      },
    },
    {
      label: translate("common.edit"),
      icon: "pencil",
      onClick: () => {
        if (a._exactVersion) hint(filesT("artifact.editPinned"));
        else if (isTextEditable(a)) editArtifact(a);
        else hint(translate("artifact.notEditable"));
      },
    },
    { label: translate("folder.menu.rename"), icon: "pencil", onClick: () => void renameArtifact(a) },
    { label: translate("menu.exportMetadata"), icon: "file-text", onClick: () => void exportMetadata(a) },
    { sep: true },
    { label: translate("common.delete"), icon: "trash-2", danger: true, onClick: () => void deleteArtifact(a) },
  ];
  openMenu(anchor, items);
}

async function renderArtifactVersionDiff(
  panel: DiffPanel,
  a: ArtifactRow,
  fromVersion: string,
  toVersion: string,
  fromOrdinal: unknown,
  toOrdinal: unknown,
): Promise<void> {
  const request = (panel._diffRequest = (panel._diffRequest || 0) + 1);
  panel.classList.remove("hidden");
  panel.replaceChildren();
  panel.appendChild(el("div", "ver-diff-title", translate("versions.diff.title", fromOrdinal, toOrdinal)));
  const status = el("div", "dock-empty", translate("versions.diff.loading"));
  panel.appendChild(status);
  try {
    const query = `from=${encodeURIComponent(fromVersion)}&to=${encodeURIComponent(toVersion)}`;
    const payload = (await api(`/artifacts/${encodeURIComponent(a.id)}/diff?${query}`)) as {
      diff?: string;
      changed?: boolean;
    };
    if (panel._diffRequest !== request) return;
    status.remove();
    const raw = String((payload && payload.diff) || "");
    if (!raw || (payload && payload.changed === false)) {
      panel.appendChild(el("div", "dock-empty", translate("versions.diff.empty")));
      return;
    }
    const limit = 200000,
      pre = el("pre", "ver-diff-body");
    // The unified diff is untrusted Artifact content. textContent keeps file
    // bytes inert even when they contain HTML/script syntax.
    pre.textContent = raw.slice(0, limit);
    panel.appendChild(pre);
    if (raw.length > limit)
      panel.appendChild(el("div", "ver-diff-note", translate("versions.diff.truncated", limit)));
  } catch (error) {
    if (panel._diffRequest !== request) return;
    status.textContent = translate("versions.diff.err", apiErrorText(error));
    status.classList.add("error");
  }
}

export async function showVersions(a: ArtifactRow): Promise<void> {
  if (typeof document === "undefined") return;
  _modalMode.value = "versions:" + a.id;
  const title = $("#modal-title");
  if (title) title.textContent = translate("versions.modal.title", a.filename || "");
  const dl = $("#modal-download");
  if (dl) dl.style.display = "none";
  const body = $("#modal-body");
  if (!body) return;
  body.replaceChildren();
  // The modal body is shared: another artifact's versions, the fullscreen
  // preview, Ketcher and the project view all clear it and paint their own.
  // A read paints only while a node this view put there is still attached,
  // so A's late list cannot land in B's modal (where "Restore" acts on A).
  let shown: HTMLElement = el("div", "dock-empty", translate("common.loading"));
  body.appendChild(shown);
  openModalEl($("#modal"));
  const render = async (): Promise<void> => {
    const owner = shown;
    let d: { versions?: VersionRow[] } | null = null;
    try {
      d = (await api(`/artifacts/${encodeURIComponent(a.id)}/versions`)) as { versions?: VersionRow[] };
    } catch (e) {
      if (!owner.isConnected) return;
      body.textContent = translate("versions.load.err", (e as { message?: string }).message || String(e));
      return;
    }
    if (!owner.isConnected) return;
    const vs = (d && d.versions) || [];
    body.replaceChildren();
    const wrap = el("div", "ver-list"),
      diffPanel = el("section", "ver-diff hidden") as DiffPanel;
    if (!vs.length) wrap.appendChild(el("div", "dock-empty", translate("versions.empty")));
    vs.forEach((v) => {
      const row = el("div", "ver-row" + (v.is_latest ? " current" : ""));
      const info = el("div", "ver-info");
      const vt = el("div", "ver-title");
      vt.appendChild(el("span", "ver-ord", "v" + v.ordinal));
      if (v.is_latest) vt.appendChild(el("span", "ver-badge", translate("cust.models.activePill")));
      info.appendChild(vt);
      info.appendChild(el("div", "ver-meta", (bytes(v.size_bytes) || "") + " · " + ago(v.created_at)));
      row.appendChild(info);
      const acts = el("div", "ver-acts");
      const view = el("a", "outline-btn small", translate("common.view"));
      view.href = artUrl({ id: a.id, version_id: v.version_id, _exactVersion: true });
      view.target = "_blank";
      acts.appendChild(view);
      const previous = isTextEditable(a)
        ? vs.find((candidate) => Number(candidate.ordinal) === Number(v.ordinal) - 1)
        : null;
      if (previous) {
        const compare = el(
          "button",
          "outline-btn small",
          translate("versions.diff", previous.ordinal, v.ordinal),
        );
        compare.dataset.action = "compare-artifact-versions";
        compare.onclick = () =>
          void renderArtifactVersionDiff(
            diffPanel,
            a,
            previous.version_id,
            v.version_id,
            previous.ordinal,
            v.ordinal,
          );
        acts.appendChild(compare);
      }
      if (!v.is_latest) {
        const rb = el("button", "solid-btn small", translate("versions.restore"));
        rb.onclick = async () => {
          rb.disabled = true;
          rb.textContent = translate("versions.restoring");
          try {
            const restored = (await api(
              `/artifacts/${encodeURIComponent(a.id)}/versions/${encodeURIComponent(v.version_id)}/restore`,
              { method: "POST" },
            )) as { artifact?: ArtifactRow } | null;
            syncArtifactVersion((restored && restored.artifact) || { id: a.id, version_id: v.version_id }, true);
            hint(translate("versions.restored", v.ordinal));
            _artBust.value = { ..._artBust.value, [a.id]: Date.now() };
            if (currentId.value) void loadArtifacts(currentId.value);
            const docked = dockArtifact.value as ArtifactRow | null;
            if (docked && docked.id === a.id) {
              if (provMode.value) callWindow("showProvenance", docked);
              else renderViewer();
            }
            void render();
          } catch (e) {
            rb.disabled = false;
            rb.textContent = translate("versions.restore");
            hint(translate("versions.restore.err", apiErrorText(e)), true);
          }
        };
        acts.appendChild(rb);
      }
      row.appendChild(acts);
      wrap.appendChild(row);
      // Where this version's data came from, when it came from anywhere. The
      // envelope has been recorded on every retrieved version since retrieval
      // provenance existed and read by nothing, so a figure built on a live
      // API fetch looked exactly like one computed from thin air. Read-only,
      // and already allowlisted, bounded and redacted by the server -- the
      // client renders what it is given and derives nothing.
      if (v.retrieval_source) wrap.appendChild(retrievalSourcePanel(v.retrieval_source));
    });
    body.appendChild(wrap);
    body.appendChild(diffPanel);
    shown = wrap;
  };
  void render();
}

let primaryFollowMode: FollowMode = "follow";
let splitOpen = false;
let splitArtifact: ArtifactRow | null = null;
let splitSyncFigures = false;
let primaryUnsub: (() => void) | null = null;
let splitUnsub: (() => void) | null = null;
let compareToggleTrigger: (() => void) | null = null;
let figureSyncDispose: (() => void) | null = null;

function setHidden(node: HTMLElement, baseClass: string, hidden: boolean): void {
  if (node.classList && typeof node.classList.toggle === "function") {
    node.classList.toggle("hidden", hidden);
  } else {
    node.className = hidden ? `${baseClass} hidden` : baseClass;
  }
}

function targetRowFromNormalized(
  target: { artifactId: string; versionId: string | null; checksum: string | null; meta: Record<string, unknown> },
  fallback: ArtifactRow,
): ArtifactRow {
  const base = (target.meta?.artifact as ArtifactRow | undefined) || fallback;
  return {
    ...base,
    id: target.artifactId || base.id,
    ...(target.versionId ? { version_id: target.versionId } : {}),
    ...(target.checksum ? { checksum: target.checksum } : {}),
  };
}

function resolveViewerRenderer(rendererId: string): RendererInstance<HTMLElement> {
  let mountedStage: HTMLElement | null = null;
  let currentFallback: ArtifactRow = { id: "" };
  return {
    id: rendererId,
    mount(stage, target, ctx) {
      mountedStage = stage;
      currentFallback = (target.meta?.artifact as ArtifactRow | undefined) || { id: target.artifactId };
      const resolved = artifactMetadataTarget(targetRowFromNormalized(target, currentFallback));
      ctx.registerCleanup(() => {
        abortPreviewReads(stage);
        molTeardown(stage);
      });
      renderArtifactBody(stage, resolved);
    },
    ...(rendererId === "image" || rendererId === "html-preview"
      ? {
          update(target, ctx) {
            const stage = mountedStage;
            if (!stage || stage.isConnected === false) return;
            const resolved = artifactMetadataTarget(targetRowFromNormalized(target, currentFallback));
            if (rendererId === "image" && stage.querySelector?.(".annot-stage")) {
              updateAnnotatableImage(stage, resolved, artUrl(resolved));
            } else if (rendererId === "html-preview" && stage.querySelector?.(".renderer-content")) {
              const content = stage.querySelector(".renderer-content") as HTMLElement;
              renderHtmlPreview(content, resolved);
            } else {
              ctx.registerCleanup(() => {
                abortPreviewReads(stage);
                molTeardown(stage);
              });
              renderArtifactBody(stage, resolved);
            }
            const verBadge = stage.querySelector?.(".renderer-version");
            if (verBadge && !resolved._exactVersion && resolved.version_id) {
              verBadge.textContent = publicText(String(resolved.version_id), 12);
            }
          },
        }
      : {}),
    destroy() {
      mountedStage = null;
    },
  };
}

function mountPaneWithHost(paneId: string, body: HTMLElement, row: ArtifactRow, rendererId: string): void {
  if (domCapablePane(body)) {
    const host = getViewerHost(paneId, body, resolveViewerRenderer);
    if (host) {
      if (paneId === PRIMARY_PANE && !row._exactVersion) {
        host.setFollowMode(primaryFollowMode);
      }
      void host.open(artifactViewerTarget(row, rendererId));
      return;
    }
  }
  renderArtifactBody(body, row);
}

function pickDefaultSplitArtifact(primary: ArtifactRow): ArtifactRow {
  const tabs = ((openTabs.value as ArtifactRow[]) || []).filter(Boolean);
  if (splitArtifact) {
    const existing = tabs.find((row) => artifactTabKey(row) === artifactTabKey(splitArtifact!));
    if (existing) return existing;
    if (splitArtifact.id) return splitArtifact;
  }
  const other = tabs.find((row) => artifactTabKey(row) !== artifactTabKey(primary));
  return other ?? primary;
}

function attachFigureSync(primaryBody: HTMLElement, splitBody: HTMLElement): () => void {
  if (!splitSyncFigures || typeof primaryBody.querySelector !== "function" || typeof splitBody.querySelector !== "function") {
    return () => {};
  }
  let syncing = false;
  const syncScroll = (source: HTMLElement, target: HTMLElement) => {
    if (syncing) return;
    syncing = true;
    try {
      const sxMax = Math.max(0, (source.scrollWidth || 0) - (source.clientWidth || 0));
      const syMax = Math.max(0, (source.scrollHeight || 0) - (source.clientHeight || 0));
      const txMax = Math.max(0, (target.scrollWidth || 0) - (target.clientWidth || 0));
      const tyMax = Math.max(0, (target.scrollHeight || 0) - (target.clientHeight || 0));
      if (sxMax > 0 && txMax > 0) target.scrollLeft = (source.scrollLeft / sxMax) * txMax;
      if (syMax > 0 && tyMax > 0) target.scrollTop = (source.scrollTop / syMax) * tyMax;
    } finally {
      syncing = false;
    }
  };
  const onPrimaryScroll = () => {
    const a = primaryBody.querySelector(".annot-zoom") as HTMLElement | null;
    const b = splitBody.querySelector(".annot-zoom") as HTMLElement | null;
    if (a && b) syncScroll(a, b);
  };
  const onSplitScroll = () => {
    const a = primaryBody.querySelector(".annot-zoom") as HTMLElement | null;
    const b = splitBody.querySelector(".annot-zoom") as HTMLElement | null;
    if (a && b) syncScroll(b, a);
  };
  primaryBody.addEventListener?.("scroll", onPrimaryScroll, true);
  splitBody.addEventListener?.("scroll", onSplitScroll, true);
  return () => {
    primaryBody.removeEventListener?.("scroll", onPrimaryScroll, true);
    splitBody.removeEventListener?.("scroll", onSplitScroll, true);
  };
}

export function toggleFollowLatest(force?: FollowMode): void {
  const snap = viewerSnapshot(PRIMARY_PANE);
  const current = snap?.followMode ?? primaryFollowMode;
  primaryFollowMode = force ?? (current === "pinned" ? "follow" : "pinned");
  if (snap) setViewerFollowMode(PRIMARY_PANE, primaryFollowMode);
  else toggleViewerFollowMode(PRIMARY_PANE);
  const btn = typeof document !== "undefined"
    ? (document.querySelector?.('#dock-viewer [data-action="toggle-follow-mode"]') as HTMLButtonElement | null)
    : null;
  if (btn) {
    const pinned = primaryFollowMode === "pinned";
    btn.setAttribute("aria-pressed", String(!pinned));
    btn.textContent = LANG === "zh"
      ? (pinned ? "已固定版本" : "跟随最新")
      : (pinned ? "Pinned" : "Follow latest");
  }
}

export function compareCurrentArtifact(): boolean {
  if (!compareToggleTrigger) return false;
  compareToggleTrigger();
  return true;
}

export function toggleSplitCanvas(force?: boolean): void {
  const next = typeof force === "boolean" ? force : !splitOpen;
  if (next === splitOpen) return;
  splitOpen = next;
  if (!splitOpen) {
    destroyViewerHost(SPLIT_PANE);
    splitArtifact = null;
  }
  renderViewer();
}

export function openArtifactInSplitPane(row: ArtifactRow): void {
  splitOpen = true;
  splitArtifact = row;
  renderViewer();
}

export function resetViewerSessionUi(): void {
  primaryUnsub?.();
  primaryUnsub = null;
  splitUnsub?.();
  splitUnsub = null;
  figureSyncDispose?.();
  figureSyncDispose = null;
  compareToggleTrigger = null;
  primaryFollowMode = "follow";
  splitOpen = false;
  splitArtifact = null;
  splitSyncFigures = false;
  destroyViewerHost(PRIMARY_PANE);
  destroyViewerHost(SPLIT_PANE);
}

/** app.js:9438-9456 plus F-17 M-03 version banner / deep-link copy. */
export function renderViewer(): void {
  if (typeof document === "undefined") return;
  const a = dockArtifact.value as ArtifactRow | null;
  const v = document.getElementById("dock-viewer");
  if (!v) return;
  primaryUnsub?.();
  primaryUnsub = null;
  splitUnsub?.();
  splitUnsub = null;
  figureSyncDispose?.();
  figureSyncDispose = null;
  compareToggleTrigger = null;
  abortPreviewReads(v);
  molTeardown(v);
  edacTeardown();
  detachArtifactEditor();
  v.replaceChildren();
  if (!a) {
    destroyViewerHost(PRIMARY_PANE);
    destroyViewerHost(SPLIT_PANE);
    v.appendChild(el("div", "dock-empty", translate("viewer.empty")));
    return;
  }
  const banner = versionResolveMessage(viewerVersionState.value);
  if (banner) {
    v.appendChild(el("div", "files-version-error", banner));
    if (viewerVersionState.value?.status === "stale" || viewerVersionState.value?.status === "not-found") {
      destroyViewerHost(PRIMARY_PANE);
      destroyViewerHost(SPLIT_PANE);
      return;
    }
  }
  if (a._localPreview) {
    destroyViewerHost(PRIMARY_PANE);
    destroyViewerHost(SPLIT_PANE);
    const localHead = el("div", "viewer-head");
    localHead.appendChild(el("div", "vh-name", a.filename || "upload"));
    const localActs = el("div", "vh-acts");
    const closeLocal = ghostIconBtn("x", translate("common.close"));
    closeLocal.onclick = () => closeTab(artifactTabKey(a));
    localActs.appendChild(closeLocal);
    localHead.appendChild(localActs);
    v.appendChild(localHead);
    const localBody = el("div", "viewer-body");
    v.appendChild(localBody);
    renderLocalPreviewBody(localBody, a);
    return;
  }
  const head = el("div", "viewer-head");
  head.appendChild(el("div", "vh-name", a.filename || "artifact"));
  const acts = el("div", "vh-acts");
  const target = artifactMetadataTarget(a);
  const rendererId = compatibilityRendererDescriptor(target).renderer?.renderer_id || "";
  const ask = el("button", "outline-btn small", "追问此处");
  ask.type = "button";
  ask.onclick = () => {
    const label = document.querySelector?.<HTMLButtonElement>(".renderer-controls [aria-pressed='true']")?.textContent ||
      head.querySelector?.(".vh-name")?.textContent || activeTab.value || "Viewer";
    openArtifactAside(target, label);
  };
  acts.appendChild(ask);
  if (/\.(tex|latex)$/i.test(a.filename ?? "")) {
    const editDoc = el("button", "canvas-edit-doc", "在富文档中编辑");
    editDoc.type = "button";
    editDoc.onclick = () => window.dispatchEvent(new CustomEvent(OPEN_RICH_DOC_EVENT, { detail: a }));
    acts.appendChild(editDoc);
  }
  let followBtn: HTMLButtonElement | null = null;
  if (!provMode.value && !a._exactVersion && _editing.value !== a.id) {
    followBtn = el("button", "outline-btn small") as HTMLButtonElement;
    followBtn.type = "button";
    if (followBtn.dataset) followBtn.dataset.action = "toggle-follow-mode";
    const paintFollow = (mode: FollowMode) => {
      const pinned = mode === "pinned";
      followBtn?.setAttribute("aria-pressed", String(!pinned));
      if (followBtn) {
        followBtn.textContent = LANG === "zh"
          ? (pinned ? "已固定版本" : "跟随最新")
          : (pinned ? "Pinned" : "Follow latest");
      }
    };
    paintFollow(primaryFollowMode);
    followBtn.onclick = () => toggleFollowLatest();
    acts.appendChild(followBtn);
  }
  let splitBtn: HTMLButtonElement | null = null;
  if (!provMode.value && _editing.value !== a.id) {
    splitBtn = el("button", "outline-btn small", LANG === "zh" ? "分屏" : "Split") as HTMLButtonElement;
    splitBtn.type = "button";
    if (splitBtn.dataset) splitBtn.dataset.action = "toggle-split-canvas";
    splitBtn.setAttribute("aria-pressed", String(splitOpen));
    splitBtn.onclick = () => toggleSplitCanvas();
    acts.appendChild(splitBtn);
  }
  const copy = el("button", "outline-btn small", filesT("files.deeplink.copy"));
  copy.onclick = () => {
    void copyDeepLink(a).then((ok) => {
      if (ok) copy.textContent = filesT("files.deeplink.copied");
    });
  };
  const menuBtn = ghostIconBtn("more-vertical", translate("viewer.act.more"));
  menuBtn.onclick = () => artifactMenu(menuBtn, a);
  acts.appendChild(menuBtn);
  acts.appendChild(copy);
  // A pinned tab shows immutable bytes; `/edit` always writes the head, so an
  // editor seeded from an older version would silently supersede newer ones.
  if (!provMode.value && !a._exactVersion && isTextEditable(a)) {
    const editBtn = ghostIconBtn("pencil", translate("common.edit"));
    editBtn.onclick = () => editArtifact(a);
    acts.appendChild(editBtn);
  }
  const maxBtn = ghostIconBtn("maximize-2", translate("viewer.act.fullscreen"));
  maxBtn.onclick = () => openArtifact(a);
  const dl = el("a", "icon-ghost") as HTMLAnchorElement;
  dl.innerHTML = icon("download", 16);
  dl.href = artUrl(target);
  dl.setAttribute("download", a.filename || "artifact");
  dl.title = translate("common.download");
  const closeBtn = ghostIconBtn("x", translate("common.close"));
  closeBtn.onclick = () => {
    if (provMode.value) {
      provMode.value = false;
      renderViewer();
    } else closeTab(artifactTabKey(a));
  };
  acts.appendChild(maxBtn);
  acts.appendChild(dl);
  acts.appendChild(closeBtn);
  head.appendChild(acts);
  v.appendChild(head);
  if (provMode.value) {
    destroyViewerHost(PRIMARY_PANE);
    destroyViewerHost(SPLIT_PANE);
    renderProvenanceInto(v, a);
    decorateViewerWithProvenance();
    return;
  }
  const pendingBar = el("div", "viewer-pending-pill hidden");
  pendingBar.setAttribute?.("role", "status");
  pendingBar.setAttribute?.("aria-live", "polite");
  const pendingMsg = el("span", "viewer-pending-msg");
  const applyPendingBtn = el("button", "outline-btn small", LANG === "zh" ? "更新视图" : "Update view");
  (applyPendingBtn as HTMLButtonElement).type = "button";
  if (applyPendingBtn.dataset) applyPendingBtn.dataset.action = "apply-pending-version";
  applyPendingBtn.onclick = () => { void applyViewerPending(PRIMARY_PANE); };
  const dismissPendingBtn = el("button", "icon-ghost", "×");
  (dismissPendingBtn as HTMLButtonElement).type = "button";
  if (dismissPendingBtn.dataset) dismissPendingBtn.dataset.action = "dismiss-pending-version";
  dismissPendingBtn.setAttribute("aria-label", translate("common.close"));
  dismissPendingBtn.onclick = () => dismissViewerPending(PRIMARY_PANE);
  pendingBar.appendChild(pendingMsg);
  pendingBar.appendChild(applyPendingBtn);
  pendingBar.appendChild(dismissPendingBtn);
  if (_editing.value !== a.id) v.appendChild(pendingBar);

  const body = el("div", "viewer-body");
  if (_editing.value === a.id && !a._exactVersion) {
    destroyViewerHost(PRIMARY_PANE);
    destroyViewerHost(SPLIT_PANE);
    v.appendChild(body);
    const sessionId = currentId.value || "";
    const artifactId = a.id;
    const active = () => {
      const current = dockArtifact.value as ArtifactRow | null;
      return currentId.value === sessionId && current?.id === artifactId &&
        !current?._exactVersion && _editing.value === artifactId;
    };
    renderArtifactEditor(body, a, {
      sessionId,
      active,
      close: () => { _editing.value = null; renderViewer(); },
      reload: () => {
        // A new load resolves the current head. Never reuse the stale baseline.
        const current = dockArtifact.value;
        if (current) dockArtifact.value = { ...current, version_id: undefined, latest_version_id: undefined };
        renderViewer();
      },
      saved: (versionId) => {
        syncArtifactVersion({ id: artifactId, version_id: versionId }, true);
        _editing.value = null;
        _artBust.value = { ..._artBust.value, [artifactId]: Date.now() };
        hint(translate("artifact.saved", a.filename || ""));
        if (sessionId) void loadArtifacts(sessionId);
        // The lineage cache is keyed on the pre-save row, so renderViewer on
        // its own repaints the previous version's provenance. Only
        // showProvenance bumps _lineageReq and starts a fresh read.
        if (provMode.value) callWindow("showProvenance", dockArtifact.value || a);
        else renderViewer();
      },
      latest: (row) => { void openViewer(row); },
    });
  } else {
    let splitPane: HTMLElement | null = null;
    let splitBody: HTMLElement | null = null;
    let activeSplitRow: ArtifactRow | null = null;
    if (splitOpen) {
      const grid = el("div", "viewer-split-grid");
      grid.appendChild(body);
      splitPane = el("section", "viewer-split-pane");
      splitPane.id = SPLIT_PANE;
      activeSplitRow = pickDefaultSplitArtifact(a);
      splitArtifact = activeSplitRow;
      const splitHead = el("div", "viewer-split-head");
      const tabs = ((openTabs.value as ArtifactRow[]) || []).filter(Boolean);
      const choices = tabs.some((row) => artifactTabKey(row) === artifactTabKey(activeSplitRow!))
        ? tabs
        : [...tabs, activeSplitRow];
      const select = el("select", "viewer-split-select") as HTMLSelectElement;
      if (select.dataset) select.dataset.action = "split-pane-select";
      select.setAttribute("aria-label", LANG === "zh" ? "选择分屏文档" : "Select split artifact");
      for (const row of choices) {
        const option = el("option", null, (row.filename || row.id) + (row._exactVersion && row.version_id ? ` · ${row.version_id}` : "")) as HTMLOptionElement;
        option.value = artifactTabKey(row);
        if (option.value === artifactTabKey(activeSplitRow)) option.selected = true;
        select.appendChild(option);
      }
      select.value = artifactTabKey(activeSplitRow);
      select.onchange = () => {
        const picked = choices.find((row) => artifactTabKey(row) === select.value);
        if (!picked) return;
        splitArtifact = picked;
        if (splitBody) {
          const pickedTarget = artifactMetadataTarget(picked);
          const pickedRenderer = compatibilityRendererDescriptor(pickedTarget).renderer?.renderer_id || "";
          mountPaneWithHost(SPLIT_PANE, splitBody, picked, pickedRenderer);
        }
      };
      const syncBtn = el("button", "outline-btn small", LANG === "zh" ? "同步视图" : "Sync zoom") as HTMLButtonElement;
      syncBtn.type = "button";
      if (syncBtn.dataset) syncBtn.dataset.action = "split-sync-toggle";
      syncBtn.setAttribute("aria-pressed", String(splitSyncFigures));
      syncBtn.onclick = () => {
        splitSyncFigures = !splitSyncFigures;
        syncBtn.setAttribute("aria-pressed", String(splitSyncFigures));
        figureSyncDispose?.();
        figureSyncDispose = splitBody ? attachFigureSync(body, splitBody) : null;
      };
      const closeSplit = ghostIconBtn("x", LANG === "zh" ? "关闭分屏" : "Close split");
      if (closeSplit.dataset) closeSplit.dataset.action = "close-split-canvas";
      closeSplit.onclick = () => toggleSplitCanvas(false);
      splitHead.appendChild(select);
      splitHead.appendChild(syncBtn);
      splitHead.appendChild(closeSplit);
      splitBody = el("div", "viewer-body viewer-split-body");
      splitPane.appendChild(splitHead);
      splitPane.appendChild(splitBody);
      grid.appendChild(splitPane);
      v.appendChild(grid);
      const splitTarget = artifactMetadataTarget(activeSplitRow);
      const splitRendererId = compatibilityRendererDescriptor(splitTarget).renderer?.renderer_id || "";
      mountPaneWithHost(SPLIT_PANE, splitBody, activeSplitRow, splitRendererId);
      figureSyncDispose = attachFigureSync(body, splitBody);
    } else {
      destroyViewerHost(SPLIT_PANE);
      v.appendChild(body);
    }
    mountPaneWithHost(PRIMARY_PANE, body, a, rendererId);
    const syncHostState = (snap: ViewerSnapshot) => {
      const pending = snap.pendingTarget;
      const show = !!pending;
      setHidden(pendingBar, "viewer-pending-pill", !show);
      if (pending) {
        const verLabel = pending.versionId
          ? publicText(String(pending.versionId), 12)
          : `#${Math.max(1, snap.pendingCount)}`;
        pendingMsg.textContent = LANG === "zh"
          ? `有新版本可用 (${verLabel})`
          : `New version available (${verLabel})`;
      }
      if (followBtn && !a._exactVersion) {
        primaryFollowMode = snap.followMode;
        const pinned = snap.followMode === "pinned";
        followBtn.setAttribute("aria-pressed", String(!pinned));
        followBtn.textContent = LANG === "zh"
          ? (pinned ? "已固定版本" : "跟随最新")
          : (pinned ? "Pinned" : "Follow latest");
      }
      const committed = snap.committedTarget;
      if (committed) {
        const nextUrl = artUrl(targetRowFromNormalized(committed, target));
        if (dl.href !== nextUrl) dl.href = nextUrl;
      }
    };
    const initialSnap = viewerSnapshot(PRIMARY_PANE);
    if (initialSnap) {
      syncHostState(initialSnap);
      primaryUnsub = subscribeViewerHost(PRIMARY_PANE, syncHostState);
    }
    if (target.version_id && ["image", "chart", "markdown", "latex", "text"].includes(rendererId)) {
      const compare = el("button", "outline-btn small", "对比版本");
      compare.type = "button";
      compare.setAttribute("aria-pressed", "false");
      acts.appendChild(compare);
      let active = false;
      const runCompare = () => {
        active = !active;
        compare.setAttribute("aria-pressed", String(active));
        setViewerPaneDirty(PRIMARY_PANE, active);
        if (!active) {
          const current = (dockArtifact.value as ArtifactRow | null) || a;
          const currentTarget = artifactMetadataTarget(current);
          const currentRenderer = compatibilityRendererDescriptor(currentTarget).renderer?.renderer_id || rendererId;
          destroyViewerHost(PRIMARY_PANE);
          mountPaneWithHost(PRIMARY_PANE, body, current, currentRenderer);
          return;
        }
        destroyViewerHost(PRIMARY_PANE);
        abortPreviewReads(body);
        molTeardown(body);
        body.replaceChildren();
        const signal = beginPreviewRead(body);
        body.appendChild(el("div", "renderer-loading", "正在打开版本对比…"));
        void import("../features/artifacts/FigureCompare").then(({ FigureCompare }) => {
          if (signal.aborted || !body.isConnected) return;
          body.replaceChildren();
          mountArtifactPreview(body, FigureCompare, { artifact: target, url: artUrl(target) });
        }).catch((error: unknown) => {
          if (!signal.aborted) body.textContent = apiErrorText(error);
        });
      };
      compare.onclick = runCompare;
      compareToggleTrigger = runCompare;
    }
  }
  decorateViewerWithProvenance();
}
