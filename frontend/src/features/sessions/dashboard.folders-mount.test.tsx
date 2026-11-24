// @vitest-environment jsdom
/**
 * Mounted-interaction regression for the list/folders toggle: the Preact
 * Shell and the imperative `renderDashProjects` lane must subscribe to the
 * SAME `dashProjectView` signal, so the first click on "Folders" repaints
 * `#dash-projects` into folder cards (with their real preview tiles once the
 * index read lands) and the first click on "List" restores the `.d-row`
 * list. `preact/hooks` is deliberately NOT mocked here: the Shell has to
 * re-render from the signal for `aria-pressed` and the imperative lane has
 * to follow it.
 */
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../features/sessions/boot", () => ({ bindWorkbench: () => Promise.resolve() }));
vi.mock("../../features/artifacts/boot", () => ({ finishArtifactsBoot: () => undefined }));
vi.mock("../../features/messages/components", () => ({ HistoryLoadStatus: () => null }));
vi.mock("./ModelSelect", () => ({ ModelSelect: () => null, EffortSelect: () => null }));
vi.mock("../attention/NotificationBell", () => ({ NotificationBell: () => null }));
vi.mock("../../features/osd/DualSlotBar", () => ({ DualSlotBar: () => null }));
vi.mock("../../features/osd/OsdInspector", () => ({
  OsdInspector: () => null,
  OsdInspectorToolbar: () => null,
}));
vi.mock("../../features/osd/WorkbenchOverlays", async (original) => {
  const { signal } = await import("@preact/signals");
  const mod = await original<typeof import("../../features/osd/WorkbenchOverlays")>();
  return { ...mod, osdOverlay: signal(null), WorkbenchOverlays: () => null };
});
vi.mock("../../features/sessions/api", () => ({
  api: vi.fn(),
  apiErrorText: (e: unknown) => String(e),
}));
vi.mock("../../features/artifacts/api", () => ({
  api: vi.fn(),
  bytes: (b: number | null | undefined) => (b == null ? "" : b + " B"),
  callWindow: vi.fn(),
  fetchArtifactIndexPage: vi.fn(),
}));
vi.mock("../../features/artifacts/thumbs", () => ({
  tileThumb: (a: { filename?: string | null }) => {
    const d = document.createElement("div");
    d.className = "thumb";
    const img = document.createElement("img");
    img.alt = a.filename || "artifact";
    d.appendChild(img);
    return d;
  },
}));
vi.mock("../../features/artifacts/ui", () => ({ openViewer: vi.fn() }));
vi.mock("../../features/sessions/projects", () => ({
  openProject: vi.fn(() => Promise.resolve()),
}));

import { api } from "../../features/sessions/api";
import { api as artifactsApi, fetchArtifactIndexPage } from "../../features/artifacts/api";
import { projects } from "../../stores/session";
import { resetStoreFields } from "../../stores/signal-field";
import { Shell } from "../../components/dashboard/Shell";
import { loadDashboard } from "./dashboard";
import { resetDashProjectView } from "./dashboard-folders";

const apiMock = vi.mocked(api);
const authProbe = vi.mocked(artifactsApi);
const fetchIndex = vi.mocked(fetchArtifactIndexPage);

const root = document.createElement("div");

beforeEach(() => {
  document.body.replaceChildren(root);
  apiMock.mockReset();
  apiMock.mockImplementation((path: string) => {
    if (String(path).startsWith("/frames")) return Promise.resolve({ frames: [] }) as never;
    if (String(path).startsWith("/projects?")) {
      return Promise.resolve({ projects: [], total: 0, has_more: false, next_cursor: null }) as never;
    }
    // The activity card's timeline read.
    return Promise.resolve({ groups: [], truncated: false, total_count: 0 }) as never;
  });
  fetchIndex.mockReset();
  fetchIndex.mockResolvedValue({
    artifacts: [{ id: "a1", artifact_id: "a1", filename: "figure-1.png", content_type: "image/png", version_id: "v1" }],
    next_cursor: null,
    has_more: false,
  });
  authProbe.mockReset();
  authProbe.mockResolvedValue({ user: { id: "u1" } } as never);
  resetDashProjectView();
  resetStoreFields();
  projects.value = [];
});

afterEach(async () => {
  await act(async () => render(null, root));
  document.body.replaceChildren();
});

function toggle(label: string): HTMLButtonElement {
  const btn = [...root.querySelectorAll<HTMLButtonElement>(".dash-view-seg button")].find(
    (b) => b.getAttribute("aria-label") === label,
  );
  expect(btn, `toggle ${label}`).toBeTruthy();
  return btn!;
}

describe("the mounted Shell and the imperative project card share one view signal", () => {
  it("defaults to folder cards with previews; List switches and Folders switches back", async () => {
    await act(async () => render(<Shell />, root));
    await act(async () => {
      await loadDashboard();
    });
    await act(async () => {
      projects.value = [{ project_id: "p1", name: "alpha lab", conversation_count: 2 }];
    });
    const foldersBtn = toggle("Folders");
    const listBtn = toggle("List");
    // Folders is the default.
    expect(foldersBtn.getAttribute("aria-pressed")).toBe("true");
    expect(listBtn.getAttribute("aria-pressed")).toBe("false");
    await vi.waitFor(() =>
      expect(root.querySelector("#dash-projects .folder-card")).toBeTruthy(),
    );
    expect(root.querySelector("#dash-projects .d-row")).toBeNull();
    const card = root.querySelector<HTMLElement>("#dash-projects .folder-card")!;
    expect(card.dataset.projectId).toBe("p1");
    // The real preview tile arrives from the artifact-index read.
    await vi.waitFor(() =>
      expect(root.querySelector("#dash-projects .folder-art img")).toBeTruthy(),
    );
    expect(root.querySelector("#dash-projects .folder-art img")!.getAttribute("alt")).toBe("figure-1.png");
    expect(fetchIndex).toHaveBeenCalledWith("p1", { limit: 3 });

    // Switching to List repaints into .d-row immediately.
    await act(async () => listBtn.click());
    expect(listBtn.getAttribute("aria-pressed")).toBe("true");
    expect(foldersBtn.getAttribute("aria-pressed")).toBe("false");
    await vi.waitFor(() =>
      expect(root.querySelector("#dash-projects .d-row:not(.skeleton-row)")).toBeTruthy(),
    );
    expect(root.querySelector("#dash-projects .folder-card")).toBeNull();

    // Switching back to Folders is just as immediate.
    await act(async () => foldersBtn.click());
    expect(foldersBtn.getAttribute("aria-pressed")).toBe("true");
    await vi.waitFor(() =>
      expect(root.querySelector("#dash-projects .folder-card")).toBeTruthy(),
    );
  });

  it("a directory change while in folders view repaints the card too", async () => {
    await act(async () => render(<Shell />, root));
    await act(async () => {
      await loadDashboard();
    });
    await act(async () => {
      projects.value = [{ project_id: "p1", name: "alpha lab" }];
    });
    await vi.waitFor(() =>
      expect(root.querySelector("#dash-projects .folder-card")).toBeTruthy(),
    );
    expect(root.querySelector("#dash-projects .folder-card")!.textContent).toContain("alpha lab");
    await act(async () => {
      projects.value = [
        { project_id: "p2", name: "beta lab" },
        { project_id: "p3", name: "gamma lab" },
      ];
    });
    await vi.waitFor(() => {
      const cards = root.querySelectorAll("#dash-projects .folder-card");
      expect(cards).toHaveLength(2);
      expect(cards[0]!.textContent).toContain("beta lab");
    });
  });
});
