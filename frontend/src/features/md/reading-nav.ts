/**
 * Reading navigation for long Markdown / rich document previews.
 *
 * Provides two mutually-exclusive navigators on the real scroll container:
 *  - Compact Scroll Progress + section jump bar (mobile / narrow containers)
 *  - Desktop Rail TOC with active heading tracking + jump (wide desktop panes)
 *
 * Strictly one navigator is visible at a time:
 *  1. Within a document shell, only `"compact"` or `"rail"` is rendered active.
 *  2. Across surfaces, a priority coordinator (`modal > dock > messages`) keeps
 *     at most one reading navigator visible when a higher-priority preview opens.
 */

import type { RefObject } from "preact";
import { useEffect } from "preact/hooks";
import { LANG } from "../../i18n/runtime";

export type ReadingNavMode = "compact" | "rail";
export type ReadingNavSurface = "modal" | "dock" | "messages";

export type HeadingEntry = {
  id: string;
  level: number;
  text: string;
  element: HTMLElement;
};

export type ReadingNavOptions = {
  /** Element containing rendered document headings (e.g. `.renderer-markdown`, `.osd-paper`). */
  content: HTMLElement;
  /** Optional outer shell element; defaults to creating/using a `.osd-reading-shell` around `content`. */
  shell?: HTMLElement;
  /** Explicit scroll container override; auto-discovered from real scrollable ancestors when omitted. */
  scrollContainer?: HTMLElement | null;
  /** Surface priority for single-active-nav coordination (`modal > dock > messages`). */
  surface?: ReadingNavSurface;
  /** Minimum heading count required to show reading navigation (default: 2). */
  minHeadings?: number;
  /** AbortSignal tied to the preview lifecycle for automatic cleanup. */
  signal?: AbortSignal;
};

export type ReadingNavHandle = {
  readonly mode: ReadingNavMode;
  readonly headings: readonly HeadingEntry[];
  readonly scrollContainer: HTMLElement;
  readonly shell: HTMLElement;
  readonly activeIndex: number;
  readonly progress: number;
  refresh: () => void;
  jumpTo: (index: number) => void;
  dispose: () => void;
};

const SURFACE_PRIORITY: Record<ReadingNavSurface, number> = {
  messages: 1,
  dock: 2,
  modal: 3,
};

const DESKTOP_RAIL_MIN_WIDTH = 680;
const MOBILE_BREAKPOINT_PX = 900;
const COMPACT_FALLBACK_BAR_HEIGHT = 52;
const COMPACT_BREATHING_PX = 12;
const RAIL_BREATHING_PX = 16;

type ActiveEntry = {
  id: number;
  priority: number;
  setSuppressed: (suppressed: boolean) => void;
  isConnected: () => boolean;
  dispose: () => void;
};

let nextNavId = 1;
let nextHeadingUid = 1;
const activeRegistry: ActiveEntry[] = [];
const attachedByContent = new WeakMap<HTMLElement, ReadingNavHandle>();

function navCopy(key: "tocLabel" | "progressLabel" | "sections" | "top"): string {
  const zh = LANG === "zh";
  if (key === "tocLabel") return zh ? "文档目录" : "Document outline";
  if (key === "progressLabel") return zh ? "阅读进度" : "Reading progress";
  if (key === "sections") return zh ? "章节跳转" : "Jump to section";
  return zh ? "顶部" : "Top";
}

function prefersReducedMotion(): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return false;
  try {
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  } catch {
    return false;
  }
}

function isMobileViewport(): boolean {
  if (typeof window === "undefined") return false;
  if (typeof window.matchMedia === "function") {
    try {
      const mql = window.matchMedia(`(max-width: ${MOBILE_BREAKPOINT_PX}px)`);
      if (mql && typeof mql.matches === "boolean") return mql.matches;
    } catch {
      /* fallback to innerWidth */
    }
  }
  return typeof window.innerWidth === "number" && window.innerWidth > 0 && window.innerWidth <= MOBILE_BREAKPOINT_PX;
}

function reconcileActiveNavs(): void {
  // Drop detached entries first so a wiped DOM container never suppresses a live viewer.
  for (let i = activeRegistry.length - 1; i >= 0; i--) {
    const entry = activeRegistry[i];
    if (entry && !entry.isConnected()) {
      activeRegistry.splice(i, 1);
      entry.dispose();
    }
  }
  let winner: ActiveEntry | null = null;
  for (const entry of activeRegistry) {
    if (!winner || entry.priority > winner.priority || (entry.priority === winner.priority && entry.id > winner.id)) {
      winner = entry;
    }
  }
  for (const entry of activeRegistry) {
    entry.setSuppressed(entry !== winner);
  }
}

function eligibleHeadingText(node: HTMLElement): string | null {
  if (node.hidden) return null;
  if (typeof node.closest === "function" && node.closest(".osd-mermaid-source, [hidden]")) {
    return null;
  }
  const text = (node.textContent || "").replace(/\s+/g, " ").trim();
  return text || null;
}

export function collectHeadings(content: HTMLElement): HeadingEntry[] {
  if (!content || typeof content.querySelectorAll !== "function") return [];
  const raw = Array.from(content.querySelectorAll<HTMLElement>("h1, h2, h3, h4"));
  const entries: HeadingEntry[] = [];
  const uid = nextHeadingUid++;
  for (const node of raw) {
    const text = eligibleHeadingText(node);
    if (!text) continue;
    const level = Math.max(1, Math.min(4, Number(node.tagName.slice(1)) || 2));
    // Headings usually keep their renderer-assigned ids; touch the DOM only
    // when something is actually missing.
    if (!node.id) node.id = `osd-sec-${uid}-${entries.length + 1}`;
    if (!node.classList.contains("osd-nav-heading")) node.classList.add("osd-nav-heading");
    entries.push({ id: node.id, level, text, element: node });
  }
  return entries;
}

export function findScrollContainer(from: HTMLElement): HTMLElement {
  if (typeof from.closest === "function") {
    const known = from.closest<HTMLElement>("#modal-body, .viewer-body, .dock-body, #messages");
    if (known) return known;
  }
  let cur: HTMLElement | null = from.parentElement;
  while (cur && cur !== document.body && cur !== document.documentElement) {
    if (typeof window !== "undefined" && typeof window.getComputedStyle === "function") {
      const oy = window.getComputedStyle(cur).overflowY;
      if (oy === "auto" || oy === "scroll" || oy === "overlay") return cur;
    }
    cur = cur.parentElement;
  }
  return (document.scrollingElement as HTMLElement | null) || document.documentElement || from;
}

function resolveMode(shell: HTMLElement, scrollContainer: HTMLElement): ReadingNavMode {
  if (isMobileViewport()) return "compact";
  const measured =
    (shell.clientWidth > 0 ? shell.clientWidth : 0) ||
    (scrollContainer.clientWidth > 0 ? scrollContainer.clientWidth : 0);
  if (measured > 0 && measured < DESKTOP_RAIL_MIN_WIDTH) return "compact";
  return "rail";
}

function clamp01(value: number): number {
  if (!Number.isFinite(value)) return 0;
  return Math.max(0, Math.min(1, value));
}

function rectOf(el: HTMLElement): { top: number; bottom: number; left: number; right: number; width: number; height: number } {
  if (typeof el.getBoundingClientRect !== "function") {
    return { top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 };
  }
  const r = el.getBoundingClientRect();
  const top = Number(r.top) || 0;
  const height = Number(r.height) || 0;
  const left = Number(r.left) || 0;
  const width = Number(r.width) || 0;
  const bottom = Number.isFinite(Number(r.bottom)) && (Number(r.bottom) !== 0 || height === 0) ? Number(r.bottom) : top + height;
  const right = Number.isFinite(Number(r.right)) && (Number(r.right) !== 0 || width === 0) ? Number(r.right) : left + width;
  return { top, bottom, left, right, width, height };
}

function parseCssPx(value: string | null | undefined): number {
  if (!value) return 0;
  const n = Number.parseFloat(value);
  return Number.isFinite(n) ? n : 0;
}

function isRootScrollContainer(el: HTMLElement): boolean {
  return (
    typeof document !== "undefined" &&
    (el === document.documentElement || el === document.body || el === document.scrollingElement)
  );
}

function getComputedStyleSafe(el: HTMLElement): CSSStyleDeclaration | null {
  if (typeof window === "undefined" || typeof window.getComputedStyle !== "function") return null;
  try {
    return window.getComputedStyle(el);
  } catch {
    return null;
  }
}

/**
 * Measure fixed/sticky top chrome that genuinely overlaps `scrollContainer`'s
 * visible top edge (e.g. fixed page banners, root-viewport `.conv-head`/`.dash-head`,
 * or sticky sub-headers inside `scrollContainer` above `shell`).
 */
function measureChromeOverlap(
  scrollContainer: HTMLElement,
  shell: HTMLElement,
  compactBar: HTMLElement,
): number {
  if (typeof document === "undefined" || typeof document.querySelectorAll !== "function") return 0;
  const rootScroller = isRootScrollContainer(scrollContainer);
  const scRect = rectOf(scrollContainer);
  const scTop = rootScroller ? 0 : scRect.top;
  const scHeight = rootScroller
    ? (typeof window !== "undefined" && Number(window.innerHeight)) || scRect.height || 900
    : scRect.height || Number(scrollContainer.clientHeight) || 900;
  const scWidth = rootScroller
    ? (typeof window !== "undefined" && Number(window.innerWidth)) || scRect.width || 0
    : scRect.width || Number(scrollContainer.clientWidth) || 0;
  const maxChromeHeight = Math.max(160, scHeight * 0.4);

  const candidates = new Set<HTMLElement>();
  const globalSelectors = rootScroller
    ? ".conv-head, .dash-head, .key-banner, #conn-banner, .dock-head, .modal-head, .viewer-head, [data-osd-sticky-chrome]"
    : ".key-banner, #conn-banner, [data-osd-sticky-chrome]";
  for (const el of Array.from(document.querySelectorAll<HTMLElement>(globalSelectors))) {
    candidates.add(el);
  }
  if (typeof scrollContainer.querySelectorAll === "function") {
    for (const el of Array.from(
      scrollContainer.querySelectorAll<HTMLElement>(".bio-summary, .kernel-chips, .osd-dialog-head, [data-osd-sticky-chrome]"),
    )) {
      candidates.add(el);
    }
  }

  let overlap = 0;
  for (const el of candidates) {
    if (!el || el === compactBar || el === shell || el === scrollContainer) continue;
    if (el.hidden) continue;
    if (typeof shell.contains === "function" && shell.contains(el)) continue;
    const cs = getComputedStyleSafe(el);
    if (cs && (cs.display === "none" || cs.visibility === "hidden")) continue;
    const pos = cs?.position || el.style?.position || "";
    const isFixed = pos === "fixed";
    const isSticky = pos === "sticky";
    if (!isFixed && !isSticky) continue;
    if (isSticky && !rootScroller && typeof scrollContainer.contains === "function" && !scrollContainer.contains(el)) {
      continue;
    }

    const r = rectOf(el);
    if (r.height <= 0 || r.height > maxChromeHeight) continue;
    if (scWidth > 0 && r.width > 0 && (r.right <= scRect.left + 1 || r.left >= scRect.left + scWidth - 1)) {
      continue;
    }

    if (r.top <= scTop + 8 && r.bottom > scTop) {
      overlap = Math.max(overlap, r.bottom - scTop);
    } else if (isSticky && typeof scrollContainer.contains === "function" && scrollContainer.contains(el)) {
      const stickyTop = Math.max(0, parseCssPx(cs?.top));
      if (stickyTop <= 24) overlap = Math.max(overlap, stickyTop + r.height);
    }
  }

  return Math.max(0, Math.round(overlap));
}

function measureBarHeight(compactBar: HTMLElement): number {
  const trackEl = compactBar.querySelector?.<HTMLElement>(".osd-progress-track");
  const rowEl = compactBar.querySelector?.<HTMLElement>(".osd-progress-row");
  const barRect = rectOf(compactBar);
  if (trackEl && rowEl) {
    const partsHeight = rectOf(trackEl).height + rectOf(rowEl).height;
    if (partsHeight > 0) return Math.max(partsHeight, barRect.height > 0 && barRect.height <= partsHeight + 8 ? barRect.height : partsHeight);
  }
  if (barRect.height > 0) return barRect.height;
  const offsetH = Number(compactBar.offsetHeight) || 0;
  return offsetH > 0 ? offsetH : COMPACT_FALLBACK_BAR_HEIGHT;
}

export type StickyClearance = {
  chromeOverlap: number;
  barStickyTop: number;
  barHeight: number;
  clearance: number;
};

/**
 * Compute real top clearance required so a jumped-to heading sits completely
 * visible below any overlapping sticky/fixed top chrome and the compact bar.
 */
export function measureTopClearance(
  scrollContainer: HTMLElement,
  shell: HTMLElement,
  compactBar: HTMLElement,
  mode: ReadingNavMode,
): StickyClearance {
  const rootScroller = isRootScrollContainer(scrollContainer);
  const scRect = rectOf(scrollContainer);
  const scTop = rootScroller ? 0 : scRect.top;
  const csSc = getComputedStyleSafe(scrollContainer);
  const scPadTop = !rootScroller ? Math.max(0, parseCssPx(csSc?.paddingTop)) : 0;
  const chromeOverlap = measureChromeOverlap(scrollContainer, shell, compactBar);

  if (mode !== "compact" || compactBar.hidden) {
    return {
      chromeOverlap,
      barStickyTop: chromeOverlap,
      barHeight: 0,
      clearance: Math.ceil(chromeOverlap + RAIL_BREATHING_PX),
    };
  }

  const barHeight = measureBarHeight(compactBar);
  const csBar = getComputedStyleSafe(compactBar);
  const barCssTop = Math.max(0, parseCssPx(csBar?.top || compactBar.style?.top));
  const barRect = rectOf(compactBar);
  const shellRect = rectOf(shell);

  // Predicted sticky resting top edge of compactBar relative to scrollContainer's top.
  let barStickyTop = Math.max(chromeOverlap, barCssTop + scPadTop);

  // If compactBar is visibly stuck right now, honor its real measured position too
  // (captures browser sticky padding-top offsets even if computed styles differ).
  const isVisiblyStuck =
    barRect.height > 0 &&
    shellRect.height > 0 &&
    shellRect.top < barRect.top - 1 &&
    barRect.top >= scTop - 1 &&
    barRect.top <= scTop + barStickyTop + 24;
  if (isVisiblyStuck) {
    barStickyTop = Math.max(barStickyTop, barRect.top - scTop);
  }

  const clearance = Math.ceil(Math.max(chromeOverlap, barStickyTop + barHeight) + COMPACT_BREATHING_PX);
  return { chromeOverlap, barStickyTop, barHeight, clearance };
}

type ScrollMetrics = {
  scRect: ReturnType<typeof rectOf>;
  scTop: number;
  scrollTop: number;
  clientHeight: number;
  scrollHeight: number;
};

function scrollMetrics(scrollContainer: HTMLElement): ScrollMetrics {
  const rootScroller = isRootScrollContainer(scrollContainer);
  const scRect = rectOf(scrollContainer);
  const scTop = rootScroller ? 0 : scRect.top;
  const scrollTop = rootScroller
    ? (typeof window !== "undefined" ? Number(window.scrollY) : 0) || Number(scrollContainer.scrollTop) || 0
    : Number(scrollContainer.scrollTop) || 0;
  const clientHeight = rootScroller
    ? (typeof window !== "undefined" ? Number(window.innerHeight) : 0) || Number(scrollContainer.clientHeight) || scRect.height || 0
    : Number(scrollContainer.clientHeight) || scRect.height || 0;
  const scrollHeight = Number(scrollContainer.scrollHeight) || 0;
  return { scRect, scTop, scrollTop, clientHeight, scrollHeight };
}

function computeProgress(
  scrollContainer: HTMLElement,
  content: HTMLElement,
  surface: ReadingNavSurface,
  clearance: number,
): { progress: number; metrics: ScrollMetrics } {
  const metrics = scrollMetrics(scrollContainer);
  const { scTop, scrollTop, clientHeight, scrollHeight } = metrics;
  let progress = 0;
  if (surface === "messages") {
    const docRect = rectOf(content);
    const hasRect = docRect.height > 0 && clientHeight > 0;
    const docTop = hasRect ? scrollTop + (docRect.top - scTop) : Number(content.offsetTop) || 0;
    const docHeight = hasRect ? docRect.height : Number(content.scrollHeight || content.offsetHeight) || 0;
    const startScroll = Math.max(0, docTop - clearance);
    const span = Math.max(0, docHeight - Math.max(0, clientHeight - clearance));
    if (span > 0) progress = clamp01((scrollTop - startScroll) / span);
    else if (scrollHeight > clientHeight) progress = clamp01(scrollTop / (scrollHeight - clientHeight));
  } else {
    const maxScroll = Math.max(0, scrollHeight - clientHeight);
    progress = maxScroll > 0 ? clamp01(scrollTop / maxScroll) : 0;
  }
  return { progress, metrics };
}

function computeState(
  scrollContainer: HTMLElement,
  content: HTMLElement,
  headings: readonly HeadingEntry[],
  mode: ReadingNavMode,
  surface: ReadingNavSurface,
  clearance: number,
): { progress: number; activeIndex: number } {
  const { progress, metrics } = computeProgress(scrollContainer, content, surface, clearance);
  const { scTop, scrollTop, clientHeight, scrollHeight } = metrics;

  const threshold = clearance + (mode === "compact" ? 16 : 12);
  const rects = headings.map((h) => rectOf(h.element));
  const useRects = rects.some((r) => r.top !== 0 || r.height !== 0);
  const atBottom = scrollHeight > 0 && clientHeight > 0 && scrollTop + clientHeight >= scrollHeight - 4;

  let activeIndex = 0;
  if (atBottom && headings.length > 0 && surface !== "messages") {
    activeIndex = headings.length - 1;
  } else if (useRects) {
    const cut = scTop + threshold;
    for (let i = 0; i < headings.length; i++) {
      if (rects[i]!.top <= cut) activeIndex = i;
      else break;
    }
  } else {
    const cut = scrollTop + threshold;
    for (let i = 0; i < headings.length; i++) {
      const top = Number(headings[i]!.element.offsetTop) || 0;
      if (top <= cut) activeIndex = i;
      else break;
    }
  }

  return { progress, activeIndex };
}

function scrollHeadingIntoView(
  scrollContainer: HTMLElement,
  heading: HTMLElement,
  mode: ReadingNavMode,
  clearance: number,
): void {
  const rootScroller = isRootScrollContainer(scrollContainer);
  // Compact mobile TOC jumps close an overlay menu and land directly on the target heading
  // without a long smooth-scroll lag; desktop rail TOC stays smooth unless reduced-motion is set.
  const behavior: ScrollBehavior = mode === "compact" || prefersReducedMotion() ? "auto" : "smooth";
  const hRect = rectOf(heading);
  const scRect = rectOf(scrollContainer);
  const scTop = rootScroller ? 0 : scRect.top;
  const currentScrollTop = rootScroller
    ? (typeof window !== "undefined" ? Number(window.scrollY) : 0) || Number(scrollContainer.scrollTop) || 0
    : Number(scrollContainer.scrollTop) || 0;
  const hasRects = hRect.top !== 0 || hRect.height !== 0 || scRect.height !== 0;
  const targetTop = Math.max(
    0,
    hasRects
      ? currentScrollTop + (hRect.top - scTop) - clearance
      : (Number(heading.offsetTop) || 0) - clearance,
  );

  if (rootScroller && typeof window !== "undefined" && typeof window.scrollTo === "function") {
    try {
      window.scrollTo({ top: targetTop, behavior });
      return;
    } catch {
      /* fallback below */
    }
  }
  if (typeof scrollContainer.scrollTo === "function") {
    try {
      scrollContainer.scrollTo({ top: targetTop, behavior });
      return;
    } catch {
      /* fallback below */
    }
  }
  scrollContainer.scrollTop = targetTop;
  if (typeof heading.scrollIntoView === "function") {
    try {
      heading.scrollIntoView({ behavior, block: "start" });
    } catch {
      /* jsdom / minimal node */
    }
  }
}

export function attachReadingNav(options: ReadingNavOptions): ReadingNavHandle | null {
  const { content, signal } = options;
  if (typeof document === "undefined" || !content) return null;
  if (typeof content.querySelectorAll !== "function") return null;

  // Clean up any previous nav bound to this exact content root.
  attachedByContent.get(content)?.dispose();

  const minHeadings = options.minHeadings ?? 2;
  const headings = collectHeadings(content);
  if (headings.length < minHeadings) return null;

  const surface: ReadingNavSurface =
    options.surface ??
    (typeof content.closest === "function" && content.closest("#modal-body")
      ? "modal"
      : typeof content.closest === "function" && content.closest("#messages")
        ? "messages"
        : "dock");

  const scrollContainer = options.scrollContainer ?? findScrollContainer(content);

  let shell = options.shell;
  let createdShell = false;
  if (!shell) {
    shell = document.createElement("div");
    shell.className = "osd-reading-shell";
    const parent = content.parentNode;
    if (parent && typeof parent.insertBefore === "function") {
      parent.insertBefore(shell, content);
      shell.appendChild(content);
      createdShell = true;
    } else {
      return null;
    }
  } else {
    shell.classList.add("osd-reading-shell");
  }
  shell.dataset.navSurface = surface;
  content.classList.add("osd-reading-content");

  const minLevel = Math.min(...headings.map((h) => h.level));

  // Compact mobile progress / section navigator
  const compactBar = document.createElement("div");
  compactBar.className = "osd-scroll-progress";
  compactBar.setAttribute("role", "navigation");
  compactBar.setAttribute("aria-label", navCopy("progressLabel"));

  const track = document.createElement("div");
  track.className = "osd-progress-track";
  track.setAttribute("role", "progressbar");
  track.setAttribute("aria-label", navCopy("progressLabel"));
  track.setAttribute("aria-valuemin", "0");
  track.setAttribute("aria-valuemax", "100");
  track.setAttribute("aria-valuenow", "0");

  const fill = document.createElement("div");
  fill.className = "osd-progress-fill";
  track.appendChild(fill);

  const compactRow = document.createElement("div");
  compactRow.className = "osd-progress-row";

  const toggleBtn = document.createElement("button");
  toggleBtn.type = "button";
  toggleBtn.className = "osd-progress-toggle";
  toggleBtn.setAttribute("aria-expanded", "false");
  toggleBtn.setAttribute("aria-haspopup", "true");

  const currentLabel = document.createElement("span");
  currentLabel.className = "osd-progress-current";
  currentLabel.textContent = headings[0]!.text;

  const pctEl = document.createElement("span");
  pctEl.className = "osd-progress-pct";
  pctEl.textContent = "0%";

  const chevron = document.createElement("span");
  chevron.className = "osd-progress-caret";
  chevron.setAttribute("aria-hidden", "true");
  chevron.textContent = "▾";

  toggleBtn.append(currentLabel, pctEl, chevron);
  compactRow.appendChild(toggleBtn);

  const menu = document.createElement("div");
  menu.className = "osd-progress-menu";
  menu.hidden = true;
  const menuList = document.createElement("ol");
  menuList.className = "osd-progress-list";
  const compactButtons: HTMLButtonElement[] = [];

  // Desktop Rail TOC
  const rail = document.createElement("nav");
  rail.className = "osd-rail-toc";
  rail.setAttribute("aria-label", navCopy("tocLabel"));

  const railTitle = document.createElement("div");
  railTitle.className = "osd-rail-title";
  railTitle.textContent = navCopy("tocLabel");
  rail.appendChild(railTitle);

  const railList = document.createElement("ol");
  railList.className = "osd-rail-list";
  const railButtons: HTMLButtonElement[] = [];

  let mode: ReadingNavMode = resolveMode(shell, scrollContainer);
  let activeIndex = 0;
  let progress = 0;
  let menuOpen = false;
  let suppressed = false;
  let disposed = false;
  let rafId = 0;
  let jumpLockIndex = -1;
  let jumpLockUntil = 0;
  let clearanceCache: StickyClearance | null = null;
  let headingObserver: IntersectionObserver | null = null;
  let observedActiveIndex = 0;

  const setMenuOpen = (open: boolean): void => {
    menuOpen = open;
    menu.hidden = !open;
    toggleBtn.setAttribute("aria-expanded", String(open));
  };

  const applyActiveAndProgress = (nextIndex: number, nextProgress: number): void => {
    activeIndex = Math.max(0, Math.min(headings.length - 1, nextIndex));
    progress = clamp01(nextProgress);
    const pct = Math.round(progress * 100);
    track.setAttribute("aria-valuenow", String(pct));
    fill.style.transform = `scaleX(${progress.toFixed(4)})`;
    pctEl.textContent = `${pct}%`;
    currentLabel.textContent = headings[activeIndex]?.text || headings[0]!.text;

    for (let i = 0; i < headings.length; i++) {
      const isCurrent = i === activeIndex;
      const rb = railButtons[i];
      if (rb) {
        rb.classList.toggle("is-active", isCurrent);
        if (isCurrent) rb.setAttribute("aria-current", "location");
        else rb.removeAttribute("aria-current");
      }
      const cb = compactButtons[i];
      if (cb) {
        cb.classList.toggle("is-active", isCurrent);
        if (isCurrent) cb.setAttribute("aria-current", "location");
        else cb.removeAttribute("aria-current");
      }
    }
  };

  const syncStickyMetrics = (): StickyClearance => {
    const metrics = measureTopClearance(scrollContainer, shell!, compactBar, mode);
    if (compactBar.style && typeof compactBar.style.setProperty === "function") {
      compactBar.style.setProperty("--osd-sticky-top", `${metrics.chromeOverlap}px`);
    }
    if (shell!.style && typeof shell!.style.setProperty === "function") {
      shell!.style.setProperty("--osd-nav-offset", `${metrics.clearance}px`);
    }
    return metrics;
  };

  const disconnectHeadingObserver = (): void => {
    headingObserver?.disconnect();
    headingObserver = null;
  };

  // Track the heading at the sticky clearance line with IntersectionObserver so
  // scroll frames only compute progress. Mode/resize/clearance refresh rebuilds
  // the thin observation band.
  const observeHeadings = (clearancePx: number): void => {
    disconnectHeadingObserver();
    if (typeof IntersectionObserver !== "function") return;
    const rootScroller = isRootScrollContainer(scrollContainer);
    const rect = rectOf(scrollContainer);
    const height = rootScroller
      ? (typeof window !== "undefined" && Number(window.innerHeight)) || rect.height || 600
      : rect.height || Number(scrollContainer.clientHeight) || 600;
    const topPad = Math.max(0, Math.round(clearancePx + (mode === "compact" ? 16 : 12)));
    const bottomPad = Math.max(0, Math.round(height - topPad - 1));
    try {
      headingObserver = new IntersectionObserver(
        (entries) => {
          for (const entry of entries) {
            if (!entry.isIntersecting) continue;
            const index = headings.findIndex((entryHeading) => entryHeading.element === entry.target);
            if (index >= 0) observedActiveIndex = index;
          }
        },
        {
          root: rootScroller ? null : scrollContainer,
          rootMargin: `-${topPad}px 0px -${bottomPad}px 0px`,
          threshold: 0,
        },
      );
      headings.forEach((entryHeading) => headingObserver?.observe(entryHeading.element));
    } catch {
      headingObserver = null;
    }
  };

  const refreshClearance = (): StickyClearance => {
    clearanceCache = syncStickyMetrics();
    observeHeadings(clearanceCache.clearance);
    return clearanceCache;
  };

  const currentClearance = (): StickyClearance => clearanceCache ?? refreshClearance();

  const jumpTo = (index: number): void => {
    if (disposed) return;
    const entry = headings[index];
    if (!entry) return;
    setMenuOpen(false);
    const metrics = currentClearance();
    observedActiveIndex = index;
    jumpLockIndex = index;
    jumpLockUntil = mode === "compact" || prefersReducedMotion() ? 0 : performance.now() + 450;
    applyActiveAndProgress(index, progress);
    scrollHeadingIntoView(scrollContainer, entry.element, mode, metrics.clearance);
    if (mode === "compact" || prefersReducedMotion()) {
      measureNow();
    } else {
      scheduleMeasure();
    }
  };

  headings.forEach((entry, index) => {
    const depth = Math.max(0, Math.min(3, entry.level - minLevel));

    const cItem = document.createElement("li");
    const cBtn = document.createElement("button");
    cBtn.type = "button";
    cBtn.className = "osd-nav-item";
    cBtn.dataset.depth = String(depth);
    cBtn.dataset.headingId = entry.id;
    cBtn.textContent = entry.text;
    cBtn.addEventListener("click", () => jumpTo(index));
    cItem.appendChild(cBtn);
    menuList.appendChild(cItem);
    compactButtons.push(cBtn);

    const rItem = document.createElement("li");
    const rBtn = document.createElement("button");
    rBtn.type = "button";
    rBtn.className = "osd-nav-item";
    rBtn.dataset.depth = String(depth);
    rBtn.dataset.headingId = entry.id;
    rBtn.textContent = entry.text;
    rBtn.addEventListener("click", () => jumpTo(index));
    rItem.appendChild(rBtn);
    railList.appendChild(rItem);
    railButtons.push(rBtn);
  });

  menu.appendChild(menuList);
  compactBar.append(track, compactRow, menu);
  rail.appendChild(railList);

  toggleBtn.addEventListener("click", (event) => {
    event.stopPropagation();
    setMenuOpen(!menuOpen);
  });

  const applyVisibility = (): void => {
    shell!.dataset.navMode = mode;
    if (suppressed) shell!.dataset.navSuppressed = "true";
    else delete shell!.dataset.navSuppressed;

    const showCompact = !suppressed && mode === "compact";
    const showRail = !suppressed && mode === "rail";

    compactBar.hidden = !showCompact;
    compactBar.setAttribute("aria-hidden", String(!showCompact));
    rail.hidden = !showRail;
    rail.setAttribute("aria-hidden", String(!showRail));
    if (!showCompact && menuOpen) setMenuOpen(false);
  };

  shell.insertBefore(compactBar, content);
  shell.appendChild(rail);

  const measureNow = (): void => {
    rafId = 0;
    if (disposed) return;
    if (content.isConnected === false) {
      dispose();
      return;
    }
    const nextMode = resolveMode(shell!, scrollContainer);
    if (nextMode !== mode) {
      mode = nextMode;
      applyVisibility();
      clearanceCache = null;
    }
    const metrics = currentClearance();
    let nextActive: number;
    let nextProgress: number;
    if (headingObserver) {
      const computed = computeProgress(scrollContainer, content, surface, metrics.clearance);
      nextProgress = computed.progress;
      nextActive = observedActiveIndex;
      const { scrollTop, clientHeight, scrollHeight } = computed.metrics;
      const atBottom = scrollHeight > 0 && clientHeight > 0 && scrollTop + clientHeight >= scrollHeight - 4;
      if (atBottom && headings.length > 0 && surface !== "messages") nextActive = headings.length - 1;
    } else {
      const next = computeState(scrollContainer, content, headings, mode, surface, metrics.clearance);
      nextActive = next.activeIndex;
      nextProgress = next.progress;
    }
    const keepLocked =
      jumpLockIndex >= 0 &&
      nextActive !== jumpLockIndex &&
      performance.now() < jumpLockUntil;
    if (!keepLocked) {
      jumpLockIndex = -1;
      jumpLockUntil = 0;
    }
    applyActiveAndProgress(keepLocked ? jumpLockIndex : nextActive, nextProgress);
  };

  const scheduleMeasure = (): void => {
    if (disposed || rafId) return;
    if (typeof requestAnimationFrame === "function") {
      rafId = requestAnimationFrame(measureNow);
    } else {
      measureNow();
    }
  };

  const onScroll = (): void => {
    scheduleMeasure();
  };
  const onResize = (): void => {
    clearanceCache = null;
    scheduleMeasure();
  };
  const onDocClick = (event: Event): void => {
    if (!menuOpen) return;
    const target = event.target as Node | null;
    if (target && !compactBar.contains(target)) setMenuOpen(false);
  };
  const onKeyDown = (event: KeyboardEvent): void => {
    if (menuOpen && event.key === "Escape") {
      event.stopPropagation();
      setMenuOpen(false);
      toggleBtn.focus();
    }
  };

  const scrollTarget: EventTarget =
    scrollContainer === document.documentElement || scrollContainer === document.body
      ? window
      : scrollContainer;

  if (typeof scrollTarget.addEventListener === "function") {
    scrollTarget.addEventListener("scroll", onScroll, { passive: true });
  }
  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("resize", onResize, { passive: true });
  }
  if (typeof document.addEventListener === "function") {
    document.addEventListener("click", onDocClick);
    document.addEventListener("keydown", onKeyDown);
  }

  let resizeObserver: ResizeObserver | null = null;
  if (typeof ResizeObserver === "function") {
    try {
      resizeObserver = new ResizeObserver(() => {
        clearanceCache = null;
        scheduleMeasure();
      });
      resizeObserver.observe(shell);
      if (scrollContainer !== shell) resizeObserver.observe(scrollContainer);
    } catch {
      resizeObserver = null;
    }
  }

  const onAbort = (): void => dispose();
  if (signal) {
    if (signal.aborted) {
      // Clean up immediately if already aborted.
      compactBar.remove();
      rail.remove();
      if (createdShell && shell.parentNode) {
        shell.parentNode.insertBefore(content, shell);
        shell.remove();
      }
      return null;
    }
    signal.addEventListener("abort", onAbort, { once: true });
  }

  const entryId = nextNavId++;
  const registryEntry: ActiveEntry = {
    id: entryId,
    priority: SURFACE_PRIORITY[surface],
    setSuppressed: (next) => {
      if (suppressed === next) return;
      suppressed = next;
      applyVisibility();
    },
    isConnected: () => content.isConnected !== false && shell!.isConnected !== false,
    dispose: () => dispose(),
  };

  const dispose = (): void => {
    if (disposed) return;
    disposed = true;
    if (rafId && typeof cancelAnimationFrame === "function") cancelAnimationFrame(rafId);
    rafId = 0;
    if (typeof scrollTarget.removeEventListener === "function") {
      scrollTarget.removeEventListener("scroll", onScroll);
    }
    if (typeof window !== "undefined" && typeof window.removeEventListener === "function") {
      window.removeEventListener("resize", onResize);
    }
    if (typeof document.removeEventListener === "function") {
      document.removeEventListener("click", onDocClick);
      document.removeEventListener("keydown", onKeyDown);
    }
    resizeObserver?.disconnect();
    resizeObserver = null;
    disconnectHeadingObserver();
    signal?.removeEventListener("abort", onAbort);
    compactBar.remove();
    rail.remove();
    content.classList.remove("osd-reading-content");
    if (createdShell && shell?.parentNode) {
      shell.parentNode.insertBefore(content, shell);
      shell.remove();
    } else if (shell) {
      delete shell.dataset.navMode;
      delete shell.dataset.navSurface;
      delete shell.dataset.navSuppressed;
      if (shell.style && typeof shell.style.removeProperty === "function") {
        shell.style.removeProperty("--osd-nav-offset");
      }
    }
    if (attachedByContent.get(content) === handle) attachedByContent.delete(content);
    const idx = activeRegistry.indexOf(registryEntry);
    if (idx >= 0) activeRegistry.splice(idx, 1);
    reconcileActiveNavs();
  };

  const handle: ReadingNavHandle = {
    get mode() {
      return mode;
    },
    headings,
    scrollContainer,
    shell,
    get activeIndex() {
      return activeIndex;
    },
    get progress() {
      return progress;
    },
    refresh: () => measureNow(),
    jumpTo,
    dispose,
  };

  attachedByContent.set(content, handle);
  activeRegistry.push(registryEntry);
  applyVisibility();
  reconcileActiveNavs();
  measureNow();

  return handle;
}

/** Preact hook to bind ReadingNav onto a rendered Markdown / rich-document container. */
export function useReadingNav(
  contentRef: RefObject<HTMLElement>,
  deps: readonly unknown[],
  options: {
    shellRef?: RefObject<HTMLElement>;
    surface?: ReadingNavSurface;
    minHeadings?: number;
    enabled?: boolean;
  } = {},
): void {
  const { shellRef, surface = "dock", minHeadings = 2, enabled = true } = options;
  useEffect(() => {
    if (!enabled) return;
    const content = contentRef.current;
    if (!content) return;
    const handle = attachReadingNav({
      content,
      shell: shellRef?.current ?? undefined,
      surface,
      minHeadings,
    });
    return () => handle?.dispose();
  }, [enabled, surface, minHeadings, ...deps]);
}

/** Dispose any reading navigator attached to `content`. */
export function disposeReadingNav(content: HTMLElement | null | undefined): void {
  if (!content) return;
  attachedByContent.get(content)?.dispose();
}

let activeMessagesNav: { content: HTMLElement; handle: ReadingNavHandle } | null = null;

/**
 * Cheap no-write check that the cached `#messages` navigator is still pointed
 * at what a fresh scan would pick: the last non-stopped assistant row with a
 * settled `.md`, whose heading count and boundary heading elements are
 * unchanged. Any mismatch falls through to the full dispose + re-attach scan.
 */
function cachedMessagesNavCurrent(
  cached: { content: HTMLElement; handle: ReadingNavHandle },
  scroller: HTMLElement,
): boolean {
  const { content, handle } = cached;
  if (content.isConnected === false || typeof content.querySelectorAll !== "function") return false;
  const row = handle.shell;
  if (!row || row.isConnected === false || content.parentElement !== row) return false;
  if (row.classList?.contains?.("turn-stopped")) return false;

  const rows = scroller.querySelectorAll<HTMLElement>(".msg.assistant");
  let reached = false;
  for (let i = rows.length - 1; i >= 0; i--) {
    const node = rows[i];
    if (!node || node.classList?.contains?.("turn-stopped")) continue;
    const md =
      (node.querySelector?.(":scope > .md") as HTMLElement | null) ??
      (node.querySelector?.(".md") as HTMLElement | null);
    if (!md || md.classList?.contains?.("is-streaming") || md.classList?.contains?.("cursor")) continue;
    if (node !== row || md !== content) return false;
    reached = true;
    break;
  }
  if (!reached) return false;

  const previous = handle.headings;
  const fresh = Array.from(content.querySelectorAll<HTMLElement>("h1, h2, h3, h4")).filter(
    (h) => eligibleHeadingText(h) !== null,
  );
  if (fresh.length !== previous.length) return false;
  for (let i = 0; i < fresh.length; i++) {
    if (fresh[i] !== previous[i]!.element) return false;
    if (eligibleHeadingText(fresh[i]!) !== previous[i]!.text) {
      return false;
    }
  }
  const textLen = (content.textContent || "").trim().length;
  return fresh.length >= 3 || (fresh.length >= 2 && textLen >= 600);
}

/**
 * Attach or reconcile the single reading navigator for `#messages`.
 * Targets the latest finished long assistant report (`>= 3` headings, or `>= 2`
 * headings with `>= 600` non-whitespace chars), using `#messages` as the real
 * scroll container and keeping `.md` as a direct child of `.msg.assistant`
 * (preserving `:scope > .md` selectors used by research citations and candidate swap).
 */
export function syncMessagesReadingNav(
  host: ParentNode | null | undefined = typeof document !== "undefined" ? document.getElementById("messages") : null,
): ReadingNavHandle | null {
  if (!host || typeof host.querySelectorAll !== "function") return null;
  const scroller = host as HTMLElement;
  if (scroller.isConnected === false) return null;

  // Incremental updates usually leave the target unchanged; skip the scan and
  // the dispose/attach thrashing when the cached navigator still matches.
  const cached = activeMessagesNav;
  if (cached && cachedMessagesNavCurrent(cached, scroller)) {
    cached.handle.refresh();
    return cached.handle;
  }

  const rows = Array.from(scroller.querySelectorAll<HTMLElement>(".msg.assistant"));
  let targetMsg: HTMLElement | null = null;
  let targetMd: HTMLElement | null = null;

  for (let i = rows.length - 1; i >= 0; i--) {
    const row = rows[i];
    if (!row || row.classList?.contains?.("turn-stopped")) continue;
    const md =
      (row.querySelector?.(":scope > .md") as HTMLElement | null) ??
      (row.querySelector?.(".md") as HTMLElement | null);
    if (!md) continue;
    if (md.classList?.contains?.("is-streaming") || md.classList?.contains?.("cursor")) continue;
    const headings = collectHeadings(md);
    const textLen = (md.textContent || "").trim().length;
    if (headings.length >= 3 || (headings.length >= 2 && textLen >= 600)) {
      targetMsg = row;
      targetMd = md;
      break;
    }
  }

  if (!targetMsg || !targetMd) {
    activeMessagesNav?.handle.dispose();
    activeMessagesNav = null;
    return null;
  }

  activeMessagesNav?.handle.dispose();
  activeMessagesNav = null;

  const handle = attachReadingNav({
    content: targetMd,
    shell: targetMsg,
    scrollContainer: scroller,
    surface: "messages",
    minHeadings: 2,
  });
  if (handle) activeMessagesNav = { content: targetMd, handle };
  return handle;
}

/** Test seam: dispose every active reading navigator. */
export function resetReadingNavs(): void {
  activeMessagesNav = null;
  while (activeRegistry.length) {
    activeRegistry[activeRegistry.length - 1]?.dispose();
  }
}
