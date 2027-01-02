import { signal } from "@preact/signals";
import { useEffect } from "preact/hooks";
import { osd as osdFetch } from "../../api/v2Client";

export type ProductUpdateStatus = {
  running_version?: string;
  latest_version?: string | null;
  status?: string;
  can_apply?: boolean;
};
export const productUpdateStatus = signal<ProductUpdateStatus | undefined>(undefined);
const CHECK_MS = 300000;

export function syncProductUpdateBadge(state: ProductUpdateStatus): void {
  const entry = document.querySelector<HTMLButtonElement>("#customize-btn");
  entry?.toggleAttribute("data-update-available", state.status === "update_available");
  if (entry) {
    entry.querySelector(".product-update-notice")?.remove();
    if (state.status === "update_available") {
      const indicator = document.createElement("span");
      indicator.className = "product-update-notice";
      indicator.textContent = " · " + state.latest_version;
      entry.append(indicator);
    }
  }
}

export function clearProductUpdateBadge(): void {
  document.querySelector("#customize-btn .product-update-notice")?.remove();
  document.querySelector("#customize-btn")?.removeAttribute("data-update-available");
}

/** The server checks its configured local source. Hidden tabs do no periodic work. */
export function useProductUpdateChecks() {
  useEffect(() => {
    const controller = new AbortController();
    let pending = false;
    let checked = 0;
    const read = async () => {
      if (document.hidden || pending || Date.now() - checked < CHECK_MS) return;
      pending = true;
      checked = Date.now();
      try {
        const { data: state } = await osdFetch<ProductUpdateStatus>("/osd/updates/status", { signal: controller.signal });
        if (!controller.signal.aborted && state && typeof state.running_version === "string" && typeof state.status === "string") {
          productUpdateStatus.value = state;
          syncProductUpdateBadge(state);
        }
      } catch { /* Opening the workbench remains independent of update checks. */ }
      finally { pending = false; }
    };
    void read();
    const timer = setInterval(() => void read(), CHECK_MS);
    const visible = () => { if (!document.hidden) void read(); };
    document.addEventListener("visibilitychange", visible);
    return () => {
      controller.abort();
      clearInterval(timer);
      document.removeEventListener("visibilitychange", visible);
      clearProductUpdateBadge();
    };
  }, []);
}
