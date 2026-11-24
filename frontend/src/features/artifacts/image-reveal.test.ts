// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { h, render } from "preact";
import { attachImageReveal, GRID_TILE_COUNT, GridRevealImage } from "./image-reveal";
import { abortPreviewReads, setArtifactsFetch } from "./api";
import { renderAnnotatableImage } from "../../islands/annot";
import { resetStoreFields } from "../../stores/signal-field";

beforeEach(() => {
  resetStoreFields();
  abortPreviewReads();
  document.body.innerHTML = "";
});

afterEach(() => {
  abortPreviewReads();
  setArtifactsFetch(null);
  vi.restoreAllMocks();
  document.body.innerHTML = "";
});

describe("Grid Reveal for async scientific image previews", () => {
  it("reserves fixed aspect ratio while loading, reveals on real image load, and sets natural dimensions", () => {
    const host = document.createElement("div");
    const img = document.createElement("img");
    host.appendChild(img);
    document.body.appendChild(host);

    const onLoad = vi.fn();
    const handle = attachImageReveal(host, img, { aspectRatio: "16 / 9", onLoad });

    expect(handle.state).toBe("loading");
    expect(host.dataset.revealState).toBe("loading");
    expect(host.style.getPropertyValue("--osd-reveal-aspect")).toBe("16 / 9");
    expect(host.querySelectorAll(".osd-grid-curtain .osd-grid-tile")).toHaveLength(GRID_TILE_COUNT);

    Object.defineProperty(img, "naturalWidth", { configurable: true, get: () => 1200 });
    Object.defineProperty(img, "naturalHeight", { configurable: true, get: () => 800 });
    img.dispatchEvent(new Event("load"));

    expect(handle.state).toBe("loaded");
    expect(host.dataset.revealState).toBe("loaded");
    expect(img.getAttribute("width")).toBe("1200");
    expect(img.getAttribute("height")).toBe("800");
    expect(onLoad).toHaveBeenCalledTimes(1);

    handle.dispose();
    expect(host.querySelector(".osd-grid-curtain")).toBeNull();
  });

  it("transitions to error state and invokes onError on real image decode/load failure", () => {
    const host = document.createElement("div");
    const img = document.createElement("img");
    host.appendChild(img);
    document.body.appendChild(host);

    const onError = vi.fn();
    const handle = attachImageReveal(host, img, { aspectRatio: "4 / 3", onError });
    img.dispatchEvent(new Event("error"));

    expect(handle.state).toBe("error");
    expect(host.dataset.revealState).toBe("error");
    expect(onError).toHaveBeenCalledTimes(1);
  });

  it("GridRevealImage Preact component tracks real load and error transitions", async () => {
    const mount = document.createElement("div");
    document.body.appendChild(mount);
    const onError = vi.fn();

    render(
      h(GridRevealImage, {
        src: "blob:scientific-plot",
        alt: "volcano plot",
        aspectRatio: "4 / 3",
        onError,
      }),
      mount,
    );

    const box = mount.querySelector<HTMLElement>(".osd-img-reveal")!;
    const img = mount.querySelector<HTMLImageElement>("img")!;
    expect(box.getAttribute("data-reveal-state")).toBe("loading");
    expect(box.querySelectorAll(".osd-grid-tile")).toHaveLength(GRID_TILE_COUNT);

    img.dispatchEvent(new Event("load"));
    await vi.waitFor(() => expect(box.getAttribute("data-reveal-state")).toBe("loaded"));

    img.dispatchEvent(new Event("error"));
    await vi.waitFor(() => expect(box.getAttribute("data-reveal-state")).toBe("error"));
    expect(onError).toHaveBeenCalledTimes(1);
    render(null, mount);
  });

  it("renderAnnotatableImage mounts Grid Reveal and falls back to retry card on real image error", async () => {
    const body = document.createElement("div");
    document.body.appendChild(body);
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:fake-png");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    setArtifactsFetch(async () => new Response(new Uint8Array([137, 80, 78, 71]), { status: 200 }));

    renderAnnotatableImage(
      body,
      { id: "fig-1", filename: "heatmap.png", content_type: "image/png" },
      "/api/v1/artifacts/fig-1",
    );

    const stage = body.querySelector<HTMLElement>(".annot-stage")!;
    const img = body.querySelector<HTMLImageElement>(".annot-img")!;
    expect(stage.classList.contains("osd-img-reveal")).toBe(true);
    expect(stage.dataset.revealState).toBe("loading");
    expect(stage.querySelectorAll(".osd-grid-tile")).toHaveLength(GRID_TILE_COUNT);

    await vi.waitFor(() => expect(img.getAttribute("src")).toBe("blob:fake-png"));
    img.dispatchEvent(new Event("error"));

    expect(body.querySelector(".renderer-fallback")).toBeTruthy();
  });
});
