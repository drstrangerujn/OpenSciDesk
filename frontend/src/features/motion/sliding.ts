/* Pure MIT sliding indicator geometry helper. Measures an active or hovered
 * element relative to its container and exposes CSS custom properties
 * (--osd-slide-x/y/w/h/sx/sy/opacity) using `createSpring` momentum in browsers.
 */

import { createSpring, type SpringController } from "./kernel";

export function prefersReducedMotion(): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return false;
  try {
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  } catch {
    return false;
  }
}

function canUseSlideSprings(): boolean {
  if (prefersReducedMotion()) return false;
  if (typeof window === "undefined" || typeof window.requestAnimationFrame !== "function") return false;
  const ua = typeof navigator !== "undefined" ? navigator.userAgent : "";
  if (/jsdom/i.test(ua)) return false;
  if (typeof document !== "undefined" && document.documentElement?.getAttribute("data-reduced-motion") === "true") {
    return false;
  }
  return true;
}

const armedContainers = new WeakSet<HTMLElement>();

interface SlideSpringBank {
  x: SpringController;
  y: SpringController;
  w: SpringController;
  h: SpringController;
  initialized: boolean;
  visible: boolean;
}

const containerSprings = new WeakMap<HTMLElement, SlideSpringBank>();
const r = (n: number) => `${Math.round(n * 10) / 10}px`;

function getOrCreateSpringBank(container: HTMLElement): SlideSpringBank {
  let bank = containerSprings.get(container);
  if (bank) return bank;
  const cfg = { stiffness: 360, damping: 32, mass: 0.9 };
  const x = createSpring(0, cfg);
  const y = createSpring(0, cfg);
  const w = createSpring(0, cfg);
  const h = createSpring(0, cfg);

  x.subscribe((val, vel) => {
    if (!container.isConnected) return;
    container.style.setProperty("--osd-slide-x", r(val));
    const stretch = 1 + Math.min(0.025, Math.abs(vel) / 3000);
    container.style.setProperty("--osd-slide-sx", stretch.toFixed(3));
  });
  y.subscribe((val, vel) => {
    if (!container.isConnected) return;
    container.style.setProperty("--osd-slide-y", r(val));
    const stretch = 1 + Math.min(0.025, Math.abs(vel) / 3000);
    container.style.setProperty("--osd-slide-sy", stretch.toFixed(3));
  });
  w.subscribe((val) => {
    if (container.isConnected) container.style.setProperty("--osd-slide-w", r(Math.max(0, val)));
  });
  h.subscribe((val) => {
    if (container.isConnected) container.style.setProperty("--osd-slide-h", r(Math.max(0, val)));
  });

  bank = { x, y, w, h, initialized: false, visible: false };
  containerSprings.set(container, bank);
  return bank;
}

function armNextFrame(container: HTMLElement): void {
  if (container.dataset.slideReady === "true" || armedContainers.has(container)) return;
  if (prefersReducedMotion()) {
    container.dataset.slideReady = "true";
    return;
  }
  armedContainers.add(container);
  const schedule =
    typeof window !== "undefined" && typeof window.requestAnimationFrame === "function"
      ? window.requestAnimationFrame.bind(window)
      : (cb: FrameRequestCallback) => window.setTimeout(() => cb(0), 16);
  // Two animation frames guarantee initial geometry commits before transitions turn on.
  schedule(() => {
    if (typeof document === "undefined" || typeof window === "undefined") {
      armedContainers.delete(container);
      return;
    }
    schedule(() => {
      armedContainers.delete(container);
      if (typeof document === "undefined") return;
      if (container.isConnected) container.dataset.slideReady = "true";
    });
  });
}

export function syncSlideContainer(container: HTMLElement | null, activeEl: HTMLElement | null): void {
  if (!container) return;
  if (!activeEl) {
    const bank = containerSprings.get(container);
    if (bank) bank.visible = false;
    if (canUseSlideSprings()) {
      container.dataset.slideSpring = "true";
      container.dataset.slideReady = "true";
    } else if (prefersReducedMotion()) {
      container.dataset.slideReady = "true";
    }
    container.style.setProperty("--osd-slide-opacity", "0");
    return;
  }

  let x = 0;
  let y = 0;
  let w = 0;
  let h = 0;

  if (activeEl.offsetParent === container && activeEl.offsetWidth > 0 && activeEl.offsetHeight > 0) {
    x = activeEl.offsetLeft;
    y = activeEl.offsetTop;
    w = activeEl.offsetWidth;
    h = activeEl.offsetHeight;
  } else {
    const cr = container.getBoundingClientRect();
    const ar = activeEl.getBoundingClientRect();
    if (ar.width <= 0 || ar.height <= 0) {
      const bank = containerSprings.get(container);
      if (bank) bank.visible = false;
      container.style.setProperty("--osd-slide-opacity", "0");
      return;
    }
    x = ar.left - cr.left - (container.clientLeft || 0) + (container.scrollLeft || 0);
    y = ar.top - cr.top - (container.clientTop || 0) + (container.scrollTop || 0);
    w = ar.width;
    h = ar.height;
  }

  if (canUseSlideSprings()) {
    const bank = getOrCreateSpringBank(container);
    const jump = !bank.initialized || !bank.visible;
    bank.initialized = true;
    bank.visible = true;
    container.dataset.slideSpring = "true";
    container.dataset.slideReady = "true";
    bank.x.set(x, jump);
    bank.y.set(y, jump);
    bank.w.set(w, jump);
    bank.h.set(h, jump);
    container.style.setProperty("--osd-slide-opacity", "1");
    return;
  }

  container.style.setProperty("--osd-slide-x", r(x));
  container.style.setProperty("--osd-slide-y", r(y));
  container.style.setProperty("--osd-slide-w", r(w));
  container.style.setProperty("--osd-slide-h", r(h));
  container.style.setProperty("--osd-slide-sx", "1");
  container.style.setProperty("--osd-slide-sy", "1");
  container.style.setProperty("--osd-slide-opacity", "1");
  armNextFrame(container);
}

export function syncSlidingGroup(
  container: HTMLElement | null,
  activeSelector: string | readonly string[],
): HTMLElement | null {
  if (!container || typeof container.querySelector !== "function") return null;
  let activeEl: HTMLElement | null = null;
  if (typeof activeSelector === "string") {
    activeEl = container.querySelector<HTMLElement>(activeSelector);
  } else {
    for (const sel of activeSelector) {
      activeEl = container.querySelector<HTMLElement>(sel);
      if (activeEl) break;
    }
  }
  syncSlideContainer(container, activeEl);
  return activeEl;
}

export function bindHoverSlide(
  container: HTMLElement,
  itemSelector: string,
  activeSelector: string | readonly string[],
): () => void {
  const onOver = (event: Event) => {
    const target = event.target as HTMLElement | null;
    const item = target?.closest?.(itemSelector) as HTMLElement | null;
    if (item && container.contains(item)) {
      syncSlideContainer(container, item);
    }
  };
  const onLeave = () => {
    syncSlidingGroup(container, activeSelector);
  };
  container.addEventListener("pointerover", onOver, { passive: true });
  container.addEventListener("pointerleave", onLeave, { passive: true });
  return () => {
    container.removeEventListener("pointerover", onOver);
    container.removeEventListener("pointerleave", onLeave);
  };
}
