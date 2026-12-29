import {
  applyArtifactIframeSandbox,
  grantedHtmlPreviewSrc,
  htmlPreviewSrc,
  INTERACTIVE_ARTIFACT_SANDBOX,
  resolveSandboxOrigin,
} from "../../islands/frames";
import { api, el, translate } from "./api";
import { artifactRendererVersion } from "./cache";
import { InFlightDedup } from "./viewer-core/in_flight.mjs";
import { createDoubleBufferController } from "./viewer-core/swap.mjs";
import type { DoubleBufferController } from "./viewer-core/swap.mjs";
import type { ArtifactRow } from "./types";

/** A grant already minted for one exact artifact version, reusable until near expiry. */
interface CachedGrant {
  src: string;
  expiresAt: number;
}

const grants = new Map<string, CachedGrant>();

/**
 * Concurrent `sandbox-grant` POSTs for the same artifact/version coalesce
 * into one request here: the dock pane, the fullscreen modal and a split
 * pane opening the same report together mint exactly one grant.
 */
const grantDedup = new InFlightDedup();

/**
 * Renew this long before the server would refuse. A cached URL that navigates
 * a frame into a 404 is a blank canvas the caption cannot explain.
 */
const RENEWAL_MARGIN_MS = 60_000;

/** A staged frame that never reports `load` still swaps in after this. */
const FRAME_LOAD_TIMEOUT_MS = 4_000;

/** The verified alternate loopback origin for this page, or "" when the preview stays inert. */
export function sandboxOriginForPage(): string {
  return resolveSandboxOrigin(typeof location === "undefined" ? null : location);
}

/** Drop every remembered grant (tests, and a future explicit logout hook). */
export function forgetGrants(): void {
  grants.clear();
  grantDedup.clear();
}

function grantTtlMs(grant: unknown): number {
  const seconds = grant && typeof grant === "object"
    ? (grant as Record<string, unknown>).expires_in : undefined;
  return typeof seconds === "number" && Number.isFinite(seconds) && seconds > 0
    ? seconds * 1000 : 0;
}

function upgrade(frame: HTMLIFrameElement, note: HTMLElement, src: string): void {
  frame.setAttribute("sandbox", INTERACTIVE_ARTIFACT_SANDBOX);
  frame.src = src;
  // A cross-origin frame cannot tell us whether its navigation was refused,
  // so the explanation is retargeted, never removed: a blank canvas still
  // has a caption that says what it is and what to do about it.
  note.textContent = translate("viewer.renderer.interactive");
}

function inertSrcOf(a: ArtifactRow): string {
  const exactVersion = a._exactVersion && a.version_id ? String(a.version_id) : "";
  // `/preview/<version-id>` pins the bytes, forces text/html and lets a
  // relative <img src="figure.png"> resolve beside the report, which the raw
  // API byte route does not.
  return htmlPreviewSrc(exactVersion || a.id);
}

/**
 * The inert document is the fallback, not the first paint: on an origin
 * that can never grant, or once a grant is refused, the frame loads the
 * app-origin preview; otherwise it waits for the grant and navigates once.
 */
export function renderHtmlPreview(content: HTMLElement, a: ArtifactRow): void {
  const previous = livePreviewFrame(content);
  if (previous) {
    // A live update for the same host element: stage the replacement frame
    // off screen, load it, and only then swap — the reader never sees blank.
    void renderHtmlPreviewSwap(content, previous, a);
    return;
  }
  const frame = el("iframe") as HTMLIFrameElement;
  applyArtifactIframeSandbox(frame, "html-preview");
  frame.dataset.osdHtmlFrame = "1";
  const inertSrc = inertSrcOf(a);
  content.appendChild(frame);
  const note = el("p", "muted renderer-noscript", translate("viewer.renderer.noscript"));
  content.appendChild(note);
  const attached = () => frame.isConnected && frame.parentNode === content;

  const origin = sandboxOriginForPage();
  if (!origin) {
    frame.src = inertSrc;
    return;
  }
  // Keyed on the version the grant will actually pin, not merely on whether
  // this is an exact-version request. A head preview's grant names whatever
  // version was current at mint; when a new capture lands, `syncArtifactVersion`
  // rewrites the row's `version_id` without setting `_exactVersion`, so a key
  // built from the flag alone would still hit and replay the superseded bytes
  // under a banner naming the new version.
  const key = grantKey(a);
  const cached = grants.get(key);
  if (cached && cached.expiresAt > Date.now()) {
    upgrade(frame, note, cached.src);
    return;
  }
  grants.delete(key);
  void mintGrant(key, a)
    .then((grant) => {
      // A user may close the viewer or switch artifacts before the POST ends.
      if (!attached()) return;
      const src = grantedHtmlPreviewSrc(origin, grant, a.id);
      if (!src) {
        frame.src = inertSrc;
        return;
      }
      const ttl = grantTtlMs(grant);
      if (ttl > RENEWAL_MARGIN_MS) {
        grants.set(key, { src, expiresAt: Date.now() + ttl - RENEWAL_MARGIN_MS });
      }
      upgrade(frame, note, src);
    })
    .catch(() => {
      // Refused (409), unauthenticated, or unreachable: keep the inert
      // document and its explanation.
      if (attached()) frame.src = inertSrc;
    });
}

/** Keyed on the version the grant pins, shared by the cache and the dedup. */
function grantKey(a: ArtifactRow): string {
  const exactVersion = a._exactVersion && a.version_id ? String(a.version_id) : "";
  return `${a.id}:${exactVersion}:${artifactRendererVersion(a)}`;
}

/** One POST per artifact/version at a time, however many panes await it. */
function mintGrant(key: string, a: ArtifactRow): Promise<unknown> {
  const exactVersion = a._exactVersion && a.version_id ? String(a.version_id) : "";
  const suffix = exactVersion ? `?version_id=${encodeURIComponent(exactVersion)}` : "";
  return grantDedup.run(
    key,
    () => api(`/artifacts/${encodeURIComponent(a.id)}/sandbox-grant${suffix}`, { method: "POST" }),
  );
}

function livePreviewFrame(content: HTMLElement): HTMLIFrameElement | null {
  const node = content as unknown as { querySelector?: unknown };
  if (typeof node.querySelector !== "function") return null;
  try {
    return content.querySelector("iframe[data-osd-html-frame]") as HTMLIFrameElement | null;
  } catch {
    return null;
  }
}

function existingNote(content: HTMLElement): HTMLElement {
  const node = content as unknown as { querySelector?: unknown };
  if (typeof node.querySelector === "function") {
    try {
      const note = content.querySelector(".renderer-noscript") as HTMLElement | null;
      if (note) return note;
    } catch {
      /* rebuild below */
    }
  }
  const note = el("p", "muted renderer-noscript", translate("viewer.renderer.noscript"));
  content.appendChild(note);
  return note;
}

function stageOffscreen(frame: HTMLIFrameElement): void {
  try {
    frame.setAttribute?.("aria-hidden", "true");
    const style = (frame as unknown as { style?: { visibility?: string } }).style;
    if (style && typeof style.visibility === "string") style.visibility = "hidden";
    else (frame as unknown as { hidden?: boolean }).hidden = true;
  } catch {
    /* a minimal mock frame is already inert */
  }
}

function revealStaged(frame: HTMLIFrameElement): void {
  try {
    if (typeof frame.removeAttribute === "function") frame.removeAttribute("aria-hidden");
    else frame.setAttribute?.("aria-hidden", "false");
  } catch {
    /* minimal mock */
  }
  const style = (frame as unknown as { style?: { visibility?: string } }).style;
  if (style && typeof style.visibility === "string") style.visibility = "";
  else (frame as unknown as { hidden?: boolean }).hidden = false;
}

/** A staged cross-origin frame cannot report a refused navigation; a bounded wait, then swap. */
function frameLoadSettled(frame: HTMLIFrameElement): Promise<void> {
  const node = frame as unknown as { addEventListener?: unknown };
  if (typeof node.addEventListener !== "function") return Promise.resolve();
  return new Promise<void>((resolve) => {
    let settled = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const finish = (): void => {
      if (settled) return;
      settled = true;
      if (timer !== null && typeof clearTimeout === "function") clearTimeout(timer);
      resolve();
    };
    try {
      frame.addEventListener("load", finish, { once: true } as AddEventListenerOptions);
    } catch {
      finish();
      return;
    }
    if (typeof setTimeout === "function") timer = setTimeout(finish, FRAME_LOAD_TIMEOUT_MS);
  });
}

type SwapHandle = { frame: HTMLIFrameElement; note: HTMLElement };

const swapControllers = new WeakMap<object, DoubleBufferController<SwapHandle>>();

function swapControllerFor(content: HTMLElement): DoubleBufferController<SwapHandle> {
  let controller = swapControllers.get(content);
  if (!controller) {
    controller = createDoubleBufferController<SwapHandle>({
      onCommit(next) {
        // Insert and reveal the replacement first; only once it is on screen
        // does the previously committed frame come down. The live DOM is the
        // source of truth for "previously committed" — the controller may
        // have been created after that frame already existed.
        const old = livePreviewFrame(content);
        if (next.frame.parentNode !== content) {
          const host = content as unknown as { insertBefore?: unknown; appendChild?: unknown };
          let placed = false;
          if (typeof host.insertBefore === "function") {
            try {
              content.insertBefore(next.frame, old && old !== next.frame ? old : null);
              placed = true;
            } catch {
              /* fall through to appendChild */
            }
          }
          if (!placed && typeof host.appendChild === "function") content.appendChild(next.frame);
        }
        revealStaged(next.frame);
        if (old && old !== next.frame) old.remove?.();
      },
      onDispose(handle) {
        try {
          handle.frame.remove?.();
        } catch {
          /* already detached */
        }
      },
      onError() {
        /* the committed frame stays live; its caption already explains it */
      },
    });
    swapControllers.set(content, controller);
  }
  return controller;
}

async function renderHtmlPreviewSwap(
  content: HTMLElement,
  previous: HTMLIFrameElement,
  a: ArtifactRow,
): Promise<void> {
  const note = existingNote(content);
  const inertSrc = inertSrcOf(a);
  const origin = sandboxOriginForPage();
  const key = grantKey(a);
  const attached = (): boolean =>
    previous.isConnected && previous.parentNode === content;

  try {
    const result = await swapControllerFor(content).swap(async (signal) => {
      if (!attached()) throw new Error("preview host detached");
      const frame = el("iframe") as HTMLIFrameElement;
      applyArtifactIframeSandbox(frame, "html-preview");
      frame.dataset.osdHtmlFrame = "1";
      stageOffscreen(frame);
      let src = inertSrc;
      let granted = false;
      if (origin) {
        const cached = grants.get(key);
        if (cached && cached.expiresAt > Date.now()) {
          src = cached.src;
          granted = true;
        } else {
          try {
            const grant = await mintGrant(key, a);
            if (signal.aborted) throw new Error("superseded");
            const grantedSrc = grantedHtmlPreviewSrc(origin, grant, a.id);
            if (grantedSrc) {
              src = grantedSrc;
              granted = true;
              const ttl = grantTtlMs(grant);
              if (ttl > RENEWAL_MARGIN_MS) {
                grants.set(key, { src, expiresAt: Date.now() + ttl - RENEWAL_MARGIN_MS });
              }
            }
          } catch {
            /* refused or unreachable: the inert document below */
          }
        }
      }
      frame.src = src;
      if (granted) frame.setAttribute("sandbox", INTERACTIVE_ARTIFACT_SANDBOX);
      // Attach the off-screen staged iframe before awaiting load so browsers
      // actually begin navigating it instead of waiting until the swap timeout.
      if (!frame.parentNode) content.appendChild(frame);
      await frameLoadSettled(frame);
      if (signal.aborted || !attached()) {
        frame.remove();
        throw new Error(signal.aborted ? "superseded" : "preview host detached");
      }
      return { frame, note };
    });
    if (result.status === "committed") {
      const frame = result.handle.frame;
      const liveNow = frame.isConnected !== false && frame.parentNode === content;
      if (liveNow) {
        note.textContent = grantedFrame(frame)
          ? translate("viewer.renderer.interactive")
          : translate("viewer.renderer.noscript");
      }
    }
  } catch {
    /* A refused grant or a superseded swap keeps the committed frame on screen. */
  }
}

function grantedFrame(frame: HTMLIFrameElement): boolean {
  try {
    return frame.getAttribute("sandbox") === INTERACTIVE_ARTIFACT_SANDBOX;
  } catch {
    return false;
  }
}
