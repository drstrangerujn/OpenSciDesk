/** Project / session / folder REST walks. app.js:6766, 6964-7086. */

import type { Signal } from "@preact/signals";
import { t } from "../../i18n";
import {
  _folderCollapsed,
  _foldersFor,
  _projectSearchLoadingMore,
  _projectsLoadingMore,
  _sessionScope,
  _sessionsLoadingMore,
  _titleName,
  currentId,
  folders,
  foldersLoading,
  foldersLoadError,
  project,
  projectSearch,
  projectSearchHasMore,
  projectSearchLoadError,
  projectSearchNextCursor,
  projectSearchTotal,
  projects,
  projectsHasMore,
  projectsLoadError,
  projectsNextCursor,
  projectsQuery,
  projectsTotal,
  sessionPages,
  sessions,
  sessionsHasMore,
  sessionsLoading,
  sessionsLoadError,
} from "../../stores/session";
import { consumeBootProjects } from "../../api/session";
import { v2 } from "../../api/v2Client";
import type { PagedList, ProjectRow, SessionRow } from "../../api/v2Types";
import { apiErrorText } from "./api";
import { binds } from "./binds";
import { ensureActivateKeys, hint, openMenu, reportFailure } from "./chrome";
import { $, el, setTitle } from "./dom";
import { icon, iconEl } from "./icon";
import { sessionCopy } from "./copy";
import { resetSessionDirectory } from "./navigation";
import {
  DATE_BUCKET_KEYS,
  SESSION_MAX_PAGES,
  SESSION_PAGE_SIZE,
  absorbSessionPage,
  canLoadMoreSessions,
  dateBucketId,
  emptySessionWalk,
  sessionWalkBudget,
  sessionsInProject,
  sortSessionsByUpdatedAt,
  ungroupedSessions,
  type SessionLike,
} from "./paging";
import { sessionMenu } from "./actions";

export const PROJECT_PAGE_SIZE = 100;
export const PROJECT_Q_MAX = 128;

export type ProjectLike = {
  project_id?: string;
  id?: string;
  name?: string;
  root_path?: string;
  folder_path?: string | null;
  data_class?: "normal" | "restricted";
  created_at?: number | string;
  archived_at?: number | null;
  conversation_count?: number;
  last_active_at?: string;
  updated_at?: string;
  running_count?: number;
  latest_frame_id?: string | null;
  latest_frame_name?: string | null;
};

export function mapProjectRow(row: ProjectRow): ProjectLike {
  const iso =
    typeof row.created_at === "number" && Number.isFinite(row.created_at)
      ? new Date(row.created_at).toISOString()
      : "";
  return {
    id: row.id,
    project_id: row.id,
    name: row.name,
    root_path: row.root_path,
    folder_path: row.root_path,
    data_class: row.data_class,
    created_at: row.created_at,
    archived_at: row.archived_at,
    last_active_at: iso,
    updated_at: iso,
  };
}

export function mapSessionRow(row: SessionRow): SessionLike {
  const updatedIso =
    typeof row.updated_at === "number" && Number.isFinite(row.updated_at)
      ? new Date(row.updated_at).toISOString()
      : "";
  const createdIso =
    typeof row.created_at === "number" && Number.isFinite(row.created_at)
      ? new Date(row.created_at).toISOString()
      : "";
  return {
    id: row.id,
    project_id: row.project_id,
    parent_frame_id: null,
    folder_id: null,
    name: row.title,
    task_summary: row.title,
    updated_at: updatedIso,
    created_at: createdIso,
    last_seq: row.last_seq,
    running: false,
    readonly: row.readonly,
    origin: row.origin,
    deleted_at: row.deleted_at,
  };
}

export type ProjectDashView =
  | { kind: "error" }
  | { kind: "empty" }
  | { kind: "no-match" }
  | { kind: "list"; showMore: boolean; loadingMore: boolean };

export function normalizeProjectQuery(raw: string): string {
  return Array.from(raw.trim())
    .slice(0, PROJECT_Q_MAX)
    .join("");
}

export function projectListQuery(opts: {
  q?: string;
  cursor?: string | null;
  limit?: number;
}): string {
  const params = new URLSearchParams();
  params.set("limit", String(opts.limit ?? PROJECT_PAGE_SIZE));
  const q = normalizeProjectQuery(opts.q || "");
  if (q) params.set("q", q);
  if (opts.cursor) params.set("cursor", opts.cursor);
  return `/projects?${params.toString()}`;
}

export function mergeProjectPage(
  existing: ProjectLike[],
  incoming: ProjectLike[],
  mode: "replace" | "append",
): ProjectLike[] {
  const seen = new Set<string>();
  const out: ProjectLike[] = [];
  const source = mode === "append" ? existing.concat(incoming) : incoming;
  for (const row of source) {
    const id = String(row.project_id || row.id || "");
    if (!id || seen.has(id)) continue;
    seen.add(id);
    out.push(row);
  }
  return out;
}

export function canLoadMoreProjects(opts: {
  loadingMore: boolean;
  hasMore: boolean;
  cursor: string | null;
}): boolean {
  return !opts.loadingMore && opts.hasMore && !!opts.cursor;
}

export function projectDashView(opts: {
  error: boolean;
  count: number;
  query: string;
  hasMore: boolean;
  loadingMore: boolean;
}): ProjectDashView {
  // A failed "Load more" keeps the rows already on screen (loadProjects only
  // clears the store on a failed replace), so the card must keep them too:
  // the Load-more button doubles as the retry.
  if (opts.error && !opts.count) return { kind: "error" };
  if (!opts.count) return { kind: opts.query.trim() ? "no-match" : "empty" };
  return {
    kind: "list",
    showMore: opts.hasMore,
    loadingMore: opts.loadingMore,
  };
}

/** One paged project list and its load bookkeeping. */
export type ProjectList = {
  rows: Signal<unknown[]>;
  hasMore: Signal<boolean>;
  nextCursor: Signal<string | null>;
  total: Signal<number>;
  loadingMore: Signal<boolean>;
  loadError: Signal<boolean>;
  /** A failed first page keeps the confirmed rows instead of emptying the list. */
  keepOnFailure: boolean;
  gen: number;
  /** The `q` the current page set was loaded with; an append continues it. */
  loadedQuery: string;
  /**
   * A replace (first page, possibly a new `q`) awaiting its reply. An append
   * admitted meanwhile would take a newer generation with the *old* query and
   * cursor, and the generation guard would then discard the replace's reply
   * in favour of page two of the previous one.
   */
  replaceInFlight: boolean;
};

/**
 * The directory: `projects`, which the header, the switcher and the session
 * and attention labels name projects from. An unread refresh is not an empty
 * directory, so a failed one keeps what it had.
 */
const directory: ProjectList = {
  rows: projects, hasMore: projectsHasMore, nextCursor: projectsNextCursor, total: projectsTotal,
  loadingMore: _projectsLoadingMore, loadError: projectsLoadError, keepOnFailure: true,
  gen: 0, loadedQuery: "", replaceInFlight: false,
};
let projectsDirectoryLoaded = false;

/** True when the unfiltered projects directory is loaded in full and error-free. */
export function hasLoadedProjectsDirectory(): boolean {
  return projectsDirectoryLoaded && !projectsLoadError.value && !projectsHasMore.value;
}

/**
 * The dashboard search's pages. They used to replace the directory, so every
 * project outside the filter lost its name in session rows and attention
 * cards for as long as the box held a query.
 */
const search: ProjectList = {
  rows: projectSearch, hasMore: projectSearchHasMore, nextCursor: projectSearchNextCursor,
  total: projectSearchTotal, loadingMore: _projectSearchLoadingMore, loadError: projectSearchLoadError,
  keepOnFailure: false, gen: 0, loadedQuery: "", replaceInFlight: false,
};

/** Synchronize `projectSearch` client-side from the loaded `projects` directory. */
export function syncProjectSearchFromDirectory(q?: string): void {
  const needleRaw = normalizeProjectQuery(
    String(q !== undefined ? q : projectsQuery.value || ""),
  );
  search.gen += 1;
  search.replaceInFlight = false;
  search.loadingMore.value = false;
  if (!needleRaw) {
    search.loadedQuery = "";
    return;
  }
  const allRows = (projects.value as ProjectLike[]) || [];
  if (projectsLoadError.value && !allRows.length) {
    search.rows.value = [];
    search.loadedQuery = needleRaw;
    search.hasMore.value = false;
    search.nextCursor.value = null;
    search.total.value = 0;
    search.loadError.value = true;
    return;
  }
  const needle = needleRaw.toLowerCase();
  const filtered = allRows.filter(
    (row) =>
      (row.name || "").toLowerCase().includes(needle) ||
      (row.root_path || "").toLowerCase().includes(needle),
  );
  search.rows.value = filtered;
  search.loadedQuery = needleRaw;
  search.hasMore.value = false;
  search.nextCursor.value = null;
  search.total.value = filtered.length;
  search.loadError.value = false;
}

/** The list the dashboard card shows: the search while the box holds a query, else the directory. */
export function dashProjectList(): ProjectList {
  return normalizeProjectQuery(String(projectsQuery.value || "")) ? search : directory;
}

/**
 * Load the first page (`replace`) or the next page (`append`) of projects.
 *
 * Without a `q` this is the directory. With one it is the dashboard search,
 * which has its own pages, so a filter never leaks into the views that name
 * projects. An append continues the list the dashboard card shows.
 */
export async function loadProjects(opts?: { append?: boolean; q?: string }): Promise<void> {
  const append = !!opts?.append;
  const query = normalizeProjectQuery(String(opts?.q ?? ""));
  const list = append ? dashProjectList() : query ? search : directory;
  if (
    append &&
    !canLoadMoreProjects({
      loadingMore: !!list.loadingMore.value || list.replaceInFlight,
      hasMore: !!list.hasMore.value,
      cursor: list.nextCursor.value,
    })
  ) {
    return;
  }
  const gen = ++list.gen;
  const q = append ? list.loadedQuery : query;
  try {
    if (append) list.loadingMore.value = true;
    else {
      list.loadError.value = false;
      list.replaceInFlight = true;
    }
    const hydratedProjects = !append && !q ? consumeBootProjects() : null;
    const res = hydratedProjects !== null
      ? { data: { items: hydratedProjects, next: null } }
      : await v2<PagedList<ProjectRow>>("/v2/projects");
    if (gen !== list.gen) return;
    const rawItems = Array.isArray(res.data?.items) ? res.data.items : [];
    const mapped = rawItems.map(mapProjectRow);
    const needle = q.toLowerCase();
    const incoming = needle
      ? mapped.filter(
          (row) =>
            (row.name || "").toLowerCase().includes(needle) ||
            (row.root_path || "").toLowerCase().includes(needle),
        )
      : mapped;
    if (!append) list.loadedQuery = q;
    list.rows.value = mergeProjectPage(
      (list.rows.value as ProjectLike[]) || [],
      incoming,
      append ? "append" : "replace",
    );
    const nextCursor = res.data?.next != null ? String(res.data.next) : null;
    list.hasMore.value = !needle && !!nextCursor;
    list.nextCursor.value = needle ? null : nextCursor;
    list.total.value = (list.rows.value as ProjectLike[]).length;
    list.loadError.value = false;
    if (!append && list === directory) {
      projectsDirectoryLoaded = true;
      if (normalizeProjectQuery(String(projectsQuery.value || ""))) {
        syncProjectSearchFromDirectory();
      }
    }
  } catch {
    if (gen !== list.gen) return;
    list.loadError.value = true;
    if (!append && !list.keepOnFailure) {
      list.rows.value = [];
      list.hasMore.value = false;
      list.nextCursor.value = null;
      list.total.value = 0;
    } else if (
      !append &&
      list === directory &&
      normalizeProjectQuery(String(projectsQuery.value || "")) &&
      !(projects.value as ProjectLike[]).length
    ) {
      syncProjectSearchFromDirectory();
    }
  } finally {
    // A superseded request leaves both flags to the newest one to clear.
    if (gen === list.gen) {
      list.loadingMore.value = false;
      list.replaceInFlight = false;
    }
  }
}

let foldersRequest = 0;
let sessionsRequest = 0;
export type SessionRead = { status: "loaded" | "error" | "superseded"; rows: SessionLike[] };
type ListOwner = () => boolean;
type SessionFlight = {
  owner: ListOwner; promise: Promise<SessionRead>; want: number; more: boolean;
  pending: boolean; replaced: Promise<void>; supersede: () => void;
};
let latestSessionRead: SessionFlight | null = null;

export function invalidateFolders(): void {
  foldersRequest++;
  _foldersFor.value = null;
  foldersLoading.value = false;
}

// A list read belongs to the project it was issued for, and to nothing else.
// `_openGen` says who owns the *view*: every conversation open and every trip
// Home bumps it, and neither makes project P's rows wrong. Keyed on it, a
// refresh after a delete, a rename, a send or a WS frame_update was dropped the
// moment the user clicked another row -- and nothing re-issues it, because
// openConversation reloads only an empty list.
const listScope = (): ListOwner => {
  const pid = project.value;
  return () => project.value === pid;
};

/** Session folders are removed in v1.0; keep state empty with no API call. */
export async function loadFolders(options: { render?: boolean } = {}): Promise<void> {
  const pid = project.value;
  foldersRequest++;
  folders.value = [];
  _foldersFor.value = pid || null;
  foldersLoading.value = false;
  foldersLoadError.value = false;
  if (options.render !== false) renderSessions();
}

export function loadSessions(options: { more?: boolean } = {}): Promise<SessionRead> {
  const pid = project.value;
  const request = ++sessionsRequest;
  const scope = listScope();
  const current = () => scope() && request === sessionsRequest;
  if (_sessionScope.value !== (pid || "")) resetSessionDirectory();
  const previous = latestSessionRead;
  const continuing = previous?.pending && previous.owner() ? previous : null;
  const want = Math.max(sessionWalkBudget((sessionPages.value || 1) + (options.more ? 1 : 0)), continuing?.want || 1);
  const more = !!options.more || !!continuing?.more;
  sessionsLoading.value = true;
  sessionsLoadError.value = false;
  _sessionsLoadingMore.value = more;
  renderSessions();
  const promise = (async (): Promise<SessionRead> => {
    const state = emptySessionWalk();
    let cursor: string | null = null;
    try {
      while (state.walked < want) {
        const params = new URLSearchParams();
        params.set("limit", String(SESSION_PAGE_SIZE));
        if (cursor) params.set("cursor", cursor);
        const path: `/v2/${string}` = pid
          ? `/v2/projects/${encodeURIComponent(pid)}/sessions?${params.toString()}`
          : `/v2/sessions?${params.toString()}`;
        const res = await v2<PagedList<SessionRow>>(path);
        if (!current()) return { status: "superseded", rows: [] };
        const data = res.data;
        if (!data || !Array.isArray(data.items) || data.items.some((row) =>
          !row || typeof row !== "object" || typeof row.id !== "string")) {
          throw new Error("invalid sessions response");
        }
        const mapped = data.items.map(mapSessionRow);
        const nextCursor = data.next != null ? String(data.next) : null;
        const step = absorbSessionPage(state, {
          frames: mapped,
          has_more: !!nextCursor,
          next_cursor: nextCursor,
        });
        if (step.stop) break;
        cursor = step.cursor;
      }
      sessions.value = state.rows;
      sessionPages.value = Math.max(1, state.walked);
      sessionsHasMore.value = state.hasMore;
      folders.value = [];
      _foldersFor.value = pid || null;
      foldersLoading.value = false;
      foldersLoadError.value = false;
      if (!current()) return { status: "superseded", rows: [] };
      syncCurrentTitle();
      const dash = $("#dashboard");
      if (dash && !dash.classList.contains("hidden")) {
        void Promise.resolve(binds.loadDashboard()).catch(reportFailure);
      }
      return { status: "loaded", rows: state.rows };
    } catch {
      if (!current()) return { status: "superseded", rows: [] };
      // Keep confirmed rows and the page budget; a failed read is not empty.
      sessionsLoadError.value = true;
      return { status: "error", rows: [] };
    } finally {
      if (current()) {
        sessionsLoading.value = false;
        _sessionsLoadingMore.value = false;
        renderSessions();
      }
    }
  })();
  let supersede!: () => void;
  const replaced = new Promise<void>((resolve) => { supersede = resolve; });
  const flight: SessionFlight = { owner: scope, promise, want, more, pending: true, replaced, supersede };
  const settle = () => { flight.pending = false; };
  void promise.then(settle, settle);
  latestSessionRead = flight;
  previous?.supersede();
  return promise;
}

/** Follow a newer read in the SAME project without sending another GET. */
export async function loadSessionsForScope(owner: ListOwner): Promise<SessionRead> {
  void loadSessions();
  let flight = latestSessionRead!;
  for (;;) {
    const result = await Promise.race([
      flight.promise,
      flight.replaced.then((): SessionRead => ({ status: "superseded", rows: [] })),
    ]);
    if (!owner()) return { status: "superseded", rows: [] };
    const latest = latestSessionRead;
    if (!latest || !latest.owner() || latest === flight) return result;
    flight = latest;
  }
}

export function sessionListScope(): ListOwner {
  return listScope();
}

export async function loadMoreSessions(): Promise<void> {
  if (!canLoadMoreSessions({
    loadingMore: sessionsLoading.value || _sessionsLoadingMore.value,
    hasMore: sessionsHasMore.value,
    sessionPages: sessionPages.value || 1,
  })) return;
  await loadSessions({ more: true });
}

export function syncCurrentTitle(): void {
  if (!currentId.value) return;
  const rows = sessions.value as SessionLike[];
  const f = rows.find((x) => x.id === currentId.value);
  if (!f) return;
  const ct = $("#conv-title");
  if (ct && document.activeElement === ct) return;
  const name = f.name || f.task_summary || t("conv.title.default");
  if (name !== _titleName.value) {
    _titleName.value = name;
    setTitle(name);
  }
}

export function sessionRow(f: SessionLike): HTMLElement {
  const d = el(
    "div",
    "session" + (f.id === currentId.value ? " active" : "") + (f.running ? " running" : ""),
  );
  if (f.id) d.dataset.frameId = f.id;
  d.appendChild(el("div", "s-dot"));
  d.appendChild(el("div", "s-name", f.name || f.task_summary || t("session.untitled")));
  if (f.running) {
    const b = el("span", "s-badge run", t("dash.badge.running"));
    b.title = t("session.badge.runningTip");
    d.appendChild(b);
  } else if (f.kernel_alive) {
    const b = el("span", "s-badge live");
    b.title = t("session.badge.liveTip");
    d.appendChild(b);
  }
  const menu = el("button", "s-menu");
  menu.type = "button";
  menu.appendChild(iconEl("more-horizontal", 16));
  menu.title = t("session.menu.tip");
  menu.onclick = (e) => {
    e.stopPropagation();
    if (!f.id) return;
    try {
      sessionMenu(menu, f.id);
    } catch (error) {
      reportFailure(error);
    }
  };
  d.appendChild(menu);
  d.setAttribute("role", "button");
  d.tabIndex = 0;
  d.setAttribute("aria-current", f.id === currentId.value ? "page" : "false");
  const open = () => {
    if (f.id) void binds.openConversation(f.id, f.project_id);
  };
  d.onkeydown = (e) => {
    if (e.target === d && (e.key === "Enter" || e.key === " ")) {
      e.preventDefault();
      open();
    }
  };
  d.onclick = open;
  return d;
}

export function renderSessions(): void {
  const list = $("#session-list");
  if (!list) return;
  list.replaceChildren();
  const frag = document.createDocumentFragment();
  let ss = sessions.value as SessionLike[];
  if (project.value) ss = sessionsInProject(ss, project.value);
  ss = sortSessionsByUpdatedAt(ss);
  const folderRows = (_foldersFor.value === project.value ? folders.value : []) as Array<{ folder_id: string; name: string }>;
  const readNotice = (kind: "sessions" | "folders") => {
    const notice = el("div", "side-label", sessionCopy(kind === "sessions" ? "sessionsError" : "foldersError"));
    notice.setAttribute("role", "alert");
    notice.dataset.readError = kind;
    const retry = el("button", "outline-btn small", sessionCopy("retry"));
    retry.type = "button";
    retry.onclick = () => { void (kind === "sessions" ? loadSessions() : loadFolders()); };
    notice.appendChild(retry);
    list.appendChild(notice);
  };
  if (sessionsLoadError.value) readNotice("sessions");
  if (foldersLoadError.value) readNotice("folders");
  if ((sessionsLoading.value || foldersLoading.value) && !ss.length) {
    list.appendChild(el("div", "side-label", t("common.loading")));
  }
  if (!ss.length && !folderRows.length) {
    if (sessionsLoading.value || foldersLoading.value || sessionsLoadError.value || foldersLoadError.value) return;
    list.appendChild(el("div", "side-label", t("session.empty.label")));
    return;
  }
  if (!_folderCollapsed.value || typeof _folderCollapsed.value !== "object") {
    _folderCollapsed.value = Object.create(null) as Record<string, unknown>;
  }
  const collapsedMap = _folderCollapsed.value as Record<string, unknown>;
  folderRows.forEach((fold) => {
    const inFold = ss.filter((f) => f.folder_id === fold.folder_id);
    const head = el("div", "folder-head");
    const collapsed = collapsedMap[fold.folder_id];
    const chev = el("span", "folder-chev");
    chev.innerHTML = icon(collapsed ? "chevron-right" : "chevron-down", 14);
    head.appendChild(chev);
    head.appendChild(iconEl("folder", 14));
    head.appendChild(el("span", "folder-name", fold.name));
    head.appendChild(el("span", "folder-count", String(inFold.length)));
    const menu = el("button", "s-menu");
    menu.type = "button";
    menu.appendChild(iconEl("more-horizontal", 15));
    menu.onclick = (e) => {
      e.stopPropagation();
      folderMenu(menu, fold);
    };
    head.appendChild(menu);
    head.onclick = () => {
      collapsedMap[fold.folder_id] = !collapsed;
      renderSessions();
    };
    ensureActivateKeys(head);
    frag.appendChild(head);
    if (!collapsed) {
      inFold.forEach((f) => {
        const r = sessionRow(f);
        r.style.paddingLeft = "20px";
        frag.appendChild(r);
      });
    }
  });
  const leftover = ungroupedSessions(ss, folderRows);
  let lastBucket: string | null = null;
  leftover.forEach((f) => {
    const b = t(DATE_BUCKET_KEYS[dateBucketId(f.updated_at, Date.now())]);
    if (b !== lastBucket) {
      lastBucket = b;
      frag.appendChild(el("div", "side-label", b));
    }
    frag.appendChild(sessionRow(f));
  });
  if (sessionsHasMore.value && (sessionPages.value || 1) >= SESSION_MAX_PAGES) {
    frag.appendChild(el("div", "side-label", t("session.loadMoreLimit")));
  } else if (sessionsHasMore.value) {
    const more = el(
      "button",
      "outline-btn small",
      _sessionsLoadingMore.value ? t("common.loading") : t("session.loadMore"),
    );
    more.id = "session-more";
    (more as HTMLButtonElement).disabled = !!_sessionsLoadingMore.value;
    more.style.margin = "10px 8px";
    more.onclick = () => {
      void loadMoreSessions();
    };
    frag.appendChild(more);
  }
  list.appendChild(frag);
}

/** Session folders are removed in v1.0. */
function folderMenu(anchor: HTMLElement, _fold: { folder_id: string; name: string }): void {
  openMenu(anchor, []);
}

export async function assignFolder(_fid: string, _folder_id: string | null): Promise<void> {
  hint(t("folder.move.failed", apiErrorText(new Error("Session folders are not supported in v1.0"))), true);
}
