import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setArtifactsFetch } from "../features/artifacts/api";
import { artifactTabKey } from "../features/artifacts/cache";
import { artifacts as artifactsSignal, dockArtifact } from "../stores/artifacts";
import { currentId } from "../stores/session";
import { resetStoreFields } from "../stores/signal-field";
import { activeArtifactLocator, openArtifactAt } from "./locator";
import { forgetMolViews, molViewFor } from "./mol";
import { activeTab, dock, openTabs } from "../stores/ui";
import { viewerVersionState } from "../features/artifacts/state";
import type { ArtifactRow } from "../features/artifacts/types";

const versions = [
  { version_id: "v-new", is_latest: true, ordinal: 2 },
  { version_id: "v-old", is_latest: false, ordinal: 1 },
];

describe("openArtifactAt (Wave 3A)", () => {
  beforeEach(() => {
    resetStoreFields();
    viewerVersionState.value = null;
    forgetMolViews();
    setArtifactsFetch(async () => {
      const payload = { versions } as unknown;
      return new Response(JSON.stringify(payload), { status: 200 });
    });
  });

  afterEach(() => {
    setArtifactsFetch(null);
    forgetMolViews();
    resetStoreFields();
    delete (globalThis as Record<string, unknown>).openArtifactInSplitPane;
  });

  const row = (over: Partial<ArtifactRow> = {}): ArtifactRow => ({
    id: "art-1",
    filename: "report.pdf",
    content_type: "application/pdf",
    version_id: "v-new",
    ...over,
  });

  it("normalizes a locator onto the reveal path and opens the dock at it", async () => {
    const target = row();
    openTabs.value = [target];
    openArtifactAt(target, null, { kind: "pdf_page", page: 3, artifact_id: "art-1" });
    const docked = dock.value as { open?: boolean };
    expect(docked?.open).toBe(true);
    // The locator names the head version, so the dock pins it exactly (the
    // same deep-link resolution an osd:reveal-locator event takes).
    await vi.waitFor(() =>
      expect(activeTab.value).toBe(artifactTabKey({ id: "art-1", version_id: "v-new", _exactVersion: true })),
    );
    expect((dockArtifact.value as ArtifactRow).id).toBe("art-1");
    const reveal = activeArtifactLocator(row());
    expect(reveal).toMatchObject({ kind: "pdf_page", page: 3, artifact_id: "art-1" });
  });

  it("resolves every locator kind without inventing a version", async () => {
    const target = row({ filename: "panel.csv" });
    artifactsSignal.value = [target];
    for (const locator of [
      { kind: "csv_cell", row: 4, column: "B" },
      { kind: "image" },
      { kind: "figure", index: 2 },
      { kind: "table", row: 7 },
      { kind: "chart", cluster: "c1" },
      { kind: "matrix", index: 3 },
      { kind: "pdf_page", page: 9 },
      { kind: "docx_paragraph", index: 12 },
      { kind: "markdown_line", line: 42 },
      { kind: "latex_line", line: 17 },
    ]) {
      openArtifactAt("art-1", null, { ...locator, artifact_id: "art-1" } as never);
      expect(activeArtifactLocator(row({ filename: "panel.csv" }))).toMatchObject({ kind: locator.kind });
    }
  });

  it("seeds a mol camera from the locator so the 3D boot restores it", () => {
    artifactsSignal.value = [row({ filename: "pose.pdb" })];
    openArtifactAt("art-1", null, { kind: "mol", chain: "A", residue: "TYR123", view: [4, 5, 6], artifact_id: "art-1" });
    expect(molViewFor("art-1")).toMatchObject({ camera: [4, 5, 6] });
    expect(activeArtifactLocator(row({ filename: "pose.pdb" }))).toMatchObject({ kind: "mol", chain: "A" });
  });

  it("pins an exact version when one is requested, never silently latest", async () => {
    openArtifactAt("art-1", "v-old");
    await vi.waitFor(() => expect(viewerVersionState.value?.status).toBe("exact"));
    expect((dockArtifact.value as ArtifactRow).version_id).toBe("v-old");
    expect((dockArtifact.value as ArtifactRow)._exactVersion).toBe(true);
  });

  it("opens the latest tab when no version and no locator are given", async () => {
    const target = row({ version_id: null, latest_version_id: null });
    openArtifactAt(target);
    await vi.waitFor(() => expect(viewerVersionState.value?.status).toBe("latest"));
    expect((dockArtifact.value as ArtifactRow).id).toBe("art-1");
    expect(activeTab.value).toBe("art-1");
  });

  it("a row carrying the head version pins that version (M-03 chip semantics)", async () => {
    const target = row(); // version_id: the current head v-new
    openArtifactAt(target);
    await vi.waitFor(() => expect(viewerVersionState.value?.status).toBe("exact"));
    expect((dockArtifact.value as ArtifactRow).version_id).toBe("v-new");
    expect((dockArtifact.value as ArtifactRow)._exactVersion).toBe(true);
    expect(activeTab.value).toBe(artifactTabKey({ id: "art-1", version_id: "v-new", _exactVersion: true }));
  });

  it("routes to the split pane session when one is mounted", () => {
    const spy = vi.fn(() => true);
    (globalThis as Record<string, unknown>).openArtifactInSplitPane = spy;
    const target = row();
    openArtifactAt(target, null, undefined, { pane: "split" });
    expect(spy).toHaveBeenCalledWith(expect.objectContaining({ id: "art-1" }));
    // Handled by the split pane: the primary dock was not activated.
    expect(activeTab.value).toBe("notebook");
  });

  it("falls back to the dock when no split pane answers", async () => {
    const target = row({ version_id: null, latest_version_id: null });
    openArtifactAt(target, null, undefined, { pane: "split" });
    await vi.waitFor(() => expect(activeTab.value).toBe("art-1"));
  });

  it("ignores an empty target instead of throwing", () => {
    expect(() => openArtifactAt("")).not.toThrow();
    expect(() => openArtifactAt({ id: "" } as ArtifactRow)).not.toThrow();
    expect(currentId.value).toBeNull();
  });
});
