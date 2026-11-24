/**
 * Grid Reveal for actual async scientific image previews.
 *
 * Keeps a fixed reserved dimension / aspect ratio before decode, paints a
 * restrained scientific grid curtain during loading, transitions on the real
 * image `load` (+ `decode()`) event, handles real `error` cleanly without
 * stalling, and respects `prefers-reduced-motion: reduce`.
 */

import { h } from "preact";
import { useState } from "preact/hooks";
import type { JSX } from "preact";

export type RevealState = "loading" | "loaded" | "error";

export const GRID_TILE_COUNT = 12;

export type ImageRevealOptions = {
  /** Reserved CSS aspect-ratio while loading (e.g. `"4 / 3"`). Omit when parent already sets fixed height. */
  aspectRatio?: string;
  /** Called once the real image has loaded (and decoded when supported). */
  onLoad?: () => void;
  /** Called if the real image fails to load/decode. */
  onError?: () => void;
};

export type ImageRevealHandle = {
  readonly state: RevealState;
  readonly curtain: HTMLElement;
  markLoading: () => void;
  markLoaded: () => void;
  markError: () => void;
  dispose: () => void;
};

/** Create the deterministic 4x3 scientific grid curtain overlay. */
export function createGridCurtain(): HTMLElement {
  const curtain = document.createElement("div");
  curtain.className = "osd-grid-curtain";
  curtain.setAttribute?.("aria-hidden", "true");
  for (let i = 0; i < GRID_TILE_COUNT; i++) {
    const tile = document.createElement("span");
    tile.className = "osd-grid-tile";
    tile.style?.setProperty?.("--osd-tile-i", String(i));
    curtain.appendChild(tile);
  }
  return curtain;
}

/**
 * Attach Grid Reveal lifecycle to an existing container + `<img>` pair
 * (used by `annot.ts`, `renderers.ts`, and `thumbs.ts`).
 * Safe on minimal fake DOM nodes used by non-jsdom unit tests.
 */
export function attachImageReveal(
  host: HTMLElement,
  img: HTMLImageElement,
  options: ImageRevealOptions = {},
): ImageRevealHandle {
  const curtain = createGridCurtain();
  let state: RevealState = "loading";
  let disposed = false;

  const setClass = (node: HTMLElement, cls: string) => {
    if (node.classList && typeof node.classList.add === "function") node.classList.add(cls);
    else if (typeof node.className === "string" && !node.className.includes(cls)) {
      node.className = node.className ? `${node.className} ${cls}` : cls;
    }
  };

  setClass(host, "osd-img-reveal");
  setClass(img, "osd-reveal-img");
  if (host.dataset) host.dataset.revealState = "loading";
  else host.setAttribute?.("data-reveal-state", "loading");
  if (options.aspectRatio && host.style) {
    host.style.setProperty?.("--osd-reveal-aspect", options.aspectRatio);
  }
  host.appendChild(curtain);

  const setState = (next: RevealState): void => {
    if (disposed || state === next) return;
    state = next;
    if (host.dataset) host.dataset.revealState = next;
    else host.setAttribute?.("data-reveal-state", next);
  };

  const finishLoad = (): void => {
    if (disposed || state === "error") return;
    const nw = Number(img.naturalWidth) || 0;
    const nh = Number(img.naturalHeight) || 0;
    if (nw > 0 && nh > 0) {
      img.setAttribute?.("width", String(nw));
      img.setAttribute?.("height", String(nh));
    }
    setState("loaded");
    options.onLoad?.();
  };

  const handleLoad = (): void => {
    if (disposed) return;
    if (typeof img.decode === "function") {
      void img
        .decode()
        .then(() => finishLoad())
        .catch(() => {
          // Some valid SVGs/blobs reject decode() in certain engines even after load;
          // if naturalWidth > 0 or src is set, reveal; otherwise treat as load error.
          if ((Number(img.naturalWidth) || 0) > 0 || img.complete) finishLoad();
          else handleError();
        });
      return;
    }
    finishLoad();
  };

  const handleError = (): void => {
    if (disposed) return;
    setState("error");
    options.onError?.();
  };

  const canListen = typeof img.addEventListener === "function";
  if (canListen) {
    img.addEventListener("load", handleLoad);
    img.addEventListener("error", handleError);
  }

  // If the image already finished loading synchronously (e.g. cached object URL), settle immediately.
  if (img.complete && (Number(img.naturalWidth) || 0) > 0) {
    finishLoad();
  }

  const dispose = (): void => {
    if (disposed) return;
    disposed = true;
    if (typeof img.removeEventListener === "function") {
      img.removeEventListener("load", handleLoad);
      img.removeEventListener("error", handleError);
    }
    curtain.remove?.();
  };

  return {
    get state() {
      return state;
    },
    curtain,
    markLoading: () => setState("loading"),
    markLoaded: () => finishLoad(),
    markError: () => handleError(),
    dispose,
  };
}

const TILE_INDICES = Array.from({ length: GRID_TILE_COUNT }, (_, i) => i);

/**
 * Preact component for async scientific image previews (FigureCompare, Notebook figures).
 */
export function GridRevealImage({
  src,
  alt,
  className,
  imgClassName,
  aspectRatio = "4 / 3",
  imgStyle,
  draggable,
  onLoad,
  onError,
}: {
  src: string;
  alt: string;
  className?: string;
  imgClassName?: string;
  aspectRatio?: string;
  imgStyle?: JSX.CSSProperties;
  draggable?: boolean;
  onLoad?: () => void;
  onError?: () => void;
}) {
  const [reveal, setReveal] = useState<{ src: string; state: RevealState }>({ src, state: "loading" });
  const state: RevealState = reveal.src === src ? reveal.state : "loading";

  return h(
    "div",
    {
      class: className ? `osd-img-reveal ${className}` : "osd-img-reveal",
      "data-reveal-state": state,
      style: aspectRatio ? ({ "--osd-reveal-aspect": aspectRatio } as JSX.CSSProperties) : undefined,
    },
    h("img", {
      src,
      alt,
      draggable,
      class: imgClassName ? `osd-reveal-img ${imgClassName}` : "osd-reveal-img",
      style: imgStyle,
      onLoad: (event: Event) => {
        const node = event.currentTarget as HTMLImageElement | null;
        if (node && node.naturalWidth > 0 && node.naturalHeight > 0) {
          node.setAttribute("width", String(node.naturalWidth));
          node.setAttribute("height", String(node.naturalHeight));
        }
        setReveal({ src, state: "loaded" });
        onLoad?.();
      },
      onError: () => {
        setReveal({ src, state: "error" });
        onError?.();
      },
    }),
    h(
      "div",
      { class: "osd-grid-curtain", "aria-hidden": "true" },
      TILE_INDICES.map((i) =>
        h("span", {
          key: i,
          class: "osd-grid-tile",
          style: { "--osd-tile-i": String(i) } as JSX.CSSProperties,
        }),
      ),
    ),
  );
}
