/**
 * ⌘K command palette. Port of app.js:10940-11057.
 *
 * Artifact hits follow M-03: open the owning session, then openViewer at the
 * exact version when `version_id` is present (never silently drop it). If
 * F-17 has not yet assigned `openViewer`, open the Files tab and leave a
 * TODO — B-06 is in this tree, the viewer is not.
 */

import { cycleTheme, themeIsDark } from "../theme/theme";
import { LANG, t } from "../../i18n/runtime";
import { dockArtifact } from "../../stores/artifacts";
import { skillsCatalog } from "../../stores/customize";
import { currentId } from "../../stores/session";
import { openTabs } from "../../stores/ui";
import { artifactTabKey } from "../artifacts/cache";
import type { ArtifactRow } from "../artifacts/types";
import { syncSlidingGroup } from "../motion/sliding";
import { api } from "./api";
import { $, el, grow, icon } from "./dom";
import { hostFn, invokeHost, isReady } from "./host";
import { anyModalOpen } from "./modal";
import { loadSkillsCatalog } from "../autocomplete/catalog";

export type PaletteItem = {
  group: string;
  label: string;
  sub?: string;
  icon?: string;
  run: () => void;
};

export type PaletteState = {
  open: boolean;
  items: PaletteItem[];
  idx: number;
  el: HTMLElement | null;
  listEl: HTMLElement | null;
  gen: number;
  /** The latest query's skills + /search read, while it is in flight. */
  pending: Promise<void> | null;
  debounceTimer: ReturnType<typeof setTimeout> | null;
  flushRemote: (() => void) | null;
};

/** app.js:10940 */
export const PAL: PaletteState = {
  open: false,
  items: [],
  idx: 0,
  el: null,
  listEl: null,
  gen: 0,
  pending: null,
  debounceTimer: null,
  flushRemote: null,
};

export function isPaletteOpen(): boolean {
  return PAL.open;
}

type SkillRow = { name?: string; displayName?: string; description?: string };
type SessionHit = { id: string; name?: string; task_summary?: string; project_id?: string | null };
type ArtifactHit = {
  id?: string;
  artifact_id?: string;
  filename?: string;
  content_type?: string;
  root_frame_id?: string | null;
  project_id?: string | null;
  version_id?: string | null;
  latest_version_id?: string | null;
};

/** M-03 query `?artifact={id}&version_id={vid}`: the Files lane's one parser. */
export { parseArtifactDeepLink as parseArtifactQuery } from "../artifacts/deeplink";

/**
 * M-03 palette artifact hit: session first, then exact-version viewer.
 * `version_id` is forwarded as-is; it is never rewritten to latest here.
 *
 * TODO(F-17): when `openViewer` is assigned, it must refuse silent-latest
 * if `version_id` is set and show stale/not-found when that version is gone.
 */
export function openPaletteArtifact(hit: ArtifactHit): void {
  closePalette();
  const id = String(hit.id || hit.artifact_id || "");
  if (!id) return;
  const view = {
    id,
    filename: hit.filename || "",
    content_type: hit.content_type || "",
    root_frame_id: hit.root_frame_id || null,
    project_id: hit.project_id || null,
    // Exact version when the search row carries one. Do not drop this field.
    ...(hit.version_id ? { version_id: hit.version_id } : {}),
    ...(hit.latest_version_id ? { latest_version_id: hit.latest_version_id } : {}),
  };
  const go = (): void => {
    const openViewer = hostFn("openViewer");
    if (isReady(openViewer)) {
      openViewer(view);
      return;
    }
    // F-17 viewer not mounted yet. Open Files so the hit is not dropped.
    const setActiveTab = hostFn("setActiveTab");
    if (isReady(setActiveTab)) setActiveTab("files");
  };
  const openConversation = hostFn("openConversation");
  const frameId = hit.root_frame_id;
  if (frameId && isReady(openConversation) && frameId !== currentId.value) {
    // A session that failed to open has nothing to show the hit in; the
    // rejection is handled here rather than surfacing as an unhandled one.
    void Promise.resolve(openConversation(frameId, hit.project_id || null)).then(go, () => undefined);
    return;
  }
  go();
}

/** app.js:10963-10972 */
export function palActions(): PaletteItem[] {
  return [
    {
      group: t("palette.group.commands"),
      label: t("palette.action.newSession"),
      icon: "plus",
      run: () => {
        closePalette();
        invokeHost(hostFn("newSession"));
      },
    },
    {
      group: t("palette.group.commands"),
      label: t("palette.action.newProject"),
      icon: "plus",
      run: () => {
        closePalette();
        invokeHost(hostFn("openProjectModal"));
      },
    },
    {
      group: t("palette.group.commands"),
      label: t("palette.action.openNotebook"),
      icon: "notebook",
      run: () => {
        closePalette();
        invokeHost(hostFn("setActiveTab"), "notebook");
      },
    },
    {
      group: t("palette.group.commands"),
      label: t("palette.action.customize"),
      icon: "sliders",
      run: () => {
        closePalette();
        invokeHost(hostFn("openCust"));
      },
    },
    {
      group: t("palette.group.commands"),
      label: t("theme.toggle"),
      icon: themeIsDark() ? "sun" : "moon",
      run: () => {
        closePalette();
        cycleTheme();
      },
    },
    {
      group: t("palette.group.commands"),
      label: t("palette.action.backHome"),
      icon: "arrow-left",
      run: () => {
        closePalette();
        invokeHost(hostFn("showDashboard"));
      },
    },
    ...workbenchCommands(),
  ];
}

function workbenchCommands(): PaletteItem[] {
  const items: PaletteItem[] = [];
  const current = dockArtifact.value as ArtifactRow | null;
  if (current) {
    if (!current._exactVersion) {
      items.push({
        group: t("palette.group.commands"),
        label: LANG === "zh" ? "切换预览锁定 / 跟随最新" : "Toggle Follow-latest / Pinned preview",
        icon: "clock",
        run: () => {
          closePalette();
          invokeHost(hostFn("toggleFollowLatest"));
        },
      });
    }
    if (current.version_id) {
      items.push({
        group: t("palette.group.commands"),
        label: LANG === "zh" ? "对比当前产物的历史版本" : "Compare artifact versions",
        icon: "layers",
        run: () => {
          closePalette();
          invokeHost(hostFn("compareCurrentArtifact"));
        },
      });
    }
    items.push({
      group: t("palette.group.commands"),
      label: LANG === "zh" ? "切换双栏分屏预览" : "Toggle split preview canvas",
      icon: "columns",
      run: () => {
        closePalette();
        invokeHost(hostFn("toggleSplitCanvas"));
      },
    });
  }
  items.push(
    {
      group: t("palette.group.commands"),
      label: LANG === "zh" ? "打开审校与核验面板" : "Open Review & verification pane",
      icon: "shield",
      run: () => {
        closePalette();
        invokeHost(hostFn("setActiveTab"), "osd-review");
      },
    },
    {
      group: t("palette.group.commands"),
      label: LANG === "zh" ? "打开文档编辑与审阅面板" : "Open Documents pane",
      icon: "file-text",
      run: () => {
        closePalette();
        invokeHost(hostFn("setActiveTab"), "osd-docs");
      },
    },
  );
  return items;
}

function openTabItems(q: string): PaletteItem[] {
  const tabs = (openTabs.value as ArtifactRow[]) || [];
  if (!tabs.length) return [];
  const group = LANG === "zh" ? "已打开标签" : "Open tabs";
  return tabs
    .filter((tab) => {
      if (!tab) return false;
      const name = String(tab.filename || tab.id || "").toLowerCase();
      const ver = String(tab.version_id || "").toLowerCase();
      return !q || name.includes(q) || ver.includes(q);
    })
    .slice(0, 8)
    .map((tab) => {
      const label = String(tab.filename || tab.id || "artifact");
      const sub = tab._exactVersion && tab.version_id ? String(tab.version_id) : undefined;
      return {
        group,
        label,
        ...(sub ? { sub } : {}),
        icon: "file",
        run: () => {
          closePalette();
          dockArtifact.value = tab;
          invokeHost(hostFn("setActiveTab"), artifactTabKey(tab));
        },
      };
    });
}

/** app.js:11041 */
export function openPalette(): void {
  if (PAL.open) return;
  PAL.open = true;
  const ov = el("div", "palette-ov");
  const box = el("div", "palette");
  const inp = el("input", "palette-input") as HTMLInputElement;
  inp.placeholder = t("palette.searchPlaceholder");
  inp.spellcheck = false;
  const list = el("div", "palette-list");
  const foot = el(
    "div",
    "palette-foot",
    LANG === "zh" ? "↑↓ 选择 · Enter 执行 · Esc 关闭" : "↑↓ Navigate · Enter Run · Esc Close",
  );
  box.appendChild(inp);
  box.appendChild(list);
  box.appendChild(foot);
  ov.appendChild(box);
  document.body.appendChild(ov);
  PAL.el = ov;
  PAL.listEl = list;
  ov.onclick = (e) => {
    if (e.target === ov) closePalette();
  };
  inp.addEventListener("input", () => {
    void palSearch(inp.value, { debounceMs: 150 });
  });
  inp.addEventListener("keydown", (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === "Escape") {
      e.preventDefault();
      closePalette();
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      PAL.idx = Math.min(PAL.idx + 1, PAL.items.length - 1);
      palRender();
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      PAL.idx = Math.max(PAL.idx - 1, 0);
      palRender();
    } else if (e.key === "Enter") {
      e.preventDefault();
      void palEnter();
    }
  });
  void palSearch("");
  inp.focus();
}

/**
 * Enter acts on the current query's list. When the query has no local match
 * yet, wait for its own results rather than pick from an older list.
 */
export async function palEnter(): Promise<void> {
  const gen = PAL.gen;
  if (!PAL.items.length) {
    if (PAL.flushRemote) PAL.flushRemote();
    if (PAL.pending) {
      await PAL.pending;
      if (!PAL.open || gen !== PAL.gen) return;
    }
  }
  palPick(PAL.idx);
}

/** app.js:11062 */
export function closePalette(): void {
  if (PAL.debounceTimer !== null) {
    clearTimeout(PAL.debounceTimer);
    PAL.debounceTimer = null;
  }
  PAL.flushRemote = null;
  if (PAL.el) PAL.el.remove();
  PAL.el = null;
  PAL.listEl = null;
  PAL.open = false;
  PAL.items = [];
  PAL.idx = 0;
  PAL.pending = null;
}

export function resetPalette(): void {
  closePalette();
  PAL.gen = 0;
}

function skillItems(q: string, sk: SkillRow[]): PaletteItem[] {
  return sk
    .filter(
      (s) =>
        !q ||
        (s.name || "").toLowerCase().includes(q) ||
        (s.displayName || "").toLowerCase().includes(q),
    )
    .slice(0, 6)
    .map((s) => ({
      group: t("palette.group.skills"),
      label: s.displayName || s.name || "",
      sub: s.description || "",
      icon: "sparkles",
      run: () => {
        closePalette();
        const c = $("#composer") as HTMLTextAreaElement | null;
        if (c) {
          c.value = (c.value ? c.value + " " : "") + "/" + s.name + " ";
          c.focus();
          grow();
        }
      },
    }));
}

/** app.js:11015-11041 */
export async function palSearch(
  query: string,
  opts?: { debounceMs?: number },
): Promise<void> {
  const q = (query || "").trim().toLowerCase();
  const gen = (PAL.gen = (PAL.gen || 0) + 1);
  if (PAL.debounceTimer !== null) {
    clearTimeout(PAL.debounceTimer);
    PAL.debounceTimer = null;
  }
  PAL.flushRemote = null;
  const items: PaletteItem[] = [];
  palActions().forEach((a) => {
    if (!q || a.label.toLowerCase().includes(q)) items.push(a);
  });
  items.push(...openTabItems(q));
  const cached = skillsCatalog.value as SkillRow[] | null;
  if (cached) items.push(...skillItems(q, cached));
  // This query's local matches show at once. The list used to keep the
  // previous query's rows until /search answered, and Enter picked from
  // them: "cust" + Enter created an empty session instead of opening
  // settings. The rows this query still waits on are appended below.
  const remote = !!q || !cached;
  PAL.items = items.slice();
  PAL.idx = 0;
  PAL.pending = null;
  if (PAL.items.length || !remote) palRender();
  else if (PAL.listEl) PAL.listEl.replaceChildren();
  if (!remote) return;
  const debounceMs = opts?.debounceMs ?? 0;
  if (debounceMs > 0 && q) {
    let started = false;
    let resolveDeferred!: () => void;
    const deferred = new Promise<void>((resolve) => {
      resolveDeferred = resolve;
    });
    const startNow = (): void => {
      if (started) return;
      started = true;
      if (PAL.debounceTimer !== null) {
        clearTimeout(PAL.debounceTimer);
        PAL.debounceTimer = null;
      }
      if (PAL.flushRemote === startNow) PAL.flushRemote = null;
      if (gen !== PAL.gen || !PAL.open) {
        resolveDeferred();
        return;
      }
      void palSearchRemote(q, gen, items, !cached).finally(() => {
        if (PAL.pending === deferred) PAL.pending = null;
        resolveDeferred();
      });
    };
    PAL.pending = deferred;
    PAL.flushRemote = startNow;
    PAL.debounceTimer = setTimeout(startNow, debounceMs);
    await deferred;
    return;
  }
  const pending = palSearchRemote(q, gen, items, !cached);
  PAL.pending = pending;
  await pending;
  if (PAL.pending === pending) PAL.pending = null;
}

type TranscriptHit = {
  id?: number | string;
  session_id?: string;
  seq?: number;
  text?: string;
};

async function palSearchRemote(
  q: string,
  gen: number,
  items: PaletteItem[],
  loadSkills: boolean,
): Promise<void> {
  // The shared loader stores nothing on a failed read, so the next open
  // retries; this query just shows no skill rows.
  if (loadSkills) items.push(...skillItems(q, await loadSkillsCatalog().catch((): SkillRow[] => [])));
  if (q) {
    try {
      const r = (await api("/search?q=" + encodeURIComponent(q))) as {
        sessions?: SessionHit[];
        artifacts?: ArtifactHit[];
        items?: TranscriptHit[];
      };
      const seenSessionIds = new Set<string>();
      (r.sessions || []).slice(0, 8).forEach((s) => {
        if (s.id) seenSessionIds.add(s.id);
        items.push({
          group: t("conv.title.default"),
          label: s.name || s.task_summary || t("conv.title.default"),
          icon: "message-square",
          run: () => {
            closePalette();
            invokeHost(hostFn("openConversation"), s.id, s.project_id || null);
          },
        });
      });
      (r.artifacts || []).slice(0, 8).forEach((a) =>
        items.push({
          group: t("palette.group.artifacts"),
          label: a.filename || "",
          sub: a.content_type || "",
          icon: "file",
          run: () => openPaletteArtifact(a),
        }),
      );
      (r.items || []).slice(0, 8).forEach((it) => {
        if (!it.session_id || !it.text) return;
        if (seenSessionIds.has(it.session_id)) return;
        const preview = it.text.replace(/\s+/g, " ").trim().slice(0, 96);
        if (!preview) return;
        const sid = it.session_id;
        items.push({
          group: LANG === "zh" ? "对话记录" : "Transcript",
          label: preview,
          icon: "message-square",
          run: () => {
            closePalette();
            invokeHost(hostFn("openConversation"), sid, null);
          },
        });
      });
    } catch {
      /* search is best-effort */
    }
  }
  if (gen !== PAL.gen) return;
  // The local rows are a prefix of `items`, so a highlight moved with the
  // arrow keys while this was in flight still points at the same row.
  PAL.items = items;
  PAL.idx = Math.min(PAL.idx, Math.max(0, items.length - 1));
  palRender();
}

/** app.js:11043-11056 */
export function palRender(): void {
  const list = PAL.listEl;
  if (!list) return;
  list.replaceChildren();
  if (!PAL.items.length) {
    list.appendChild(el("div", "palette-empty", t("palette.empty")));
    return;
  }
  let lastGroup: string | null = null;
  PAL.items.forEach((it, i) => {
    if (it.group !== lastGroup) {
      lastGroup = it.group;
      list.appendChild(el("div", "palette-group", it.group));
    }
    const row = el("div", "palette-item" + (i === PAL.idx ? " on" : ""));
    if (it.icon) {
      const ic = el("span", "pi-ic");
      ic.innerHTML = icon(it.icon, 15);
      row.appendChild(ic);
    }
    const txt = el("div", "pi-txt");
    txt.appendChild(el("div", "pi-label", it.label));
    if (it.sub) txt.appendChild(el("div", "pi-sub", it.sub));
    row.appendChild(txt);
    row.onmouseenter = () => {
      PAL.idx = i;
      [...list.querySelectorAll(".palette-item")].forEach((x) => x.classList.remove("on"));
      row.classList.add("on");
    };
    row.onclick = () => palPick(i);
    list.appendChild(row);
  });
  syncSlidingGroup(list, ".palette-item.on");
}

/** app.js:11057 */
export function palPick(i: number): void {
  const it = PAL.items[i];
  if (!it || !it.run) return;
  closePalette();
  it.run();
}

/** app.js:13370-13373 — ⌘K / Ctrl-K. */
export function handlePaletteHotkey(e: KeyboardEvent): boolean {
  if (!(e.metaKey || e.ctrlKey) || (e.key !== "k" && e.key !== "K")) return false;
  if (PAL.open) {
    e.preventDefault();
    closePalette();
    return true;
  }
  if (anyModalOpen()) return true;
  e.preventDefault();
  openPalette();
  return true;
}

export function bindPaletteButton(): void {
  const btn = $("#search-btn");
  if (btn) btn.addEventListener("click", () => openPalette());
}
