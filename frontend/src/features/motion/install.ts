/* Document-level coordinator for sliding pills, staggered reveals,
 * and smooth <details> accordions (zero new dependencies, pure MIT).
 */

import { installHoverPreview } from "./hover-preview";
import { prefersReducedMotion, syncSlideContainer, syncSlidingGroup } from "./sliding";

type SlideGroupSpec = {
  containerSelector: string;
  activeSelector: string | readonly string[];
  hoverSelector?: string;
};

const SLIDE_GROUPS: readonly SlideGroupSpec[] = [
  {
    containerSelector: ".model-picker-list",
    activeSelector: [".model-picker-row.is-active", ".model-picker-row.is-current"],
  },
  {
    containerSelector: ".model-options-pop",
    activeSelector: ".model-options-row.is-current",
    hoverSelector: ".model-options-row, .model-options-speed",
  },
  {
    containerSelector: ".palette-list",
    activeSelector: ".palette-item.on",
    hoverSelector: ".palette-item",
  },
  {
    containerSelector: ".dash-view-seg",
    activeSelector: 'button[aria-pressed="true"]',
  },
  {
    containerSelector: ".lang-seg",
    activeSelector: ['button.active', 'button[aria-pressed="true"]'],
  },
  {
    containerSelector: ".osd-host-tabs",
    activeSelector: 'button[aria-selected="true"]',
  },
  {
    containerSelector: "#rightdock .osd-inspector-toolbar",
    activeSelector: 'button[aria-pressed="true"]',
  },
  {
    containerSelector: "#cust .cust-mode-seg",
    activeSelector: ".cust-mode-btn.active",
  },
  {
    containerSelector: "#cust .cust-tabs",
    activeSelector: ".cust-tab.active",
    hoverSelector: ".cust-tab",
  },
  {
    containerSelector: "#sidebar .side-nav",
    activeSelector: [".side-nav-item.active", '.side-nav-item[aria-current="true"]'],
    hoverSelector: ".side-nav-item",
  },
  {
    containerSelector: "#session-list",
    activeSelector: [".session.active", ".session-row.active", ".s-item.active"],
    hoverSelector: ".session",
  },
  {
    containerSelector: ".dash-run-tabs",
    activeSelector: 'button[aria-selected="true"]',
  },
  {
    containerSelector: ".osd-segments",
    activeSelector: 'button[aria-pressed="true"]',
  },
];

const STAGGER_GROUPS: readonly string[] = [
  ".dash-folders > .folder-card",
  "#dash-projects > .d-row",
  "#dash-sessions > .d-row",
  ".notification-popover li",
  ".dash-heat > .dash-heat-col",
];

const RELEVANT_MUTATION_SELECTOR = [
  ...SLIDE_GROUPS.map((spec) => spec.containerSelector),
  ".dash-folders",
  "#dash-projects",
  "#dash-sessions",
  ".notification-popover",
  ".dash-heat",
].join(", ");

function hasRelevantMutation(records: MutationRecord[]): boolean {
  for (const rec of records) {
    const target = rec.target as Element | null;
    if (target && typeof target.closest === "function" && target.closest(RELEVANT_MUTATION_SELECTOR)) {
      return true;
    }
    if (rec.type === "childList") {
      for (const node of Array.from(rec.addedNodes)) {
        const el = node as Element | null;
        if (
          el &&
          typeof el.matches === "function" &&
          (el.matches(RELEVANT_MUTATION_SELECTOR) || el.querySelector?.(RELEVANT_MUTATION_SELECTOR))
        ) {
          return true;
        }
      }
    }
  }
  return false;
}

const hoveredItems = new WeakMap<HTMLElement, HTMLElement>();
const activeDetailsAnims = new WeakMap<HTMLDetailsElement, Animation>();

export function syncAllSlidingGroups(): void {
  if (typeof document === "undefined") return;
  for (const spec of SLIDE_GROUPS) {
    document.querySelectorAll<HTMLElement>(spec.containerSelector).forEach((container) => {
      const hovered = spec.hoverSelector ? hoveredItems.get(container) : undefined;
      if (hovered && hovered.isConnected && container.contains(hovered)) {
        syncSlideContainer(container, hovered);
      } else {
        if (hovered) hoveredItems.delete(container);
        syncSlidingGroup(container, spec.activeSelector);
      }
    });
  }
}

function applyStaggerIndices(): void {
  if (typeof document === "undefined") return;
  for (const selector of STAGGER_GROUPS) {
    const items = document.querySelectorAll<HTMLElement>(selector);
    let idx = 0;
    items.forEach((item) => {
      if (!item.style.getPropertyValue("--osd-stagger")) {
        item.style.setProperty("--osd-stagger", String(Math.min(idx, 12)));
      }
      idx += 1;
    });
  }
}

export function runCircularThemeTransition(
  event: Event | undefined,
  toggleTheme: () => void,
): void {
  if (typeof document === "undefined" || prefersReducedMotion()) {
    toggleTheme();
    return;
  }
  const doc = document as Document & {
    startViewTransition?: (cb: () => void) => { finished?: Promise<void> };
  };
  if (typeof doc.startViewTransition !== "function") {
    toggleTheme();
    return;
  }
  const mouse = event as MouseEvent | undefined;
  const target = (event?.currentTarget ?? event?.target) as HTMLElement | null;
  let x = typeof mouse?.clientX === "number" && mouse.clientX > 0 ? mouse.clientX : 0;
  let y = typeof mouse?.clientY === "number" && mouse.clientY > 0 ? mouse.clientY : 0;
  if (!x && !y && target && typeof target.getBoundingClientRect === "function") {
    const rect = target.getBoundingClientRect();
    x = rect.left + rect.width / 2;
    y = rect.top + rect.height / 2;
  }
  if (!x && !y) {
    x = window.innerWidth / 2;
    y = window.innerHeight / 2;
  }
  const maxR = Math.hypot(
    Math.max(x, window.innerWidth - x),
    Math.max(y, window.innerHeight - y),
  );
  const root = document.documentElement;
  root.style.setProperty("--osd-vt-x", `${Math.round(x)}px`);
  root.style.setProperty("--osd-vt-y", `${Math.round(y)}px`);
  root.style.setProperty("--osd-vt-r", `${Math.ceil(maxR)}px`);
  doc.startViewTransition(() => {
    toggleTheme();
  });
}

let activeTeardown: (() => void) | null = null;

export function installWorkbenchMotion(): () => void {
  if (typeof document === "undefined") return () => undefined;
  if (activeTeardown) return activeTeardown;

  let syncRaf = 0;
  const scheduleSync = () => {
    if (syncRaf) return;
    const raf =
      typeof window !== "undefined" && typeof window.requestAnimationFrame === "function"
        ? window.requestAnimationFrame.bind(window)
        : (cb: FrameRequestCallback) => window.setTimeout(() => cb(0), 16);
    syncRaf = raf(() => {
      syncRaf = 0;
      syncAllSlidingGroups();
      applyStaggerIndices();
    });
  };

  const onPointerOver = (event: Event) => {
    const target = event.target as HTMLElement | null;
    if (!target?.closest) return;
    for (const spec of SLIDE_GROUPS) {
      if (!spec.hoverSelector) continue;
      const item = target.closest(spec.hoverSelector) as HTMLElement | null;
      if (!item) continue;
      const container = item.closest(spec.containerSelector) as HTMLElement | null;
      if (container) {
        hoveredItems.set(container, item);
        syncSlideContainer(container, item);
        return;
      }
    }
  };

  const onPointerOut = (event: PointerEvent) => {
    const target = event.target as HTMLElement | null;
    const related = event.relatedTarget as Node | null;
    if (!target?.closest) return;
    for (const spec of SLIDE_GROUPS) {
      if (!spec.hoverSelector) continue;
      const container = target.closest(spec.containerSelector) as HTMLElement | null;
      if (container && (!related || !container.contains(related))) {
        hoveredItems.delete(container);
        syncSlidingGroup(container, spec.activeSelector);
      }
    }
  };

  const onInteractive = (event: Event) => {
    if (event.type === "keydown") {
      const key = (event as KeyboardEvent).key;
      if (!["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End", "Enter"].includes(key)) {
        return;
      }
    }
    scheduleSync();
  };

  const onSummaryClick = (event: MouseEvent) => {
    if (prefersReducedMotion()) return;
    const target = event.target as HTMLElement | null;
    const summary = target?.closest?.("summary") as HTMLElement | null;
    if (!summary) return;
    const details = summary.parentElement as HTMLDetailsElement | null;
    if (!details || details.tagName !== "DETAILS" || typeof details.animate !== "function") return;
    if (!details.closest(".osd, .osd-faq, #messages")) return;

    event.preventDefault();
    const prev = activeDetailsAnims.get(details);
    if (prev) prev.cancel();

    const easing = "cubic-bezier(0.22, 1, 0.36, 1)";
    if (!details.open) {
      const startH = `${details.offsetHeight}px`;
      details.open = true;
      const endH = `${details.offsetHeight}px`;
      details.style.overflow = "hidden";
      const anim = details.animate({ height: [startH, endH] }, { duration: 240, easing });
      activeDetailsAnims.set(details, anim);
      const cleanup = () => {
        if (activeDetailsAnims.get(details) === anim) activeDetailsAnims.delete(details);
        details.style.overflow = "";
        details.style.height = "";
      };
      anim.onfinish = cleanup;
      anim.oncancel = cleanup;
    } else {
      const startH = `${details.offsetHeight}px`;
      details.open = false;
      const endH = `${details.offsetHeight}px`;
      details.open = true;
      details.style.overflow = "hidden";
      const anim = details.animate({ height: [startH, endH] }, { duration: 200, easing });
      activeDetailsAnims.set(details, anim);
      anim.onfinish = () => {
        if (activeDetailsAnims.get(details) === anim) activeDetailsAnims.delete(details);
        details.open = false;
        details.style.overflow = "";
        details.style.height = "";
      };
      anim.oncancel = () => {
        if (activeDetailsAnims.get(details) === anim) activeDetailsAnims.delete(details);
        details.style.overflow = "";
        details.style.height = "";
      };
    }
  };

  document.addEventListener("pointerover", onPointerOver, { passive: true });
  document.addEventListener("pointerout", onPointerOut as EventListener, { passive: true });
  document.addEventListener("click", onInteractive, { passive: true });
  document.addEventListener("focusin", onInteractive, { passive: true });
  document.addEventListener("keydown", onInteractive, { passive: true });
  document.addEventListener("click", onSummaryClick);
  if (typeof window !== "undefined") {
    window.addEventListener("resize", scheduleSync, { passive: true });
  }

  let observer: MutationObserver | null = null;
  if (typeof MutationObserver === "function") {
    observer = new MutationObserver((records) => {
      if (hasRelevantMutation(records)) scheduleSync();
    });
    const observeRoot = document.body || document.documentElement;
    if (observeRoot) {
      observer.observe(observeRoot, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ["class", "aria-pressed", "aria-selected", "aria-current", "aria-expanded", "open"],
      });
    }
  }

  const uninstallPreview = installHoverPreview();
  syncAllSlidingGroups();
  applyStaggerIndices();

  const teardown = () => {
    if (syncRaf && typeof window !== "undefined" && typeof window.cancelAnimationFrame === "function") {
      window.cancelAnimationFrame(syncRaf);
    }
    syncRaf = 0;
    uninstallPreview();
    document.removeEventListener("pointerover", onPointerOver);
    document.removeEventListener("pointerout", onPointerOut as EventListener);
    document.removeEventListener("click", onInteractive);
    document.removeEventListener("focusin", onInteractive);
    document.removeEventListener("keydown", onInteractive);
    document.removeEventListener("click", onSummaryClick);
    if (typeof window !== "undefined") {
      window.removeEventListener("resize", scheduleSync);
    }
    observer?.disconnect();
    if (activeTeardown === teardown) activeTeardown = null;
  };
  activeTeardown = teardown;
  return teardown;
}
