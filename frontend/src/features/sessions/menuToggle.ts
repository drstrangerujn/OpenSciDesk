/* Tracks the anchor that opened the current context menu so a second click on
 * the same trigger acts as a toggle-close rather than immediately re-opening.
 */

let openAnchor: Element | null = null;
let closeCurrent: (() => void) | null = null;
let dismissedAnchor: Element | null = null;
let dismissedAt = 0;

export function trackMenuOpen(anchor: Element, close: () => void): void {
  openAnchor = anchor;
  closeCurrent = close;
  dismissedAnchor = null;
  dismissedAt = 0;
}

export function trackMenuOutside(target: EventTarget | null): void {
  if (
    openAnchor &&
    target &&
    (typeof Node === "undefined" || target instanceof Node) &&
    openAnchor.contains(target as Node)
  ) {
    dismissedAnchor = openAnchor;
    dismissedAt = Date.now();
  } else {
    dismissedAnchor = null;
    dismissedAt = 0;
  }
}

export function clearMenuTrack(): void {
  openAnchor = null;
  closeCurrent = null;
}

export function consumeMenuToggle(anchor: Element): boolean {
  if (openAnchor === anchor && closeCurrent) {
    const close = closeCurrent;
    clearMenuTrack();
    dismissedAnchor = null;
    dismissedAt = 0;
    close();
    return true;
  }
  if (dismissedAnchor === anchor && Date.now() - dismissedAt < 400) {
    dismissedAnchor = null;
    dismissedAt = 0;
    return true;
  }
  return false;
}
