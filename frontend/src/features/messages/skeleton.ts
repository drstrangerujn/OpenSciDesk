/** Shared pending-history skeleton placeholder for fast workspace transitions. */

export function isRichDomHost(host: ParentNode | null | undefined): host is HTMLElement {
  if (typeof window === "undefined" || typeof document === "undefined" || !host) return false;
  const node = host as HTMLElement;
  return (
    !!node.dataset &&
    typeof document.createDocumentFragment === "function" &&
    typeof document.createElement === "function" &&
    typeof node.replaceChildren === "function"
  );
}

/**
 * Replace stale transcript nodes with a subtle skeleton before switching into
 * `#workspace`, so clicking another project never flashes the previous one.
 */
export function clearHistoryHostForPendingOpen(host: HTMLElement | null): void {
  if (!isRichDomHost(host)) return;
  if (host.dataset.swrPreview) delete host.dataset.swrPreview;
  if (host.querySelector(".osd-history-skeleton")) return;
  const skel = document.createElement("div");
  skel.className = "osd-history-skeleton";
  skel.setAttribute("aria-busy", "true");
  for (const variant of ["is-short", "is-wide", "is-mid"]) {
    const bar = document.createElement("div");
    bar.className = `osd-history-skeleton-bar ${variant}`;
    skel.appendChild(bar);
  }
  host.replaceChildren(skel);
}

export function removeHistorySkeleton(host: ParentNode | null | undefined): void {
  if (!host || typeof (host as HTMLElement).querySelector !== "function") return;
  (host as HTMLElement).querySelector(":scope > .osd-history-skeleton")?.remove?.();
}
