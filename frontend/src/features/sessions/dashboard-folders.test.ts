// @vitest-environment jsdom
/**
 * The projects card' folder view: real previews of the artifacts the account
 * is permitted to see, an honest empty line when there are none, an honest
 * unavailable line when the read fails, and one cached read per project per
 * paint cycle. The list view stays the default (the E2E contract waits on
 * `.d-row`), so this lane only paints when the toggle asked for it.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../artifacts/thumbs", () => ({
  tileThumb: (a: { filename?: string | null }) => {
    const d = document.createElement("div");
    d.className = "thumb";
    d.textContent = a.filename || "artifact";
    return d;
  },
}));
vi.mock("../artifacts/ui", () => ({ openViewer: vi.fn() }));
vi.mock("./projects", () => ({ openProject: vi.fn(() => Promise.resolve()) }));
vi.mock("./chrome", () => ({ ensureActivateKeys: () => {}, reportFailure: vi.fn() }));
vi.mock("../artifacts/api", () => ({
  api: vi.fn(),
  fetchArtifactIndexPage: vi.fn(),
}));

import { api, fetchArtifactIndexPage } from "../artifacts/api";
import { openViewer } from "../artifacts/ui";
import { openProject } from "./projects";
import {
  dashProjectView,
  renderProjectFolders,
  resetDashProjectView,
  resetPreviewIdentity,
  setDashProjectView,
  setPreviewAccount,
  setPreviewClock,
} from "./dashboard-folders";
import { resetStoreFields } from "../../stores/signal-field";

const fetchIndex = vi.mocked(fetchArtifactIndexPage);
const authApi = vi.mocked(api);

function row(id: string, filename: string) {
  return { id, artifact_id: id, filename, version_id: "v-" + id, created_at: "2025-03-03T10:00:00.000Z" };
}

function pc(): HTMLElement {
  const host = document.createElement("div");
  host.id = "dash-projects";
  document.body.appendChild(host);
  return host;
}

beforeEach(() => {
  document.body.innerHTML = "";
  fetchIndex.mockReset();
  fetchIndex.mockResolvedValue({ artifacts: [], next_cursor: null, has_more: false });
  authApi.mockReset();
  authApi.mockResolvedValue({ user: { id: "u1" } });
  vi.mocked(openViewer).mockClear();
  vi.mocked(openProject).mockClear();
  setPreviewClock(() => Date.now());
  resetPreviewIdentity();
  resetDashProjectView();
  resetStoreFields();
});

describe("renderProjectFolders", () => {
  it("paints one folder card per project with its name and counts", () => {
    renderProjectFolders(pc(), [
      { project_id: "p1", name: "alpha lab", conversation_count: 2, running_count: 1 },
    ]);
    const card = document.querySelector<HTMLElement>(".folder-card")!;
    expect(card.dataset.projectId).toBe("p1");
    expect(card.querySelector(".folder-back")).toBeTruthy();
    expect(card.querySelector(".folder-flap .d-name")?.textContent).toBe("alpha lab");
    expect(card.querySelector(".d-name")?.textContent).toBe("alpha lab");
    expect(card.querySelector(".d-run-count")?.textContent).toBe("1");
    expect(card.querySelectorAll(".folder-art-skel")).toHaveLength(2); // loading, not fabricated
  });

  it("shows the most recent permitted artifacts and links each one", async () => {
    fetchIndex.mockResolvedValue({ artifacts: [row("a1", "result.csv"), row("a2", "plot.png")], next_cursor: null, has_more: true });
    renderProjectFolders(pc(), [{ project_id: "p1", name: "alpha" }]);
    await vi.waitFor(() => expect(document.querySelector(".folder-art")).toBeTruthy());
    expect(fetchIndex).toHaveBeenCalledWith("p1", { limit: 3 });
    const tiles = [...document.querySelectorAll<HTMLElement>(".folder-art")];
    expect(tiles).toHaveLength(2);
    expect(tiles[0]!.querySelector(".folder-art-name")?.textContent).toBe("result.csv");
    // Non-image files get a kind glyph + extension, not a miniature text preview.
    const glyph = tiles[0]!.querySelector<HTMLElement>(".folder-glyph");
    expect(glyph?.dataset.kind).toBe("table");
    expect(glyph?.querySelector(".folder-glyph-ext")?.textContent).toBe("CSV");
    // Real images keep their actual thumbnail.
    expect(tiles[1]!.querySelector(".folder-glyph")).toBeNull();
    expect(tiles[1]!.querySelector(".thumb")?.textContent).toBe("plot.png");
    tiles[0]!.click();
    expect(openProject).toHaveBeenCalledWith("p1");
    await vi.waitFor(() =>
      expect(openViewer).toHaveBeenCalledWith(expect.objectContaining({ id: "a1" })),
    );
  });

  it("says when a project has no files instead of faking a preview", async () => {
    fetchIndex.mockResolvedValue({ artifacts: [], next_cursor: null, has_more: false });
    renderProjectFolders(pc(), [{ project_id: "p2", name: "beta" }]);
    await vi.waitFor(() =>
      expect(document.querySelector(".folder-art-none")?.textContent).toBe("No files yet"),
    );
  });

  it("says the files are unavailable when the read fails", async () => {
    fetchIndex.mockRejectedValue(new Error("403"));
    renderProjectFolders(pc(), [{ project_id: "p3", name: "gamma" }]);
    await vi.waitFor(() =>
      expect(document.querySelector(".folder-art-none")?.textContent).toBe("Files unavailable"),
    );
  });

  it("reads each project's previews once, not on every repaint", async () => {
    fetchIndex.mockResolvedValue({ artifacts: [row("a1", "notes.md")], next_cursor: null, has_more: false });
    const host = pc();
    renderProjectFolders(host, [{ project_id: "p1", name: "alpha" }]);
    await vi.waitFor(() => expect(document.querySelector(".folder-art")).toBeTruthy());
    // What renderDashProjects does between paints: clear the card, repaint.
    host.innerHTML = "";
    renderProjectFolders(host, [{ project_id: "p1", name: "alpha" }]);
    await vi.waitFor(() => expect(document.querySelectorAll(".folder-art")).toHaveLength(1));
    expect(fetchIndex).toHaveBeenCalledTimes(1);
  });

  it("re-reads a project whose last read failed", async () => {
    fetchIndex.mockRejectedValueOnce(new Error("down"));
    fetchIndex.mockResolvedValueOnce({ artifacts: [row("a1", "notes.md")], next_cursor: null, has_more: false });
    const host = pc();
    renderProjectFolders(host, [{ project_id: "p1", name: "alpha" }]);
    await vi.waitFor(() =>
      expect(document.querySelector(".folder-art-none")?.textContent).toBe("Files unavailable"),
    );
    host.innerHTML = "";
    renderProjectFolders(host, [{ project_id: "p1", name: "alpha" }]);
    await vi.waitFor(() => expect(document.querySelector(".folder-art")).toBeTruthy());
    expect(fetchIndex).toHaveBeenCalledTimes(2);
  });
});

describe("the view toggle", () => {
  it("defaults to the folders view and persists toggles", () => {
    expect(dashProjectView.value).toBe("folders");
    setDashProjectView("list");
    expect(dashProjectView.value).toBe("list");
    setDashProjectView("folders");
    expect(dashProjectView.value).toBe("folders");
  });
});

describe("the preview cache is scoped to the account and its permissions", () => {
  it("probes the account identity before the first read", async () => {
    fetchIndex.mockResolvedValue({ artifacts: [row("a1", "notes.md")], next_cursor: null, has_more: false });
    renderProjectFolders(pc(), [{ project_id: "p1", name: "alpha" }]);
    await vi.waitFor(() => expect(document.querySelector(".folder-art")).toBeTruthy());
    expect(authApi).toHaveBeenCalledWith("/auth/me");
    expect(fetchIndex).toHaveBeenCalledWith("p1", { limit: 3 });
  });

  it("never serves cached previews across accounts", async () => {
    fetchIndex.mockResolvedValue({ artifacts: [row("a1", "secret-a.csv")], next_cursor: null, has_more: false });
    const host = pc();
    renderProjectFolders(host, [{ project_id: "p1", name: "alpha" }]);
    await vi.waitFor(() => expect(document.querySelector(".folder-art")).toBeTruthy());
    // The same page session now belongs to another account: everything the
    // previous account's identity had cached must be gone.
    setPreviewAccount("u2");
    host.innerHTML = "";
    renderProjectFolders(host, [{ project_id: "p1", name: "alpha" }]);
    await vi.waitFor(() => expect(document.querySelectorAll(".folder-art")).toHaveLength(1));
    expect(fetchIndex).toHaveBeenCalledTimes(2);
  });

  it("drops the whole cache and re-probes when a read is refused for the account", async () => {
    fetchIndex.mockImplementation(async (pid: string) => {
      if (pid === "p2") {
        const error = new Error("403");
        (error as { status?: number }).status = 403;
        throw error;
      }
      return { artifacts: [row("a1", "notes.md")], next_cursor: null, has_more: false };
    });
    renderProjectFolders(pc(), [
      { project_id: "p1", name: "alpha" },
      { project_id: "p2", name: "beta" },
    ]);
    await vi.waitFor(() => expect(document.querySelector(".folder-art")).toBeTruthy());
    await vi.waitFor(() =>
      expect(document.querySelector(".folder-art-none")?.textContent).toBe("Files unavailable"),
    );
    expect(authApi).toHaveBeenCalledTimes(1);
    // The refusal reset the identity, so the next paint re-reads even the
    // project whose cache had been fresh — under a fresh probe.
    document.body.innerHTML = "";
    const host = pc();
    renderProjectFolders(host, [{ project_id: "p1", name: "alpha" }]);
    await vi.waitFor(() => expect(document.querySelector(".folder-art")).toBeTruthy());
    expect(fetchIndex.mock.calls.filter(([pid]) => pid === "p1")).toHaveLength(2);
    expect(authApi).toHaveBeenCalledTimes(2);
  });

  it("re-reads a strip once its freshness window has passed", async () => {
    let now = 1_000_000;
    setPreviewClock(() => now);
    fetchIndex.mockResolvedValue({ artifacts: [row("a1", "notes.md")], next_cursor: null, has_more: false });
    const host = pc();
    renderProjectFolders(host, [{ project_id: "p1", name: "alpha" }]);
    await vi.waitFor(() => expect(document.querySelector(".folder-art")).toBeTruthy());
    host.innerHTML = "";
    renderProjectFolders(host, [{ project_id: "p1", name: "alpha" }]);
    await vi.waitFor(() => expect(document.querySelectorAll(".folder-art")).toHaveLength(1));
    expect(fetchIndex).toHaveBeenCalledTimes(1);
    // Ownership changed server-side without any request failing: after the
    // TTL the repaint reads the index again under current permissions.
    now += 61_000;
    host.innerHTML = "";
    renderProjectFolders(host, [{ project_id: "p1", name: "alpha" }]);
    await vi.waitFor(() => expect(fetchIndex).toHaveBeenCalledTimes(2));
  });
});
