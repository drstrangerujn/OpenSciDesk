/**
 * Which sidebar item carries the active rail: the surface on top wins
 * (overlays over the dock over modals over the palette), and an action item
 * (New) is never active.
 */
import { describe, expect, it } from "vitest";

import { activeNavId, type SideNavState } from "./sideNavActive";

const base: SideNavState = {
  dockOpen: false,
  activeTab: "notebook",
  overlay: null,
  customizeOpen: false,
  paletteOpen: false,
};

describe("activeNavId", () => {
  it("is null when the workbench is plain", () => {
    expect(activeNavId(base)).toBeNull();
  });

  it("marks Files only while the dock is open on its tab", () => {
    expect(activeNavId({ ...base, dockOpen: true, activeTab: "files" })).toBe("files");
    expect(activeNavId({ ...base, dockOpen: true, activeTab: "notebook" })).toBeNull();
    expect(activeNavId({ ...base, activeTab: "files" })).toBeNull();
  });

  it("marks the OSD overlays while they are open", () => {
    expect(activeNavId({ ...base, overlay: "archive" })).toBe("archive");
    expect(activeNavId({ ...base, overlay: "jobs" })).toBe("jobs");
    expect(activeNavId({ ...base, overlay: "import" })).toBeNull();
  });

  it("marks Customize and Search from their modal state", () => {
    expect(activeNavId({ ...base, customizeOpen: true })).toBe("customize");
    expect(activeNavId({ ...base, paletteOpen: true })).toBe("search");
  });

  it("prefers the surface on top", () => {
    expect(
      activeNavId({ ...base, dockOpen: true, activeTab: "files", overlay: "archive" }),
    ).toBe("archive");
    expect(activeNavId({ ...base, customizeOpen: true, paletteOpen: true })).toBe("customize");
  });
});
