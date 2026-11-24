/**
 * Which sidebar navigation item is the active surface. The rail items are
 * actions (New) or surfaces (Files dock, Customize, the ⌘K palette, the two
 * OSD overlays); the active one gets a thin accent rail and `aria-current`.
 *
 * Files and the OSD overlays are signals. Customize and the palette are
 * DOM-modals owned by other lanes, so their state is read from the document
 * and watched with one body-level observer — the callback only compares two
 * booleans, and Preact bails on a same-value state write.
 */
import { useEffect, useState } from "preact/hooks";
import { dock, activeTab } from "../../stores/ui";
import { osdOverlay } from "../../features/osd/WorkbenchOverlays";

export type SideNavId = "search" | "customize" | "files" | "archive" | "jobs";

export type SideNavState = {
  dockOpen: boolean;
  activeTab: string;
  overlay: string | null;
  customizeOpen: boolean;
  paletteOpen: boolean;
};

/** Pure precedence so tests pin it: a modal on top wins over what is under it. */
export function activeNavId(state: SideNavState): SideNavId | null {
  if (state.overlay === "archive") return "archive";
  if (state.overlay === "jobs") return "jobs";
  if (state.dockOpen && state.activeTab === "files") return "files";
  if (state.customizeOpen) return "customize";
  if (state.paletteOpen) return "search";
  return null;
}

function readDomFlags(): { customizeOpen: boolean; paletteOpen: boolean } {
  if (typeof document === "undefined") return { customizeOpen: false, paletteOpen: false };
  const cust = document.getElementById("cust");
  return {
    customizeOpen: !!cust && !cust.classList.contains("hidden"),
    paletteOpen: !!document.querySelector("body > .palette-ov"),
  };
}

export function useSideNavActive(): SideNavId | null {
  const [domFlags, setDomFlags] = useState(readDomFlags);
  useEffect(() => {
    if (typeof MutationObserver === "undefined") return;
    const observer = new MutationObserver(() => {
      const next = readDomFlags();
      setDomFlags((prev) =>
        prev.customizeOpen === next.customizeOpen && prev.paletteOpen === next.paletteOpen
          ? prev
          : next,
      );
    });
    observer.observe(document.body, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["class"],
    });
    return () => observer.disconnect();
  }, []);
  const d = dock.value as { open?: boolean };
  return activeNavId({
    dockOpen: !!d.open,
    activeTab: String(activeTab.value || ""),
    overlay: osdOverlay.value,
    customizeOpen: domFlags.customizeOpen,
    paletteOpen: domFlags.paletteOpen,
  });
}
