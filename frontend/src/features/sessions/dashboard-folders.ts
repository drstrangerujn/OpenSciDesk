/**
 * The projects card' folder view: one folder card per project with its most
 * recent permitted artifacts as real previews and a link each. The list view
 * (`.d-row`) stays the default — the E2E contract waits on
 * `#dash-projects .d-row:not(.skeleton-row)` — so this lane only paints when
 * the toggle asked for it.
 *
 * Previews come from `GET /projects/{pid}/artifact-index`, whose visibility
 * filter is applied server-side; what the account may not see, the card
 * never shows. A project with no files says so, and a failed read says the
 * files are unavailable — neither fabricates a preview.
 */

import { signal } from "@preact/signals";
import { dashT } from "../../components/dashboard/copy";
import { t } from "../../i18n";
import { api, fetchArtifactIndexPage } from "../artifacts/api";
import { openViewer } from "../artifacts/ui";
import { tileThumb } from "../artifacts/thumbs";
import { iconSvg } from "../icons/paths";
import type { ArtifactRow } from "../artifacts/types";
import { ago, el } from "./dom";
import { ensureActivateKeys, reportFailure } from "./chrome";
import { openProject } from "./projects";
import type { ProjectLike } from "./load";

export type DashProjectViewMode = "list" | "folders";

const PROJECT_VIEW_STORAGE_KEY = "osd-dash-project-view";

function readSavedProjectView(): DashProjectViewMode {
  try {
    const saved =
      typeof localStorage !== "undefined" ? localStorage.getItem(PROJECT_VIEW_STORAGE_KEY) : null;
    if (saved === "list" || saved === "folders") return saved;
  } catch {
    // Private browsing or stubbed test environments.
  }
  return "folders";
}

/** Module-local UI preference: defaults to folders and persists user toggles. */
export const dashProjectView = signal<DashProjectViewMode>(readSavedProjectView());

export function setDashProjectView(mode: DashProjectViewMode): void {
  dashProjectView.value = mode;
  try {
    if (typeof localStorage !== "undefined") {
      localStorage.setItem(PROJECT_VIEW_STORAGE_KEY, mode);
    }
  } catch {
    // Ignore storage quota or restricted-mode errors.
  }
}

/** Test seam: restore the default folders view and drop any saved override. */
export function resetDashProjectView(): void {
  try {
    if (typeof localStorage !== "undefined") {
      localStorage.removeItem(PROJECT_VIEW_STORAGE_KEY);
    }
  } catch {
    // Ignore storage errors in tests.
  }
  dashProjectView.value = "folders";
}

const FOLDER_PREVIEW_COUNT = 3;
/**
 * How long a cached preview strip stays fresh. Ownership and team visibility
 * can change server-side without any request failing, so a repaint after the
 * TTL re-reads the index under the current permissions instead of serving
 * what an earlier permission set once allowed.
 */
const PREVIEW_TTL_MS = 60_000;

type PreviewEntry =
  | { status: "loading"; rows: ArtifactRow[] }
  | { status: "ready"; rows: ArtifactRow[]; at: number }
  | { status: "empty"; rows: []; at: number }
  | { status: "error"; rows: [] };

const previews = new Map<string, PreviewEntry>();
const previewGen = new Map<string, number>();

/**
 * The account the preview cache was built for. Entries fetched under one
 * account are never served to another: the identity is probed once per page
 * session (`/auth/me`), and a different identity drops the whole cache.
 * Login and logout are full page navigations, so module state cannot
 * outlive an account switch; the probe and the refusal handling below cover
 * what can change inside one page session.
 */
let cacheAccount: string | null = null;
let accountProbe: Promise<string> | null = null;

/** Test seam: force the account identity the cache is validated against. */
export function setPreviewAccount(id: string | null): void {
  if (cacheAccount === id) return;
  const hadIdentity = cacheAccount !== null;
  cacheAccount = id;
  if (hadIdentity) resetFolderPreviews();
}

/** Test seam: forget the identity probe, the account key and every cached entry. */
export function resetPreviewIdentity(): void {
  accountProbe = null;
  cacheAccount = null;
  resetFolderPreviews();
}

/** Test seam: pin the clock the freshness TTL reads. */
export function setPreviewClock(now: () => number): void {
  clock = now;
}
let clock = (): number => Date.now();

function probeAccount(): Promise<string> {
  if (!accountProbe) {
    accountProbe = api("/auth/me")
      .then((me) => {
        const id = (me as { user?: { id?: unknown } } | null)?.user?.id;
        return id == null || id === "" ? "" : String(id);
      })
      .catch(() => "");
  }
  return accountProbe;
}

/** A refusal means the account or its permissions changed: nothing cached under the old identity may survive. */
function isAuthFailure(error: unknown): boolean {
  const status = (error as { status?: unknown } | null)?.status;
  return status === 401 || status === 403;
}

function freshEntry(entry: PreviewEntry | undefined): boolean {
  return (
    !!entry &&
    (entry.status === "ready" || entry.status === "empty") &&
    clock() - entry.at < PREVIEW_TTL_MS
  );
}

/** Test seam: drop every cached preview read. */
export function resetFolderPreviews(): void {
  previews.clear();
  previewGen.clear();
}

function loadPreviews(pid: string): void {
  if (!pid) return;
  void (async () => {
    // The identity gates the cache and is applied before any generation is
    // handed out, so a re-key never orphans an in-flight read. One probe per
    // page session; the login/logout flow is a full page navigation.
    const account = await probeAccount();
    if (cacheAccount !== account) {
      const hadIdentity = cacheAccount !== null;
      cacheAccount = account;
      if (hadIdentity) resetFolderPreviews();
    }
    const cached = previews.get(pid);
    if (freshEntry(cached) || cached?.status === "loading") {
      repaintStrip(pid);
      return;
    }
    const gen = (previewGen.get(pid) || 0) + 1;
    previewGen.set(pid, gen);
    previews.set(pid, { status: "loading", rows: cached?.rows ?? [] });
    repaintStrip(pid);
    try {
      const page = await fetchArtifactIndexPage(pid, { limit: FOLDER_PREVIEW_COUNT });
      if (previewGen.get(pid) !== gen) return;
      const rows = page.artifacts.slice(0, FOLDER_PREVIEW_COUNT);
      previews.set(
        pid,
        rows.length ? { status: "ready", rows, at: clock() } : { status: "empty", rows: [], at: clock() },
      );
    } catch (error) {
      if (previewGen.get(pid) !== gen) return;
      if (isAuthFailure(error)) {
        resetFolderPreviews();
        cacheAccount = null;
        accountProbe = null;
      }
      previews.set(pid, { status: "error", rows: [] });
    }
    repaintStrip(pid);
  })();
}

function repaintStrip(pid: string): void {
  if (typeof document === "undefined" || typeof document.querySelectorAll !== "function") return;
  document.querySelectorAll<HTMLElement>(".folder-previews").forEach((strip) => {
    if (strip.dataset.pid === pid) paintStrip(strip, pid);
  });
}

let previewObserver: IntersectionObserver | null = null;

/** Fetch a folder's previews when its card first scrolls into view. */
function observePreviews(strip: HTMLElement): void {
  const pid = strip.dataset.pid || "";
  if (!pid) return;
  if (typeof IntersectionObserver !== "function") {
    loadPreviews(pid);
    return;
  }
  if (!previewObserver) {
    previewObserver = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (!entry.isIntersecting) return;
          const target = entry.target as HTMLElement;
          previewObserver?.unobserve(target);
          loadPreviews(target.dataset.pid || "");
        });
      },
      { rootMargin: "120px" },
    );
  }
  previewObserver.observe(strip);
}

function paintStrip(strip: HTMLElement, pid: string): void {
  strip.replaceChildren();
  const entry = previews.get(pid);
  if (!entry || entry.status === "loading") {
    strip.appendChild(el("div", "folder-art-skel"));
    strip.appendChild(el("div", "folder-art-skel"));
    return;
  }
  if (entry.status === "empty") {
    strip.appendChild(el("div", "folder-art-none", dashT("dash.folder.empty")));
    return;
  }
  if (entry.status === "error") {
    strip.appendChild(el("div", "folder-art-none", dashT("dash.folder.unavailable")));
    return;
  }
  entry.rows.forEach((row) => strip.appendChild(previewTile(row, pid)));
}

const IMAGE_FILE = /\.(png|jpe?g|gif|webp|svg)$/i;

/** File kind for the folder glyph; real images keep their actual thumbnail. */
export function folderFileKind(row: ArtifactRow): "image" | "table" | "code" | "doc" | "file" {
  const name = (row.filename || "").toLowerCase();
  const ct = row.content_type || "";
  if (ct.startsWith("image/") || IMAGE_FILE.test(name)) return "image";
  if (/\.(csv|tsv|xlsx?|parquet|h5ad)$/.test(name) || /csv|tsv|spreadsheet/.test(ct)) return "table";
  if (/\.(py|r|ipynb|js|ts|sh|json|ya?ml|html?|css|sql)$/.test(name)) return "code";
  if (/\.(docx?|pdf|md|txt|tex|rtf|pptx?)$/.test(name) || ct.startsWith("text/")) return "doc";
  return "file";
}

const KIND_ICON = { table: "grid", code: "terminal", doc: "file-text", file: "file" } as const;

/**
 * A readable glyph instead of a miniature text preview: tiny rendered CSV
 * headers or `<!doctype html>` at 34px tall were noise, not information.
 */
export function folderGlyph(row: ArtifactRow): HTMLElement {
  const kind = folderFileKind(row);
  if (kind === "image") return tileThumb(row);
  const glyph = el("div", "thumb folder-glyph");
  glyph.dataset.kind = kind;
  const ic = el("span", "folder-glyph-ic");
  ic.innerHTML = iconSvg(KIND_ICON[kind], 18);
  glyph.appendChild(ic);
  const ext = /\.([a-z0-9]{1,5})$/i.exec(row.filename || "")?.[1];
  if (ext) glyph.appendChild(el("span", "folder-glyph-ext", ext.toUpperCase()));
  return glyph;
}

function previewTile(row: ArtifactRow, pid: string): HTMLElement {
  const tile = el("div", "folder-art");
  tile.title = row.filename || dashT("dash.folder.file");
  tile.appendChild(folderGlyph(row));
  tile.appendChild(el("div", "folder-art-name", row.filename || dashT("dash.folder.file")));
  const openArtifact = () => {
    void openProject(pid).then(() => openViewer(row)).catch(reportFailure);
  };
  tile.onclick = (event) => {
    event.stopPropagation();
    openArtifact();
  };
  ensureActivateKeys(tile);
  return tile;
}

function folderCard(p: ProjectLike): HTMLElement {
  const pid = String(p.project_id || p.id || "");
  const card = el("div", "folder-card");
  card.dataset.projectId = pid;
  if (pid) card.dataset.flipId = pid;
  card.onclick = () => {
    if (pid) openProject(pid).catch(reportFailure);
  };
  const back = el("div", "folder-back");
  back.setAttribute?.("aria-hidden", "true");
  card.appendChild(back);

  const strip = el("div", "folder-previews");
  strip.dataset.pid = pid;
  card.appendChild(strip);
  paintStrip(strip, pid);
  observePreviews(strip);

  const flap = el("div", "folder-flap");
  const open = el("div", "folder-open");
  const main = el("div", "d-main");
  main.appendChild(el("div", "d-name", p.name || t("dash.project.untitled")));
  if (/example/i.test(p.name || "")) main.appendChild(el("span", "d-tag", "Example"));
  if (p.running_count) {
    const b = el("span", "d-run");
    b.appendChild(el("span", "d-run-dot"));
    b.appendChild(el("span", "d-run-count", String(p.running_count)));
    b.title = t("dash.project.runningCount", p.running_count);
    main.appendChild(b);
  }
  open.appendChild(main);
  flap.appendChild(open);
  ensureActivateKeys(open);
  open.onclick = (event) => {
    event.stopPropagation();
    if (pid) openProject(pid).catch(reportFailure);
  };
  const n = p.conversation_count || 0;
  const meta = el("div", "folder-meta");
  meta.appendChild(el("span", null, t(n === 1 ? "dash.meta.session" : "dash.meta.sessions", n)));
  const when = ago(p.last_active_at || p.updated_at);
  if (when) meta.appendChild(el("span", "folder-meta-when", when));
  flap.appendChild(meta);
  card.appendChild(flap);
  return card;
}

/**
 * The folder grid itself. The Load-more button stays with `renderDashProjects`
 * so both views share one paging control.
 */
export function renderProjectFolders(pc: HTMLElement, list: ProjectLike[]): void {
  const grid = el("div", "dash-folders");
  list.forEach((p) => grid.appendChild(folderCard(p)));
  pc.appendChild(grid);
}
