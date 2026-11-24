// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { binds } from "../../features/sessions/binds";
import { dashFrames } from "../../features/sessions/dashboard";
import { projects } from "../../stores/session";
import { resetStoreFields } from "../../stores/signal-field";
import { DashRunStrip } from "./DashRunStrip";

const root = document.createElement("div");

beforeEach(() => {
  document.body.replaceChildren(root);
  resetStoreFields();
  dashFrames.value = [];
  projects.value = [{ project_id: "p1", name: "OA Cohort" }];
});

afterEach(async () => {
  await act(() => render(null, root));
  document.body.replaceChildren();
});

describe("DashRunStrip", () => {
  it("hides when there are no running or completed sessions", async () => {
    await act(() => render(<DashRunStrip />, root));
    expect(root.querySelector("#dash-run-strip")).toBeNull();
  });

  it("auto-selects completed when idle, switches to running, and opens sessions", async () => {
    const openSpy = vi.spyOn(binds, "openConversation").mockImplementation(() => undefined);
    dashFrames.value = [
      { id: "f1", project_id: "p1", name: "Volcano plot", running: false, updated_at: "2026-11-24T01:00:00Z" },
      { id: "f2", project_id: "p1", name: "Batch QC", running: false, updated_at: "2026-11-24T02:00:00Z" },
    ];
    await act(() => render(<DashRunStrip />, root));
    const tabs = [...root.querySelectorAll<HTMLButtonElement>(".dash-run-tab")];
    expect(tabs[0]!.getAttribute("aria-selected")).toBe("false");
    expect(tabs[1]!.getAttribute("aria-selected")).toBe("true");
    const items = [...root.querySelectorAll<HTMLButtonElement>(".dash-run-item")];
    expect(items).toHaveLength(2);
    expect(items[0]!.textContent).toContain("Batch QC");
    await act(() => items[0]!.click());
    expect(openSpy).toHaveBeenCalledWith("f2", "p1", {
      initialTitle: "Batch QC",
      parallelDirectory: true,
    });
    // Switch to Running tab while idle
    await act(() => tabs[0]!.click());
    expect(root.querySelector(".dash-run-empty")).toBeTruthy();
    openSpy.mockRestore();
  });

  it("focuses running sessions automatically when active runs exist", async () => {
    dashFrames.value = [
      { id: "f-run", project_id: "p1", name: "Docking sweep", running: true, updated_at: "2026-11-24T03:00:00Z" },
      { id: "f-done", project_id: "p1", name: "Prep step", running: false, updated_at: "2026-11-24T01:00:00Z" },
    ];
    await act(() => render(<DashRunStrip />, root));
    const tabs = [...root.querySelectorAll<HTMLButtonElement>(".dash-run-tab")];
    expect(tabs[0]!.getAttribute("aria-selected")).toBe("true");
    const items = [...root.querySelectorAll<HTMLButtonElement>(".dash-run-item")];
    expect(items).toHaveLength(1);
    expect(items[0]!.classList.contains("is-running")).toBe(true);
    expect(items[0]!.textContent).toContain("Docking sweep");
  });
});
