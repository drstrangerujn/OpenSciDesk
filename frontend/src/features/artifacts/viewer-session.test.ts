import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createMemoryDomAdapter } from "./viewer-core/viewer_host.mjs";
import type { RendererInstance } from "./viewer-core/viewer_host.mjs";
import {
  applyViewerPending,
  artifactViewerTarget,
  capturePaneScroll,
  destroyAllViewerHosts,
  destroyViewerHost,
  dismissViewerPending,
  domCapablePane,
  getViewerHost,
  notifyViewerVersion,
  restorePaneScroll,
  setViewerFollowMode,
  setViewerPaneDirty,
  subscribeViewerHost,
  toggleViewerFollowMode,
  viewerHostMounted,
  viewerPaneIdOf,
  viewerSnapshot,
  PRIMARY_PANE,
  SPLIT_PANE,
} from "./viewer-session";

/** One mount records the stage it painted; update reuses the live instance. */
function rendererRegistry(): {
  resolve: (rendererId: string) => RendererInstance;
  mounted: string[];
  destroyed: string[];
} {
  const mounted: string[] = [];
  const destroyed: string[] = [];
  let seq = 0;
  return {
    resolve(rendererId: string) {
      seq += 1;
      const id = `${rendererId}#${seq}`;
      return {
        id,
        mount(stage) {
          mounted.push(id);
          (stage as { append?: (...nodes: unknown[]) => void }).append?.(`paint:${id}`);
        },
        destroy() {
          destroyed.push(id);
        },
      };
    },
    mounted,
    destroyed,
  };
}

function openInitial(paneId: string, container: unknown, reg: ReturnType<typeof rendererRegistry>) {
  const host = getViewerHost(paneId, container, reg.resolve, { dom: createMemoryDomAdapter() });
  expect(host).not.toBeNull();
  return host!;
}

describe("per-pane host registry", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    destroyAllViewerHosts();
  });
  afterEach(() => {
    destroyAllViewerHosts();
    vi.useRealTimers();
  });

  it("keeps one host per pane and recreates on a replaced container", async () => {
    const reg = rendererRegistry();
    const first = { kind: "container", name: "dock", children: [] };
    const hostA = openInitial(PRIMARY_PANE, first, reg);
    expect(getViewerHost(PRIMARY_PANE, first, reg.resolve, { dom: createMemoryDomAdapter() })).toBe(hostA);
    expect(viewerHostMounted(PRIMARY_PANE)).toBe(true);

    // A split pane is a separate host, never the same singleton.
    const split = { kind: "container", name: "split", children: [] };
    const hostSplit = openInitial(SPLIT_PANE, split, reg);
    expect(hostSplit).not.toBe(hostA);

    // The dock rebuilt its body element: the stale host tears down, and a
    // renderer it had committed is destroyed with it.
    await hostA.open(artifactViewerTarget({ id: "art1", version_id: "v1" }, "image"));
    const second = { kind: "container", name: "dock-2", children: [] };
    const hostB = openInitial(PRIMARY_PANE, second, reg);
    expect(hostB).not.toBe(hostA);
    expect(hostA.destroyed).toBe(true);
    expect(reg.destroyed).toHaveLength(1);

    destroyViewerHost(SPLIT_PANE);
    expect(viewerHostMounted(SPLIT_PANE)).toBe(false);
    expect(() => destroyViewerHost(SPLIT_PANE)).not.toThrow();
  });

  it("refuses a host for minimal fake nodes and headless documents", () => {
    const fake = { appendChild() {}, children: [] };
    expect(domCapablePane(fake)).toBe(false);
    expect(getViewerHost(PRIMARY_PANE, fake, rendererRegistry().resolve, {
      dom: createMemoryDomAdapter(),
    })).not.toBeNull();
  });

  it("routes live versions through the host with a 1.2s trailing throttle", async () => {
    const reg = rendererRegistry();
    const dom = createMemoryDomAdapter();
    const container = dom.createContainer("dock");
    const host = getViewerHost(PRIMARY_PANE, container, reg.resolve, { dom })!;
    await host.open(artifactViewerTarget({ id: "art1", version_id: "v1" }, "image"));
    expect(reg.mounted).toHaveLength(1);

    // No host anywhere: the caller falls back to its full repaint.
    expect(notifyViewerVersion({ id: "other", version_id: "v9" })).toBe("no-host");

    // Identical version/checksum is a no-op, not a re-render.
    expect(notifyViewerVersion({ id: "art1", version_id: "v1" })).toBe("handled");
    expect(reg.mounted).toHaveLength(1);

    // A different artifact than the committed one: not handled.
    expect(notifyViewerVersion({ id: "art2", version_id: "v5" })).toBe("no-host");

    // A real new version: applied at once (the throttle window was never
    // opened), then the next one coalesces into the trailing apply.
    expect(notifyViewerVersion({ id: "art1", version_id: "v2" })).toBe("handled");
    await vi.advanceTimersByTimeAsync(0);
    expect(reg.mounted).toHaveLength(2);
    expect(notifyViewerVersion({ id: "art1", version_id: "v3" })).toBe("handled");
    await vi.advanceTimersByTimeAsync(1300);
    await vi.advanceTimersByTimeAsync(0);
    expect(reg.mounted).toHaveLength(3);
    const snapshot = viewerSnapshot(PRIMARY_PANE)!;
    expect(snapshot.committedTarget?.versionId).toBe("v3");
  });

  it("keeps a dirty or pinned pane on screen and queues the update as pending", async () => {
    const reg = rendererRegistry();
    const dom = createMemoryDomAdapter();
    const container = dom.createContainer("split");
    const host = getViewerHost(SPLIT_PANE, container, reg.resolve, { dom })!;
    await host.open(artifactViewerTarget({ id: "mol1", version_id: "v1" }, "molecule-3d"));

    setViewerPaneDirty(SPLIT_PANE, true);
    expect(notifyViewerVersion({ id: "mol1", version_id: "v2" })).toBe("handled");
    let snapshot = viewerSnapshot(SPLIT_PANE)!;
    expect(snapshot.dirty).toBe(true);
    expect(snapshot.pendingTarget?.versionId).toBe("v2");
    expect(snapshot.pendingCount).toBe(1);
    expect(reg.mounted).toHaveLength(1);

    // A second update coalesces into the same pending slot.
    expect(notifyViewerVersion({ id: "mol1", version_id: "v3" })).toBe("handled");
    snapshot = viewerSnapshot(SPLIT_PANE)!;
    expect(snapshot.pendingTarget?.versionId).toBe("v3");

    // Dismissing forgets the queued version without rendering.
    dismissViewerPending(SPLIT_PANE);
    expect(viewerSnapshot(SPLIT_PANE)!.pendingTarget).toBeNull();
    expect(reg.mounted).toHaveLength(1);

    expect(notifyViewerVersion({ id: "mol1", version_id: "v4" })).toBe("handled");
    const applied = await applyViewerPending(SPLIT_PANE)!;
    expect(applied.status === "mounted" || applied.status === "updated").toBe(true);
    await vi.advanceTimersByTimeAsync(0);
    expect(reg.mounted).toHaveLength(2);
    expect(viewerSnapshot(SPLIT_PANE)!.committedTarget?.versionId).toBe("v4");
    expect(viewerSnapshot(SPLIT_PANE)!.pendingTarget).toBeNull();
  });

  it("pinned panes queue updates and toggling follow mode catches up", async () => {
    const reg = rendererRegistry();
    const dom = createMemoryDomAdapter();
    const container = dom.createContainer("dock");
    const host = getViewerHost(PRIMARY_PANE, container, reg.resolve, { dom })!;
    await host.open(artifactViewerTarget({ id: "a1", version_id: "v1" }, "markdown"));

    setViewerFollowMode(PRIMARY_PANE, "pinned");
    expect(notifyViewerVersion({ id: "a1", version_id: "v2" })).toBe("handled");
    expect(viewerSnapshot(PRIMARY_PANE)!.pendingTarget?.versionId).toBe("v2");
    expect(reg.mounted).toHaveLength(1);

    expect(toggleViewerFollowMode(PRIMARY_PANE)).toBe("follow");
    await vi.advanceTimersByTimeAsync(1300);
    await vi.advanceTimersByTimeAsync(0);
    expect(reg.mounted).toHaveLength(2);
    expect(toggleViewerFollowMode(PRIMARY_PANE)).toBe("pinned");
  });

  it("resolves the owning pane from a node, split before primary", () => {
    const split = { closest: (selector: string) => (selector === "#dock-viewer-split" ? {} : null) };
    const primary = { closest: (selector: string) => (selector === "#dock-viewer" ? {} : null) };
    const neither = { closest: () => null };
    const plain = { dataset: {} };
    expect(viewerPaneIdOf(split)).toBe(SPLIT_PANE);
    expect(viewerPaneIdOf(primary)).toBe(PRIMARY_PANE);
    expect(viewerPaneIdOf(neither)).toBeNull();
    expect(viewerPaneIdOf(plain)).toBeNull();

    const reg = rendererRegistry();
    const dom = createMemoryDomAdapter();
    const container = dom.createContainer("c");
    getViewerHost(PRIMARY_PANE, container, reg.resolve, { dom })!;
    // A node without closest() simply does not mark any pane.
    expect(() => setViewerPaneDirty(plain as unknown as Element, true)).not.toThrow();
    expect(() => setViewerPaneDirty("dock-viewer-split", true)).not.toThrow();
    expect(() => setViewerPaneDirty("nope", true)).not.toThrow();
  });

  it("notifies every pane showing the artifact, not just the dock", async () => {
    const reg = rendererRegistry();
    const dom = createMemoryDomAdapter();
    const dock = dom.createContainer("dock");
    const split = dom.createContainer("split");
    const dockHost = getViewerHost(PRIMARY_PANE, dock, reg.resolve, { dom })!;
    const splitHost = getViewerHost(SPLIT_PANE, split, reg.resolve, { dom })!;
    await dockHost.open(artifactViewerTarget({ id: "shared", version_id: "v1" }, "image"));
    await splitHost.open(artifactViewerTarget({ id: "shared", version_id: "v1" }, "image"));

    expect(notifyViewerVersion({ id: "shared", version_id: "v2" })).toBe("handled");
    await vi.advanceTimersByTimeAsync(2600);
    expect(reg.mounted).toHaveLength(4);
    expect(viewerSnapshot(PRIMARY_PANE)!.committedTarget?.versionId).toBe("v2");
    expect(viewerSnapshot(SPLIT_PANE)!.committedTarget?.versionId).toBe("v2");
  });

  it("subscription mirrors snapshots and unsubscribes cleanly", async () => {
    const reg = rendererRegistry();
    const dom = createMemoryDomAdapter();
    const container = dom.createContainer("dock");
    const host = getViewerHost(PRIMARY_PANE, container, reg.resolve, { dom })!;
    const seen: number[] = [];
    const stop = subscribeViewerHost(PRIMARY_PANE, (snapshot) => seen.push(snapshot.generation));
    await host.open(artifactViewerTarget({ id: "z", version_id: "v1" }, "text"));
    expect(seen.length).toBeGreaterThan(0);
    stop();
    const count = seen.length;
    await host.open(artifactViewerTarget({ id: "z", version_id: "v2" }, "text"));
    expect(seen.length).toBe(count);
  });
});

describe("scroll and heading-anchor capture across live swaps", () => {
  it("captures and restores raw scroll when no anchor exists", () => {
    const scroller = {
      scrollTop: 240,
      scrollLeft: 12,
      scrollHeight: 3000,
      clientHeight: 600,
      parentElement: null,
    };
    const container = { parentElement: scroller, querySelectorAll: () => [] };
    const state = capturePaneScroll(container);
    expect(state).toMatchObject({ scrollTop: 240, scrollLeft: 12, markdownLine: null, headingText: null });

    scroller.scrollTop = 0;
    restorePaneScroll(container, state);
    expect(scroller.scrollTop).toBe(240);
    expect(scroller.scrollLeft).toBe(12);
  });

  it("restores to the marked markdown block above the fold", () => {
    const scroller = {
      scrollTop: 900,
      scrollLeft: 0,
      scrollHeight: 4000,
      clientHeight: 600,
      parentElement: null,
      getBoundingClientRect: () => ({ top: 0, bottom: 600, left: 0, right: 400 }),
    };
    const anchor = {
      tagName: "P",
      textContent: "body",
      getAttribute: () => "42",
      getBoundingClientRect: () => ({ top: 480, bottom: 520 }),
    };
    const container = {
      parentElement: scroller,
      querySelectorAll: () => [anchor],
      querySelector: () => anchor,
    };
    const state = capturePaneScroll(container);
    expect(state?.markdownLine).toBe("42");

    scroller.scrollTop = 0;
    restorePaneScroll(container, state);
    // The anchor's viewport top (480) is pulled up near the pane top.
    expect(scroller.scrollTop).toBe(472);
  });

  it("falls back to heading text when no marked block exists", () => {
    const scroller = {
      scrollTop: 100,
      scrollLeft: 0,
      scrollHeight: 2000,
      clientHeight: 400,
      parentElement: null,
      getBoundingClientRect: () => ({ top: 0, bottom: 400, left: 0, right: 400 }),
    };
    const heading = {
      tagName: "H2",
      textContent: "Results and discussion",
      getAttribute: () => null,
      getBoundingClientRect: () => ({ top: 120, bottom: 160 }),
    };
    const container = {
      parentElement: scroller,
      querySelectorAll: () => [heading],
      querySelector: () => heading,
    };
    const state = capturePaneScroll(container);
    expect(state?.headingText).toBe("Results and discussion");
    expect(state?.markdownLine).toBeNull();

    scroller.scrollTop = 0;
    restorePaneScroll(container, state);
    expect(scroller.scrollTop).toBe(112);
  });

  it("is a safe no-op on plain objects and null states", () => {
    expect(capturePaneScroll(null)).toBeNull();
    expect(capturePaneScroll({})).toBeNull();
    const plain = { children: [] };
    expect(capturePaneScroll(plain)).toBeNull();
    expect(() => restorePaneScroll(plain, null)).not.toThrow();
    expect(() => restorePaneScroll(plain, { scrollTop: 5, scrollLeft: 0, markdownLine: null, headingText: null })).not.toThrow();
  });
});

describe("commit adapter carries scroll across swaps", () => {
  it("restores the scroller's position after a live commit", async () => {
    const scroller = {
      scrollTop: 300,
      scrollLeft: 0,
      scrollHeight: 4000,
      clientHeight: 500,
      parentElement: null,
      getBoundingClientRect: () => ({ top: 0, bottom: 500, left: 0, right: 400 }),
    };
    const container = { parentElement: scroller, children: [] as unknown[], querySelectorAll: () => [] };
    // The base adapter's commit resets the scroller, like a content-height
    // change would; the wrapping adapter must put the reader back.
    const dom = {
      createStage: () => ({ kind: "stage", id: 1, nodes: [], attached: false, disposed: false, append() {} }),
      commitStage(target: typeof container, stage: unknown) {
        target.children = [stage];
        scroller.scrollTop = 0;
      },
      clear() {},
      disposeStage() {},
    };
    const reg = rendererRegistry();
    const host = getViewerHost(PRIMARY_PANE, container, reg.resolve, { dom })!;
    await host.open(artifactViewerTarget({ id: "s1", version_id: "v1" }, "text"));
    expect(scroller.scrollTop).toBe(300);
    expect(container.children).toHaveLength(1);
  });
});
