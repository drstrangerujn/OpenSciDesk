import {
  dockArtifact,
  filesScope,
} from "../../stores/artifacts";
import { currentId, project, sessions } from "../../stores/session";
import { activeTab, dock, openTabs, provMode } from "../../stores/ui";
import { LANG } from "../../i18n/runtime";
import { api, bytes, callWindow, el, icon, translate } from "./api";
import { artifactTabKey } from "./cache";
import { filesT } from "./copy";
import {
  parseArtifactDeepLink,
  rememberViewerVersion,
  resolveArtifactVersion,
  versionResolveMessage,
} from "./deeplink";
import { browseFiles, currentFilesFilter, filesGridArtifacts, filesGridPending, filesListingIsCurrent, filesReadFailed, visibleArtifacts } from "./files-index";
import { loadArtifacts, loadProjectArtifacts } from "./load";
import { filesIndexError, filesIndexItems, viewerVersionState } from "./state";
import { abortPreviewReads } from "./api";
import { parseTable } from "../csv/csv";
import { scientificRenderers } from "./catalog";
import { renderSheet } from "./sheet";
import { destroyAllViewerHosts } from "./viewer-session";
import { pruneThumbReads, tileThumb, tileThumbBig } from "./thumbs";
import type { ArtifactDeepLink, ArtifactRow, VersionResolve } from "./types";

export const OPEN_RICH_DOC_EVENT = "osd:open-rich-doc";

export function addOpenTab(a: ArtifactRow): void {
  const tabs = (openTabs.value as ArtifactRow[]) || [];
  const existing = tabs.find((x) => x && artifactTabKey(x) === artifactTabKey(a));
  if (!existing) openTabs.value = [...tabs, a];
  else {
    if (a.checksum != null) existing.checksum = a.checksum;
    // A bare deep link can precede a real listing row for the same exact tab.
    // Enrich stable ownership without importing another head's producer/data.
    if (a.root_frame_id != null) existing.root_frame_id = a.root_frame_id;
    if (a.project_id != null) existing.project_id = a.project_id;
  }
}

export function closeTab(id: string): void {
  const tabsAll = ((openTabs.value as ArtifactRow[]) || []);
  const removed = tabsAll.find((x) => x && artifactTabKey(x) === id);
  const tabs = tabsAll.filter((x) => x && artifactTabKey(x) !== id);
  openTabs.value = tabs;
  // A dropped-file preview tab owns temporary object URLs; closing it
  // releases them immediately instead of waiting for a navigation.
  if (removed && removed._localPreview) revokeLocalPreview(removed);
  const last = tabs.at(-1);
  const selected = dockArtifact.value as ArtifactRow | null;
  if (selected && artifactTabKey(selected) === id) dockArtifact.value = last ?? null;
  if (activeTab.value === id) {
    if (last) {
      dockArtifact.value = last;
      provMode.value = false;
      setActiveTab(artifactTabKey(last));
    } else setActiveTab("notebook");
  } else renderDockTabs(); // app.js:2756: a background tab must still leave the bar
}

function artIcon(a: ArtifactRow): string {
  const nm = String(a.filename || "").toLowerCase();
  const ct = String(a.content_type || "");
  if (ct.startsWith("image/") || /\.(png|jpe?g|gif|webp|svg)$/i.test(nm)) return "file";
  if (/\.(pdb|cif|mol|mol2|sdf|xyz)$/i.test(nm)) return "atom";
  if (/csv|json|tsv/.test(ct) || /\.(csv|json|tsv)$/i.test(nm)) return "table";
  return "file";
}

function tabBtn(kind: "div" | "button", iconName: string, label: string): HTMLElement {
  const node = el(kind, "dock-tab");
  const ic = el("span", "ic");
  ic.innerHTML = icon(iconName, 14);
  node.appendChild(ic);
  node.appendChild(el("span", "t-name", label));
  return node;
}

export function renderDockTabs(): void {
  if (typeof document === "undefined") return;
  const bar = document.getElementById("dock-tabs");
  if (!bar) return;
  const tabs = openTabs.value as ArtifactRow[];
  bar.toggleAttribute?.("data-has-tabs", tabs.length > 0);
  // A real tab list: one roving tab stop, arrow keys move within it.
  bar.setAttribute?.("role", "tablist");
  bar.replaceChildren();
  tabs.forEach((a) => {
    const key = artifactTabKey(a);
    const label = (a.filename || "artifact") + (a._exactVersion ? " · " + a.version_id : "");
    const tab = tabBtn("div", artIcon(a), label);
    tab.title = label;
    tab.tabIndex = activeTab.value === key ? 0 : -1;
    tab.setAttribute?.("role", "tab");
    tab.setAttribute?.("aria-selected", String(activeTab.value === key));
    tab.setAttribute?.("aria-label", label);
    if (activeTab.value === key) tab.classList.add("active");
    const close = el("button", "t-close");
    close.type = "button";
    close.innerHTML = icon("x", 14);
    close.title = translate("common.close");
    close.setAttribute?.("aria-label", close.title + " " + label);
    close.onclick = (event) => {
      event.stopPropagation();
      closeTab(key);
    };
    tab.appendChild(close);
    tab.onclick = () => {
      dockArtifact.value = a;
      provMode.value = false;
      setActiveTab(key);
    };
    tab.onkeydown = (event) => {
      if (event.target !== tab) return;
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        tab.click();
        return;
      }
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight" &&
          event.key !== "Home" && event.key !== "End") return;
      const at = tabs.findIndex((row) => artifactTabKey(row) === activeTab.value);
      let next = at;
      if (event.key === "Home") next = 0;
      else if (event.key === "End") next = tabs.length - 1;
      else if (event.key === "ArrowRight") next = Math.min(at < 0 ? 0 : at + 1, tabs.length - 1);
      else next = Math.max(at < 0 ? 0 : at - 1, 0);
      event.preventDefault();
      const row = tabs[next];
      if (!row) return;
      setActiveTab(artifactTabKey(row));
      // setActiveTab rebuilt the bar; focus the fresh node to keep the
      // roving stop where the reader landed.
      const fresh = bar.children[next] as HTMLElement | undefined;
      if (fresh && typeof fresh.focus === "function") fresh.focus();
    };
    bar.appendChild(tab);
  });
  const notebook = tabBtn("button", "notebook", "Notebook");
  notebook.title = "Notebook";
  notebook.tabIndex = activeTab.value === "notebook" ? 0 : -1;
  notebook.setAttribute?.("role", "tab");
  notebook.setAttribute?.("aria-selected", String(activeTab.value === "notebook"));
  if (activeTab.value === "notebook") notebook.classList.add("active");
  notebook.onclick = () => setActiveTab("notebook");
  bar.appendChild(notebook);
  const timeline = tabBtn("button", "clock", LANG === "zh" ? "时间线" : translate("dock.tab.timeline"));
  timeline.title = translate("dock.tab.timeline");
  timeline.tabIndex = activeTab.value === "timeline" ? 0 : -1;
  timeline.setAttribute?.("role", "tab");
  timeline.setAttribute?.("aria-selected", String(activeTab.value === "timeline"));
  if (activeTab.value === "timeline") timeline.classList.add("active");
  timeline.onclick = () => setActiveTab("timeline");
  bar.appendChild(timeline);
  if (activeTab.value === "files") {
    const files = tabBtn("button", "files", "Files");
    files.classList.add("active");
    files.tabIndex = 0;
    files.setAttribute?.("role", "tab");
    files.setAttribute?.("aria-selected", "true");
    bar.appendChild(files);
  }
}

export function showDockPane(pane: string): void {
  if (typeof document === "undefined") return;
  ["viewer", "notebook", "timeline", "files", "osd-docs", "osd-review", "osd-lineage"].forEach((p) => {
    const n = document.getElementById("dock-" + p);
    if (n) n.classList.toggle("hidden", p !== pane);
  });
  // Leaving Files drops every tile read no mounted card still uses; leaving the
  // Viewer aborts the preview read that was only for it.
  if (pane !== "files") pruneThumbReads();
  if (pane !== "viewer") abortPreviewReads(viewerEl());
}

function dockEl(): HTMLElement | null {
  if (typeof document === "undefined") return null;
  return document.getElementById("rightdock");
}

function viewerEl(): HTMLElement | null {
  if (typeof document === "undefined") return null;
  return document.getElementById("dock-viewer");
}

let deferredExecutionLogFor: string | null = null;

export function isRightDockCollapsed(): boolean {
  if (typeof document === "undefined") return false;
  const el = dockEl();
  if (!el) return false;
  const d = dock.value as { open?: boolean } | null;
  return !!el.classList?.contains?.("collapsed") && !d?.open;
}

export function resetDeferredDockLoads(frameId: string | null, deferred = true): void {
  deferredExecutionLogFor = deferred && frameId ? frameId : null;
}

export function hydrateDockForTab(tab: string): void {
  const fid = currentId.value;
  if (!fid) return;
  if (deferredExecutionLogFor === fid && tab === "notebook") {
    deferredExecutionLogFor = null;
    callWindow("loadExecutionLog", fid);
  }
}

export function dockOpen(): void {
  const d = dock.value as { open: boolean; tab: string };
  dock.value = { ...d, open: true, tab: d.tab };
  dockEl()?.classList.remove("collapsed");
  hydrateDockForTab(activeTab.value || "notebook");
}

export function dockClose(): void {
  // Closing the dock leaves both preview kinds: cancel the artifact read (and
  // release its blob URLs, a notebook's images included) and the tile reads no
  // card shows any more. The viewer sessions (primary and split) are torn
  // down with it; a later open remounts them.
  abortPreviewReads(viewerEl());
  pruneThumbReads();
  destroyAllViewerHosts();
  const d = dock.value as { open: boolean; tab: string };
  dock.value = { ...d, open: false, tab: d.tab };
  dockEl()?.classList.add("collapsed");
}

export function dockToggle(): void {
  const d = dock.value as { open: boolean; tab: string };
  if (d.open) dockClose();
  else setActiveTab(activeTab.value || "notebook");
}

export function setActiveTab(tab: string, selectArtifact = true): void {
  viewerRequest += 1;
  activeTab.value = tab;
  const selected = (openTabs.value as ArtifactRow[]).find((row) => artifactTabKey(row) === tab);
  if (selected && selectArtifact) {
    dockArtifact.value = selected;
    rememberViewerVersion(viewerVersionFor(selected));
  }
  dockOpen();
  renderDockTabs();
  const panes = ["notebook", "timeline", "files", "osd-docs", "osd-review", "osd-lineage"];
  const pane = panes.includes(tab) ? tab : "viewer";
  if (pane !== "viewer") abortPreviewReads(viewerEl());
  showDockPane(pane);
  hydrateDockForTab(tab);
  if (tab === "notebook") callWindow("renderNotebook");
  else if (tab === "files") {
    void (async () => {
      if (filesScope.value === "project") await loadProjectArtifacts();
      else if (currentId.value) await loadArtifacts(currentId.value);
      else await browseFiles({ reset: true });
      renderFilesGrid();
    })();
  } else if (pane === "viewer") renderViewer();
}

export function sessionNameFor(frameId: string | null | undefined): string {
  const list = (sessions.value as Array<{ id?: string; name?: string; task_summary?: string }>) || [];
  const f = list.find((s) => s.id === frameId);
  return (f && (f.name || f.task_summary)) || translate("conv.title.default");
}

export function renderConversationArtifacts(): void {
  if (typeof document === "undefined") return;
  document.querySelectorAll(".generated, .uploaded").forEach((n) => n.remove());
  // Repaint: prune only after the replacement tiles below have joined the
  // existing reads, so unchanged thumbnails keep their cached bytes/URLs.
  queueMicrotask(() => pruneThumbReads());
  const arts = visibleArtifacts();
  if (!arts.length) return;
  const mkTile = (a: ArtifactRow) => {
    const tile = el("div", "tile");
    tile.appendChild(tileThumb(a));
    const fn = el("div", "tfn", a.filename || "artifact");
    if ((a.priority || 0) > 0) fn.textContent = "⭐ " + fn.textContent;
    tile.appendChild(fn);
    // Strip rows are `_artifact_json` heads whose `version_id` is the current
    // latest; like the Files grid they must open the latest tab, not pin the
    // head-at-click (which the cache would then refuse to advance).
    tile.onclick = () => presentViewer(a);
    return tile;
  };
  const CAP = 6;
  const section = (cls: string, label: string, list: ArtifactRow[]) => {
    if (!list.length) return;
    const g = el("div", cls);
    g.appendChild(el("div", "gen-label", `${label} · ${list.length}`));
    const tiles = el("div", "gen-tiles");
    if (list.length <= CAP) {
      list.forEach((a) => tiles.appendChild(mkTile(a)));
    } else {
      list.slice(0, CAP - 1).forEach((a) => tiles.appendChild(mkTile(a)));
      const more = el("div", "tile tile-more");
      more.appendChild(el("div", "tile-more-n", translate("gen.more", list.length - (CAP - 1))));
      more.onclick = () => {
        more.remove();
        list.slice(CAP - 1).forEach((a) => tiles.appendChild(mkTile(a)));
      };
      tiles.appendChild(more);
    }
    g.appendChild(tiles);
    const host = document.getElementById("messages");
    if (!host) return;
    let review: HTMLElement | null = host.querySelector(".step-review");
    while (review && review.parentElement !== host) {
      review = review.parentElement as HTMLElement | null;
    }
    host.insertBefore(g, review || null);
  };
  section("uploaded", translate("art.uploaded"), arts.filter((a) => a.is_user_upload));
  section("generated", translate("art.generated"), arts.filter((a) => !a.is_user_upload));
  callWindow("down");
}

function paintVersionBanner(list: HTMLElement): void {
  const state = viewerVersionState.value;
  if (!state) return;
  const msg = versionResolveMessage(state);
  if (!msg) return;
  const note = el("div", "files-version-error", msg);
  list.appendChild(note);
}

/** A failed session read says so and offers Retry; it is never "no files". */
function paintReadError(list: HTMLElement, confirmed: boolean): void {
  const note = el("div", "files-version-error files-read-error", filesT(confirmed ? "files.read.stale" : "files.read.failed"));
  note.setAttribute("role", "alert");
  const retry = el("button", "outline-btn small", translate("common.retry"));
  retry.onclick = () => {
    if (currentId.value) void loadArtifacts(currentId.value);
  };
  note.appendChild(retry);
  list.appendChild(note);
}

export function renderFilesGrid(): void {
  if (typeof document === "undefined") return;
  paintFilesGrid();
}

function paintFilesGrid(): void {
  const list = document.getElementById("results-list");
  const count = document.getElementById("results-count");
  if (!list) return;
  const arts = filesGridArtifacts();
  const readFailed = filesReadFailed();
  // No cards yet is not zero files while the read that decides it is pending.
  const pending = !arts.length && !readFailed && filesGridPending();
  list.replaceChildren();
  // The previous grid's cards are detached now. Drop the tile reads no other
  // view still shows only once their replacements have joined the shared
  // reads; pruning first revoked blob URLs and forced a re-download.
  queueMicrotask(() => pruneThumbReads());
  if (count) count.textContent = pending ? "…" : String(arts.length);
  paintVersionBanner(list);
  if (readFailed) paintReadError(list, arts.length > 0);
  const indexErr = filesListingIsCurrent() ? filesIndexError.value : null;
  if (indexErr && filesIndexItems.value.length === 0 && !arts.length) {
    list.appendChild(el("div", "files-empty", indexErr));
    return;
  }
  if (!arts.length) {
    if (readFailed) return;
    if (pending) {
      list.appendChild(el("div", "files-empty", translate("common.loading")));
      return;
    }
    const filter = currentFilesFilter();
    const msg = filter.q || filter.contentType || filter.origin
      ? filesT("files.noMatches")
      : filesScope.value === "project" ? translate("files.emptyProject") : translate("files.empty");
    list.appendChild(el("div", "files-empty", msg));
    return;
  }
  arts.forEach((a) => {
    const card = el("div", "art");
    card.dataset.artifactId = a.id;
    card.appendChild(tileThumbBig(a));
    card.appendChild(
      el("div", "a-name", ((a.priority || 0) > 0 ? "⭐ " : "") + (a.filename || "artifact")),
    );
    card.appendChild(el("div", "a-meta", (a.content_type || "") + " · " + bytes(a.size_bytes)));
    if (filesScope.value === "project") {
      card.appendChild(el("div", "a-src", translate("files.fromSession", sessionNameFor(a.root_frame_id))));
    }
    card.onclick = () => presentViewer(a);
    list.appendChild(card);
  });
}

let renderViewerImpl: (() => void) | null = null;

/**
 * The Viewer is the F-18 island (islands/viewer.ts), installed by
 * `bootIslands` at startup. It imports this module, so it is injected here
 * rather than imported. The F-17 skeleton that stood in before it was never
 * reached once main.tsx booted both lanes, and has been removed.
 */
export function setRenderViewerImpl(fn: (() => void) | null): void {
  renderViewerImpl = fn;
}

export function renderViewer(): void {
  // A repaint/replacement owns the Viewer: abort the previous render's read
  // before the new body is built (the new render starts its own controller).
  abortPreviewReads(viewerEl());
  if (renderViewerImpl) renderViewerImpl();
}

let viewerRequest = 0;

/** The viewer state a row already carries: pinned rows are exact, others latest. */
function viewerVersionFor(a: ArtifactRow): VersionResolve {
  return a._exactVersion
    ? { status: "exact", artifact: a, versionId: String(a.version_id || "") }
    : { status: "latest", artifact: a, versionId: a.version_id || a.latest_version_id || null };
}

function presentViewer(a: ArtifactRow): void {
  viewerRequest += 1;
  rememberViewerVersion(viewerVersionFor(a));
  dockArtifact.value = a;
  provMode.value = false;
  addOpenTab(a);
  setActiveTab(artifactTabKey(a), false);
}

/**
 * app.js:9437. Artifact click → dock Viewer tab.
 *
 * A provided `version_id` that is not already an exact pin is resolved
 * immutably: missing exact → stale/not-found, never silent latest.
 * Palette ⌘K hits forward `version_id` as-is (F-20); this is the pin.
 * Files-grid cards call `presentViewer` instead — those rows carry the
 * current head `version_id` and must not wait on `/versions`.
 */
export function openViewer(a: ArtifactRow): void | Promise<void> {
  if (a.version_id && !a._exactVersion) {
    dockOpen();
    return applyArtifactDeepLink({
      artifactId: a.id,
      versionId: String(a.version_id),
    }, a);
  }
  presentViewer(a);
}

export async function applyArtifactDeepLink(link: ArtifactDeepLink, source?: Pick<ArtifactRow, "id" | "root_frame_id" | "project_id" | "version_id" | "checksum">): Promise<void> {
  // The versions endpoint does not carry owning-session metadata. Keep only
  // the stable ownership supplied by the selected real row, never its head's
  // producing Cell or version-specific metadata.
  const ownership = source?.id === link.artifactId ? { root_frame_id: source.root_frame_id, project_id: source.project_id } : {};
  const request = ++viewerRequest;
  let result: VersionResolve;
  try {
    result = await resolveArtifactVersion(link);
  } catch {
    result = {
      status: "not-found" as const,
      artifactId: link.artifactId,
      versionId: link.versionId,
    };
  }
  if (request !== viewerRequest) return;
  rememberViewerVersion(result);
  if (result.status === "exact" || result.status === "latest") {
    const exactSource = result.status === "exact" && source?.id === link.artifactId &&
      source.version_id === result.versionId;
    presentViewer({
      ...result.artifact,
      ...ownership,
      checksum: result.artifact.checksum ?? (exactSource ? source?.checksum : undefined),
    });
    return;
  }
  // stale / not-found: show the banner and do not substitute latest.
  dockArtifact.value = { id: link.artifactId, artifact_id: link.artifactId };
  // setActiveTab renders the viewer pane itself when the tab maps to it.
  setActiveTab(artifactTabKey({ id: link.artifactId, version_id: link.versionId, _exactVersion: !!link.versionId }), false);
}

export function consumeArtifactDeepLink(
  search: string | null | undefined = typeof location !== "undefined" ? location.search : "",
): void | Promise<void> {
  const link = parseArtifactDeepLink(search);
  if (!link) return;
  return applyArtifactDeepLink(link);
}

/** Synchronously inspect the in-memory artifact cache for hover preview tooltips. */
export function peekArtifactRef(refId: string): {
  id: string;
  filename: string;
  contentType: string;
  sizeBytes: number | null;
  versionId: string | null;
} | null {
  const needle = String(refId || "").trim();
  if (!needle) return null;
  const rows = [...visibleArtifacts(), ...filesIndexItems.value] as ArtifactRow[];
  const exact = rows.find(
    (row) =>
      row.version_id === needle ||
      row.artifact_id === needle ||
      row.id === needle ||
      row.filename === needle,
  );
  if (!exact) return null;
  return {
    id: String(exact.id || exact.artifact_id || needle),
    filename: String(exact.filename || needle),
    contentType: String(exact.content_type || ""),
    sizeBytes: typeof exact.size_bytes === "number" ? exact.size_bytes : null,
    versionId: typeof exact.version_id === "string" ? exact.version_id : null,
  };
}

/** Resolve inline `{{artifact:ID}}` markdown chips against the session/project artifact cache. */
export async function openArtifactRef(refId: string): Promise<void> {
  const needle = String(refId || "").trim();
  if (!needle) return;
  const rows = [...visibleArtifacts(), ...filesIndexItems.value] as ArtifactRow[];
  const exact = rows.find(
    (row) =>
      row.version_id === needle ||
      row.artifact_id === needle ||
      row.id === needle ||
      row.filename === needle,
  );
  if (exact) {
    dockOpen();
    if (exact.version_id === needle && exact.id) {
      return presentViewer({ ...exact, _exactVersion: true });
    }
    return presentViewer(exact);
  }
  dockOpen();
  try {
    const resolved = await api(`/osd/artifacts/resolve?ref=${encodeURIComponent(needle)}`) as {
      ok?: boolean;
      matched_by?: "version" | "artifact" | "filename";
      artifact_id?: string;
      version_id?: string | null;
    } | null;
    if (resolved && resolved.ok && resolved.artifact_id) {
      return await applyArtifactDeepLink({
        artifactId: resolved.artifact_id,
        versionId: resolved.matched_by === "version" ? resolved.version_id || needle : null,
      });
    }
  } catch {
    // Fall back to direct deep-link resolution for mocked/legacy endpoints.
  }
  return applyArtifactDeepLink({ artifactId: needle, versionId: null });
}

if (typeof globalThis !== "undefined") {
  (globalThis as {
    openArtifactRef?: typeof openArtifactRef;
    peekArtifactRef?: typeof peekArtifactRef;
  }).openArtifactRef = openArtifactRef;
  (globalThis as { peekArtifactRef?: typeof peekArtifactRef }).peekArtifactRef = peekArtifactRef;
}

/* ─── Wave 3A: drag-and-drop instant local preview tabs ──────────────────── */

/** Temporary blob URLs owned by one optimistic local-preview tab. */
const localPreviewUrls = new Map<string, string[]>();
let localPreviewSeq = 0;

function safeCreateObjectUrl(file: File): string | null {
  try {
    const holder = URL as unknown as { createObjectURL?: (value: Blob) => string };
    if (typeof holder.createObjectURL !== "function") return null;
    return holder.createObjectURL(file);
  } catch {
    return null;
  }
}

function revokeLocalPreview(row: ArtifactRow): void {
  const urls = localPreviewUrls.get(row.id);
  if (!urls) return;
  localPreviewUrls.delete(row.id);
  try {
    const holder = URL as unknown as { revokeObjectURL?: (value: string) => void };
    if (typeof holder.revokeObjectURL !== "function") return;
    for (const url of urls) holder.revokeObjectURL(url);
  } catch {
    /* a revoked or stubbed URL is already gone */
  }
}

type LocalKind = "image" | "table" | "text" | "mol";

function localPreviewKind(file: File): LocalKind | null {
  const name = String(file.name || "").toLowerCase();
  const type = String(file.type || "");
  if (type.startsWith("image/") || /\.(png|jpe?g|gif|webp|svg)$/i.test(name)) return "image";
  if (/\.(csv|tsv|tab)$/i.test(name) || /csv|tab-separated-values/i.test(type)) return "table";
  if (/\.(mol|sdf)$/i.test(name)) return "mol";
  if (/\.(md|markdown|txt|tex|json|log|ya?ml)$/i.test(name) || type.startsWith("text/") ||
      /json|yaml/i.test(type)) return "text";
  return null;
}

/** One optimistic tab for a dropped file, painted from browser data only. */
function mountLocalPreviewRow(file: File): ArtifactRow | null {
  const kind = localPreviewKind(file);
  if (!kind) return null;
  localPreviewSeq += 1;
  const row = {
    id: `local-preview-${localPreviewSeq}`,
    filename: String(file.name || "upload"),
    content_type: String(file.type || "") || null,
    size_bytes: typeof file.size === "number" ? file.size : null,
    project_id: project.value || null,
    is_user_upload: true,
    _localPreview: true,
    _localKind: kind,
    _localUploadPending: true,
    _localFrame: currentId.value || null,
  } as ArtifactRow;
  if (kind === "image") {
    const url = safeCreateObjectUrl(file);
    if (!url) return null;
    row._localUrl = url;
    localPreviewUrls.set(row.id, [url]);
  }
  return row;
}

function repaintLocalTab(row: ArtifactRow): void {
  if (dockArtifact.value === row || activeTab.value === artifactTabKey(row)) renderViewer();
}

async function fillLocalPreviewRow(row: ArtifactRow, file: File): Promise<void> {
  const kind = String(row._localKind || "");
  if (kind === "table" || kind === "text" || kind === "mol") {
    try {
      const text = typeof file.text === "function" ? await file.text() : "";
      (row as ArtifactRow & { _localText?: string })._localText = String(text).slice(0, 400_000);
      if (kind === "table") {
        (row as ArtifactRow & { _localRows?: unknown })._localRows = parseTable(
          String(row._localText ?? ""),
          row,
        );
      }
    } catch {
      (row as ArtifactRow & { _localText?: string })._localText = "";
    }
    repaintLocalTab(row);
  }
}

/**
 * Paint an optimistic local preview from browser data: object URLs for
 * images, a parsed sheet for CSV/TSV, bounded source for text, and a parsed
 * molfile summary for structures. The non-blocking "正在上传…" badge stays
 * until the upload / WS arrival replaces this row.
 */
export function renderLocalPreviewBody(body: HTMLElement, a: ArtifactRow): void {
  body.replaceChildren();
  const badge = el("div", "local-preview-badge");
  const pending = !!a._localUploadPending;
  badge.textContent = pending
    ? (LANG === "zh" ? "正在上传…" : "Uploading…")
    : a._localUploadFailed
      ? (LANG === "zh" ? "上传失败，可重试拖入" : "Upload failed; drop the file again to retry")
      : "";
  if (badge.textContent) body.appendChild(badge);
  const kind = String(a._localKind || "text") as LocalKind;
  if (kind === "image" && a._localUrl) {
    const frame = el("div", "renderer-image-frame");
    const img = el("img");
    img.alt = a.filename || "upload";
    img.src = String(a._localUrl);
    frame.appendChild(img);
    body.appendChild(frame);
    return;
  }
  if (kind === "table" && a._localRows) {
    renderSheet(body, a._localRows as never);
    return;
  }
  const text = String((a as ArtifactRow & { _localText?: string })._localText ?? "");
  if (kind === "mol") {
    const runtime = scientificRenderers();
    const model = runtime ? runtime.parseMolfile(text) : null;
    const head = el("div", "renderer-note");
    head.textContent = model
      ? `${model.title || a.filename || "structure"} · ${model.atoms.length} atoms · ${model.bonds.length} bonds`
      : (LANG === "zh" ? "结构解析中…" : "Parsing structure…");
    body.appendChild(head);
  }
  if (text) {
    const pre = el("pre", "renderer-source");
    pre.textContent = text.slice(0, 100_000);
    body.appendChild(pre);
  } else if (kind !== "mol") {
    body.appendChild(el("div", "renderer-loading", translate("common.loading")));
  }
}

/**
 * Open optimistic local preview tabs for dropped files and delegate the
 * actual upload to the composer lane's `uploadFiles` (window contract) —
 * one upload per drop, never a second one from this dock.
 */
export function openLocalPreviewTabs(files: ArrayLike<File> | null | undefined): void {
  const list = files ? Array.from(files as ArrayLike<File>) : [];
  if (!list.length) return;
  const previewable = list.slice(0, 8);
  for (const file of previewable) {
    const row = mountLocalPreviewRow(file);
    if (!row) continue;
    presentViewer(row);
    void fillLocalPreviewRow(row, file);
  }
  const uploadResult = callWindow("uploadFiles", list);
  if (uploadResult !== undefined) void Promise.resolve(uploadResult).then(markLocalPreviewUploads, () => undefined);
}

function markLocalPreviewUploads(results: unknown): void {
  const rows = Array.isArray(results) ? results : [];
  const tabs = (openTabs.value as ArtifactRow[]) || [];
  for (const result of rows) {
    const rec = result && typeof result === "object" ? (result as { filename?: unknown; ok?: unknown }) : null;
    if (!rec) continue;
    const name = String(rec.filename || "");
    const local = tabs.find((row) => row && row._localPreview && row.filename === name);
    if (!local) continue;
    local._localUploadPending = false;
    local._localUploadFailed = rec.ok === false;
    repaintLocalTab(local);
  }
}

/**
 * Replace an optimistic local-preview tab when its uploaded artifact
 * arrives (WS artifact_created). Active tabs reopen at the server's row;
 * background tabs swap in place without stealing focus. Temporary object
 * URLs are always released.
 */
export function replaceLocalPreviewTab(artifactId: string, art: Record<string, unknown>, frameId?: unknown): void {
  const tabs = (openTabs.value as ArtifactRow[]) || [];
  const filename = typeof art.filename === "string" ? art.filename : "";
  const local = tabs.find((row) => row && row._localPreview &&
    (filename && row.filename === filename));
  if (!local) return;
  // A project-scoped event for another session's identically-named file is
  // not this upload's arrival: keep waiting for our own.
  const localFrame = local._localFrame;
  const eventFrame = frameId == null ? null : String(frameId);
  if (eventFrame && localFrame && eventFrame !== String(localFrame)) return;
  const key = artifactTabKey(local);
  const wasActive = activeTab.value === key || dockArtifact.value === local;
  revokeLocalPreview(local);
  const path = typeof art.path === "string" && art.path ? art.path : (filename || local.filename || "artifact");
  const checksum =
    (typeof art.checksum === "string" && art.checksum) ||
    (typeof art.latest_sha256 === "string" && art.latest_sha256) ||
    (typeof art.sha256 === "string" && art.sha256) ||
    null;
  const contentType =
    (typeof art.content_type === "string" && art.content_type) ||
    (typeof art.latest_mime === "string" && art.latest_mime) ||
    (typeof art.mime === "string" && art.mime) ||
    null;
  const versionId = art.version_id || art.latest_version_id || null;
  const projectId =
    typeof art.project_id === "string" ? art.project_id : (local.project_id ?? null);
  const replacement: ArtifactRow = {
    id: artifactId,
    filename: filename || local.filename || path,
    path,
    ...(contentType ? { content_type: contentType } : {}),
    ...(versionId ? { version_id: String(versionId) } : {}),
    ...(checksum ? { checksum, latest_sha256: checksum } : {}),
    ...(typeof art.size_bytes === "number" ? { size_bytes: art.size_bytes } : {}),
    ...(local.root_frame_id != null ? { root_frame_id: local.root_frame_id } : {}),
    ...(projectId != null ? { project_id: projectId } : {}),
    is_user_upload: true,
  };
  const remaining = tabs.filter((row) => row && artifactTabKey(row) !== key);
  openTabs.value = wasActive ? remaining : [...remaining, replacement];
  if (wasActive) presentViewer(replacement);
  else renderDockTabs();
}

/** Bind the dock's drop zone: drag feedback, instant preview, one upload. */
export function bindDockDropZone(zone?: HTMLElement | null): void {
  if (typeof document === "undefined") return;
  const target = zone ?? document.getElementById("rightdock");
  const node = target as (HTMLElement & { dataset?: Record<string, string> }) | null;
  if (!node || node.dataset?.osdDropBound === "1") return;
  if (node.dataset) node.dataset.osdDropBound = "1";
  const hasFiles = (event: DragEvent): boolean => {
    const files = event.dataTransfer && (event.dataTransfer as DataTransfer).files;
    return !!(files && files.length);
  };
  node.addEventListener("dragover", (event) => {
    if (!hasFiles(event as DragEvent)) return;
    event.preventDefault();
    node.classList?.add?.("osd-drop-hover");
  });
  node.addEventListener("dragleave", () => {
    node.classList?.remove?.("osd-drop-hover");
  });
  node.addEventListener("drop", (event) => {
    const drag = event as DragEvent;
    node.classList?.remove?.("osd-drop-hover");
    const files = drag.dataTransfer && drag.dataTransfer.files;
    if (!files || !files.length) return;
    event.preventDefault();
    // The composer's own drop zone is elsewhere; keep this drop dock-local.
    event.stopPropagation();
    openLocalPreviewTabs(files);
  });
}
