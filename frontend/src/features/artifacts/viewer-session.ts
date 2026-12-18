/**
 * Per-pane live-preview session registry (Wave 3A).
 *
 * A `ViewerHost` (viewer-core) owns exactly one pane — the dock's primary
 * viewer, a split-canvas pane — and this module owns their lifetimes. It
 * renders nothing itself: callers hand it a `resolveRenderer`, live version
 * updates arrive through `notifyViewerVersion`, and the host does the
 * off-screen mount / atomic commit dance.
 *
 * The commit adapter below carries scroll position and the nearest Markdown
 * heading anchor across every swap, so a same-artifact version update never
 * jumps the reader back to the top. A pinned or dirty pane (annotation
 * draft, version compare, editor) keeps the on-screen view while the update
 * queues as pending; `applyViewerPending` swaps it in on request.
 *
 * Headless / minimal-DOM callers (Node tests, fake nodes) never get a host:
 * `domCapablePane` refuses, and the callers keep their synchronous render
 * fallbacks.
 */

import { artifactRendererVersion, artifactTabKey } from "./cache";
import { ViewerHost, createBrowserDomAdapter } from "./viewer-core/viewer_host.mjs";
import type {
  ApplyResult,
  DomAdapter,
  FollowMode,
  NormalizedViewerTarget,
  RendererInstance,
  ViewerClock,
  ViewerSnapshot,
  ViewerTarget,
} from "./viewer-core/viewer_host.mjs";
import type { ArtifactRow } from "./types";

export type { FollowMode, ViewerSnapshot } from "./viewer-core/viewer_host.mjs";

/** The dock's single primary viewer pane. */
export const PRIMARY_PANE = "dock-viewer";
/** The split-canvas second pane, mounted inside `#dock-viewer` when split on. */
export const SPLIT_PANE = "dock-viewer-split";

/** The split pane element lives inside the primary pane, so it must match first. */
const PANE_IDS = [SPLIT_PANE, PRIMARY_PANE] as const;

type PaneEntry = {
  host: ViewerHost;
  container: unknown;
};

const panes = new Map<string, PaneEntry>();

export type GetViewerHostOptions = {
  /** Override the DOM adapter (tests, memory stages). */
  dom?: DomAdapter;
  clock?: Partial<ViewerClock>;
  /** Trailing live-update throttle window; the core default is 1200 ms. */
  throttleMs?: number;
  onError?: (err: unknown, target: NormalizedViewerTarget | null) => void;
};

/** Can this element host a ViewerHost in this environment? */
export function domCapablePane(node: unknown): node is HTMLElement {
  if (!node || typeof node !== "object") return false;
  const candidate = node as Partial<HTMLElement>;
  if (typeof candidate.querySelector !== "function") return false;
  if (typeof candidate.appendChild !== "function") return false;
  if (typeof document === "undefined" || typeof document.createElement !== "function") return false;
  return true;
}

function wrapScrollKeepingAdapter(dom: DomAdapter): DomAdapter {
  return {
    createStage: (container) => dom.createStage(container),
    commitStage: (container, stage) => {
      const saved = capturePaneScroll(container);
      dom.commitStage(container, stage);
      restorePaneScroll(container, saved);
    },
    clear: (container) => dom.clear(container),
    disposeStage: (stage) => dom.disposeStage(stage),
  };
}

/**
 * One host per pane. A new container for the same pane means the caller
 * rebuilt the pane's body element: the stale host is destroyed (running its
 * registered cleanups) and a fresh one mounts on the new container.
 */
function browserOffscreenParent(): Element | null {
  if (typeof document === "undefined" || typeof document.createElement !== "function") return null;
  const body = (document as unknown as { body?: Element | null }).body;
  if (!body || typeof (body as Partial<HTMLElement>).appendChild !== "function") return null;
  try {
    const sample = document.createElement("div") as unknown as { style?: unknown };
    return sample && typeof sample.style === "object" && sample.style !== null ? body : null;
  } catch {
    return null;
  }
}

export function getViewerHost(
  paneId: string,
  container: unknown,
  resolveRenderer: (rendererId: string) => RendererInstance | Promise<RendererInstance> | null | undefined,
  options: GetViewerHostOptions = {},
): ViewerHost | null {
  if (!paneId || container === null || container === undefined) return null;
  const existing = panes.get(paneId);
  if (existing && existing.container === container && !existing.host.destroyed) return existing.host;
  if (existing) destroyViewerHost(paneId);
  let dom = options.dom ?? null;
  if (!dom) {
    if (!domCapablePane(container)) return null;
    try {
      const offscreenParent = browserOffscreenParent();
      dom = createBrowserDomAdapter(document, offscreenParent ? { offscreenParent } : {});
    } catch {
      return null;
    }
  }
  // Every adapter — browser or injected — carries scroll across commits.
  const host = new ViewerHost({
    paneId,
    container,
    resolveRenderer: resolveRenderer as (rendererId: string) => RendererInstance | Promise<RendererInstance>,
    dom: wrapScrollKeepingAdapter(dom),
    ...(options.clock ? { clock: options.clock } : {}),
    ...(options.throttleMs !== undefined ? { throttleMs: options.throttleMs } : {}),
    ...(options.onError ? { onError: options.onError } : {}),
  });
  panes.set(paneId, { host, container });
  return host;
}

export function viewerHostMounted(paneId: string): boolean {
  const entry = panes.get(paneId);
  return !!entry && !entry.host.destroyed;
}

export function viewerSnapshot(paneId: string): ViewerSnapshot | null {
  const entry = panes.get(paneId);
  return entry && !entry.host.destroyed ? entry.host.getSnapshot() : null;
}

/** Build the host target for an artifact row at its currently-known version. */
export function artifactViewerTarget(a: ArtifactRow, rendererId: string, locator?: unknown): ViewerTarget {
  return {
    artifactId: a.id,
    tabKey: artifactTabKey(a),
    versionId: (a._exactVersion ? a.version_id : artifactRendererVersion(a)) || null,
    checksum: typeof a.checksum === "string" ? a.checksum : null,
    rendererId: rendererId || "download",
    ...(locator !== undefined ? { locator } : {}),
    meta: { artifact: a },
  };
}

function artifactVersion(artifact: Record<string, unknown>): string | null {
  const version = artifact.version_id || artifact.latest_version_id;
  return typeof version === "string" && version ? version : null;
}

export type NotifyViewerResult = "handled" | "no-host";

/**
 * Feed a live version notification to every pane currently showing the
 * artifact (primary dock and split). Same version/checksum is a no-op inside
 * the host; a pinned or dirty pane queues it as pending instead of applying.
 * `"no-host"` tells the caller to fall back to its full repaint.
 */
export function notifyViewerVersion(artifact: Record<string, unknown> | ArtifactRow | null | undefined): NotifyViewerResult {
  if (!artifact || typeof artifact !== "object") return "no-host";
  const record = artifact as Record<string, unknown>;
  const aid = record.id || record.artifact_id;
  if (typeof aid !== "string" || !aid) return "no-host";
  const versionId = artifactVersion(record);
  const checksum = typeof record.checksum === "string" ? record.checksum : null;
  let handled = false;
  for (const [paneId, entry] of [...panes]) {
    if (entry.host.destroyed) {
      panes.delete(paneId);
      continue;
    }
    const committed = entry.host.getSnapshot().committedTarget;
    if (!committed || committed.artifactId !== aid) continue;
    const outcome = entry.host.notifyVersion({
      artifactId: aid,
      tabKey: committed.tabKey,
      versionId,
      checksum,
      rendererId: committed.rendererId,
      locator: committed.locator,
      meta: { ...committed.meta, liveUpdate: true },
    });
    if (outcome !== "ignored") handled = true;
  }
  return handled ? "handled" : "no-host";
}

/** Which dock pane owns this node? The split pane nests inside the primary one. */
export function viewerPaneIdOf(node: unknown): string | null {
  if (!node || typeof node !== "object") return null;
  const candidate = node as Element;
  if (typeof candidate.closest !== "function") return null;
  try {
    for (const paneId of PANE_IDS) {
      if (candidate.closest("#" + paneId)) return paneId;
    }
  } catch {
    return null;
  }
  return null;
}

/** Mark the pane owning `node` (or `paneId`) dirty: live updates queue as pending. */
export function setViewerPaneDirty(nodeOrPaneId: Element | string | null | undefined, dirty: boolean): void {
  const paneId = typeof nodeOrPaneId === "string"
    ? (PANE_IDS as readonly string[]).includes(nodeOrPaneId) ? nodeOrPaneId : null
    : viewerPaneIdOf(nodeOrPaneId);
  if (!paneId) return;
  panes.get(paneId)?.host.setDirty(dirty);
}

export function setViewerFollowMode(paneId: string, mode: FollowMode): void {
  const entry = panes.get(paneId);
  if (!entry || entry.host.destroyed) return;
  entry.host.setFollowMode(mode);
}

/** Flip between follow-latest and pinned; returns the new mode (or null). */
export function toggleViewerFollowMode(paneId: string): FollowMode | null {
  const entry = panes.get(paneId);
  if (!entry || entry.host.destroyed) return null;
  const next: FollowMode = entry.host.getSnapshot().followMode === "pinned" ? "follow" : "pinned";
  entry.host.setFollowMode(next);
  return next;
}

export function applyViewerPending(paneId: string): Promise<ApplyResult> | null {
  const entry = panes.get(paneId);
  if (!entry || entry.host.destroyed) return null;
  return entry.host.applyPending();
}

export function dismissViewerPending(paneId: string): void {
  const entry = panes.get(paneId);
  if (!entry || entry.host.destroyed) return;
  entry.host.dismissPending();
}

export function subscribeViewerHost(paneId: string, fn: (snapshot: ViewerSnapshot) => void): () => void {
  const entry = panes.get(paneId);
  if (!entry || entry.host.destroyed) return () => {};
  return entry.host.subscribe(fn);
}

export function destroyViewerHost(paneId: string): void {
  const entry = panes.get(paneId);
  if (!entry) return;
  panes.delete(paneId);
  try {
    entry.host.destroy();
  } catch {
    /* a half-torn-down adapter must not block the pane's teardown */
  }
}

export function destroyAllViewerHosts(): void {
  for (const paneId of [...panes.keys()]) destroyViewerHost(paneId);
}

// ─── scroll / heading-anchor capture ────────────────────────────────────────

export type PaneScrollState = {
  scrollTop: number;
  scrollLeft: number;
  /** `data-markdown-line` of the deepest marked block above the fold. */
  markdownLine: string | null;
  /** Text of the nearest heading at or above the fold, for rendered reports. */
  headingText: string | null;
} | null;

function scrollableAncestor(start: unknown): HTMLElement | null {
  let node = start as Partial<HTMLElement> | null | undefined;
  for (let depth = 0; node && depth < 8; depth += 1, node = node.parentElement) {
    if (typeof node.scrollTop !== "number" || typeof node.scrollLeft !== "number") continue;
    const scrolls = typeof node.scrollHeight === "number" && typeof node.clientHeight === "number" &&
      node.scrollHeight > node.clientHeight + 1;
    if (scrolls || node.scrollTop > 0 || node.scrollLeft > 0) {
      return node as HTMLElement;
    }
  }
  return null;
}

function listNodes(container: Element, selector: string): Element[] {
  try {
    if (typeof container.querySelectorAll !== "function") return [];
    return Array.from(container.querySelectorAll(selector));
  } catch {
    return [];
  }
}

/** Capture where the reader is, so a live swap can put them back there. */
export function capturePaneScroll(container: unknown): PaneScrollState {
  if (!container || typeof container !== "object") return null;
  const scroller = scrollableAncestor(container);
  const element = container as Element;
  const viewHeight = typeof window !== "undefined" && typeof window.innerHeight === "number"
    ? window.innerHeight
    : 800;
  const fold = (scroller && typeof scroller.getBoundingClientRect === "function"
    ? (scroller as HTMLElement).getBoundingClientRect().bottom
    : viewHeight) - 8;
  let markdownLine: string | null = null;
  let headingText: string | null = null;
  for (const node of listNodes(element, "[data-markdown-line], h1, h2, h3, h4, h5, h6")) {
    const rect = typeof node.getBoundingClientRect === "function" ? node.getBoundingClientRect() : null;
    if (!rect || typeof rect.top !== "number" || rect.top > fold) continue;
    const line = node.getAttribute?.("data-markdown-line");
    if (typeof line === "string" && line) markdownLine = line;
    else if (/^H[1-6]$/.test(node.tagName || "")) {
      headingText = (node.textContent || "").trim().slice(0, 120) || headingText;
    }
  }
  if (!scroller) return markdownLine || headingText ? { scrollTop: 0, scrollLeft: 0, markdownLine, headingText } : null;
  return {
    scrollTop: scroller.scrollTop || 0,
    scrollLeft: scroller.scrollLeft || 0,
    markdownLine,
    headingText,
  };
}

/** Put the reader back where they were after a live swap committed. */
export function restorePaneScroll(container: unknown, state: PaneScrollState): void {
  if (!state || !container || typeof container !== "object") return;
  const element = container as Element;
  const scroller = scrollableAncestor(element);
  if (typeof element.querySelector === "function") {
    let anchor: Element | null = null;
    if (state.markdownLine) {
      const wanted = state.markdownLine;
      try {
        anchor = typeof CSS !== "undefined" && typeof CSS.escape === "function"
          ? element.querySelector(`[data-markdown-line="${CSS.escape(wanted)}"]`)
          : listNodes(element, "[data-markdown-line]").find(
              (node) => node.getAttribute?.("data-markdown-line") === wanted,
            ) ?? null;
      } catch {
        anchor = null;
      }
    }
    if (!anchor && state.headingText) {
      for (const node of listNodes(element, "h1, h2, h3, h4, h5, h6")) {
        if ((node.textContent || "").trim().slice(0, 120) === state.headingText) {
          anchor = node;
          break;
        }
      }
    }
    if (anchor && scroller && typeof anchor.getBoundingClientRect === "function") {
      const box = anchor.getBoundingClientRect();
      const pane = (scroller as HTMLElement).getBoundingClientRect?.();
      if (pane && typeof pane.top === "number") {
        scroller.scrollTop += box.top - pane.top - 8;
        return;
      }
    }
  }
  if (scroller) {
    if (state.scrollTop) scroller.scrollTop = state.scrollTop;
    if (state.scrollLeft) scroller.scrollLeft = state.scrollLeft;
  }
}
