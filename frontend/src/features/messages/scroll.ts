/**
 * Follow-scroll + jump pill, coalesced onto one rAF.
 *
 * Port of app.js `messagesAtBottom` / `paintJumpPill` / `down` / `updateJumpPill`
 * (12934-12942) and the unthrottled `$("#messages").onscroll` (13384). `down()`
 * no longer writes `scrollTop` synchronously (that was the forced layout at
 * 5509).
 */

import { _msgEarlierLoading, msgHasEarlier } from "../../stores/session";
import { _messagesFollow } from "../../stores/ui";
import { updateReadingProgress } from "../motion/ReadingRingMenu";
import { $, messagesHost } from "./dom";
import { cancelFrame, scheduleFrame } from "./raf";

export const TOP_PRELOAD_THRESHOLD_PX = 220;

let scrollRaf = 0;
let pendingDown = false;
let pendingForce = false;
let pendingMeasure = false;
let lastScrollTop: number | null = null;
let autoLoadEarlierHandler: (() => void) | null = null;
let boundHost: HTMLElement | null = null;
let boundPill: HTMLElement | null = null;

export function setAutoLoadEarlier(handler: (() => void) | null): void {
  autoLoadEarlierHandler = handler;
}

export function messagesAtBottom(
  m: HTMLElement | null | undefined,
  pad?: number,
): boolean {
  return !m || m.scrollHeight - m.scrollTop - m.clientHeight < (pad || 80);
}

export function paintJumpPill(): void {
  const m = messagesHost();
  const pill = $("#jump-pill");
  if (!m) return;
  if (pill) pill.classList.toggle("hidden", messagesAtBottom(m, 60));
  const max = Math.max(0, m.scrollHeight - m.clientHeight);
  const ratio = max > 80 ? Math.min(1, Math.max(0, m.scrollTop / max)) : 0;
  updateReadingProgress(ratio, max > 240);
  if (typeof document !== "undefined" && typeof document.getElementById === "function") {
    const progress = document.getElementById("osd-scroll-progress");
    const bar = progress?.firstElementChild as HTMLElement | null;
    if (progress && bar) {
      bar.style.setProperty("--osd-scroll-progress", String(ratio));
      progress.dataset.visible = max > 80 && m.scrollTop > 8 ? "true" : "false";
    }
  }
}

function flushScroll(): void {
  scrollRaf = 0;
  const m = messagesHost();
  if (!m) return;
  if (m.classList?.contains("research-source-lock")) {
    pendingMeasure = pendingDown = pendingForce = false;
    return;
  }
  const curTop = Number(m.scrollTop) || 0;
  let scrollingUp = false;
  if (pendingMeasure) {
    scrollingUp = lastScrollTop !== null && curTop < lastScrollTop;
    lastScrollTop = curTop;
    _messagesFollow.value = messagesAtBottom(m);
    pendingMeasure = false;
  }
  const follow = pendingDown;
  const force = pendingForce;
  pendingDown = false;
  pendingForce = false;
  // Only down() scrolls. A scroll event (or updateJumpPill) measures and
  // paints the pill, as app.js's onscroll did: scrolling there too snapped a
  // reader who had moved up by less than the 80px pad straight back down.
  const willAutoFollow = follow && (force || _messagesFollow.value !== false);
  if (willAutoFollow) {
    m.scrollTop = m.scrollHeight;
    lastScrollTop = m.scrollTop;
    _messagesFollow.value = true;
  }
  paintJumpPill();
  if (
    scrollingUp &&
    !willAutoFollow &&
    curTop <= TOP_PRELOAD_THRESHOLD_PX &&
    m.scrollHeight > m.clientHeight + 100 &&
    msgHasEarlier.value &&
    !_msgEarlierLoading.value &&
    autoLoadEarlierHandler
  ) {
    autoLoadEarlierHandler();
  }
}

function scheduleScroll(): void {
  if (scrollRaf) return;
  scrollRaf = scheduleFrame(() => {
    flushScroll();
  });
}

/** app.js:12936. `force` pins follow and jumps even if the user had scrolled up. */
export function down(force?: boolean): void {
  pendingDown = true;
  if (force) pendingForce = true;
  scheduleScroll();
}

/** app.js:12942. Scroll-listener entry: sample follow, then paint the pill. */
export function updateJumpPill(): void {
  pendingMeasure = true;
  scheduleScroll();
}

function onMessagesScroll(): void {
  pendingMeasure = true;
  scheduleScroll();
}

function onJumpPillClick(): void {
  down(true);
}

/**
 * Bind the throttled scroll listener and the jump pill. Call it after the
 * Shell has rendered `#messages` (the workbench bind, not module import): a
 * host created before `render()` is reused by Preact for the Shell's first
 * `<div>`, which is how this listener once ended up on `#conn-banner`.
 */
export function bindMessageScroll(host?: HTMLElement | null): void {
  unbindMessageScroll();
  const m = host || messagesHost();
  const pill = $("#jump-pill");
  if (m) {
    m.addEventListener("scroll", onMessagesScroll, { passive: true });
    boundHost = m;
  }
  if (pill) {
    pill.addEventListener("click", onJumpPillClick);
    boundPill = pill;
  }
}

export function unbindMessageScroll(): void {
  if (boundHost) {
    boundHost.removeEventListener("scroll", onMessagesScroll);
    boundHost = null;
  }
  if (boundPill) {
    boundPill.removeEventListener("click", onJumpPillClick);
    boundPill = null;
  }
  cancelFrame(scrollRaf);
  scrollRaf = 0;
  pendingDown = false;
  pendingForce = false;
  pendingMeasure = false;
  lastScrollTop = null;
}

/** Flush a pending rAF immediately (tests). */
export function flushScrollNow(): void {
  cancelFrame(scrollRaf);
  flushScroll();
}
