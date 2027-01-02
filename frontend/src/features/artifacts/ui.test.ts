import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { activeTab, openTabs } from "../../stores/ui";
import { artifactTabKey, syncArtifactVersion } from "./cache";
import { dockArtifact } from "../../stores/artifacts";
import { resetStoreFields } from "../../stores/signal-field";
import { setArtifactsFetch } from "./api";
import { jsonResponse } from "./http-stub";
import { viewerVersionState } from "./state";
import type { ArtifactRow, ArtifactVersionRow } from "./types";
import {
  addOpenTab,
  closeTab,
  setActiveTab,
  applyArtifactDeepLink,
  consumeArtifactDeepLink,
  openArtifactRef,
  openViewer,
} from "./ui";

const versions: ArtifactVersionRow[] = [
  { version_id: "v-new", is_latest: true, ordinal: 2 },
  { version_id: "v-old", is_latest: false, ordinal: 1 },
];

describe("M-03 deep-link apply / openViewer", () => {
  beforeEach(() => {
    resetStoreFields();
    viewerVersionState.value = null;
    setArtifactsFetch(async () => jsonResponse({ versions }));
  });

  afterEach(() => {
    setArtifactsFetch(null);
  });

  it("omitted version_id opens latest without pinning _exactVersion", async () => {
    await applyArtifactDeepLink({ artifactId: "art-1", versionId: null });
    expect(viewerVersionState.value?.status).toBe("latest");
    const docked = dockArtifact.value as ArtifactRow;
    expect(docked._exactVersion).toBeUndefined();
    expect(docked.version_id).toBe("v-new");
  });

  it("provided version_id opens the exact snapshot", async () => {
    await applyArtifactDeepLink({ artifactId: "art-1", versionId: "v-old" });
    expect(viewerVersionState.value?.status).toBe("exact");
    const docked = dockArtifact.value as ArtifactRow;
    expect(docked._exactVersion).toBe(true);
    expect(docked.version_id).toBe("v-old");
  });

  it("stale exact version does not silently open latest", async () => {
    await applyArtifactDeepLink({ artifactId: "art-1", versionId: "v-missing" });
    expect(viewerVersionState.value?.status).toBe("stale");
    if (viewerVersionState.value?.status === "stale") {
      expect(viewerVersionState.value.versionId).toBe("v-missing");
      expect(viewerVersionState.value.latestVersionId).toBe("v-new");
    }
    const docked = dockArtifact.value as ArtifactRow;
    expect(docked.version_id).toBeUndefined();
    expect(docked._exactVersion).toBeUndefined();
  });

  it("not-found does not invent a latest artifact", async () => {
    setArtifactsFetch(async () => jsonResponse({ versions: [] }));
    await applyArtifactDeepLink({ artifactId: "nope", versionId: "v-old" });
    expect(viewerVersionState.value?.status).toBe("not-found");
    const docked = dockArtifact.value as ArtifactRow;
    expect(docked.id).toBe("nope");
    expect(docked.version_id).toBeUndefined();
  });

  it("a versions fetch failure is not-found, not a silent latest", async () => {
    setArtifactsFetch(async () => jsonResponse({ error: "boom" }, 500));
    await applyArtifactDeepLink({ artifactId: "art-1", versionId: "v-old" });
    expect(viewerVersionState.value?.status).toBe("not-found");
    expect((dockArtifact.value as ArtifactRow).version_id).toBeUndefined();
  });

  it("consumeArtifactDeepLink parses the query and pins exact version", async () => {
    await consumeArtifactDeepLink("?artifact=art-1&version_id=v-old");
    expect(viewerVersionState.value?.status).toBe("exact");
    expect((dockArtifact.value as ArtifactRow).version_id).toBe("v-old");
  });

  it("openViewer with version_id resolves exact and never falls back", async () => {
    await openViewer({ id: "art-1", version_id: "v-old" });
    expect(viewerVersionState.value?.status).toBe("exact");
    expect((dockArtifact.value as ArtifactRow).version_id).toBe("v-old");
    await openViewer({ id: "art-1", version_id: "v-missing" });
    expect(viewerVersionState.value?.status).toBe("stale");
    expect((dockArtifact.value as ArtifactRow).version_id).toBeUndefined();
  });

  it("keeps the selected row's stable owner while resolving an exact version", async () => {
    let release!: () => void;
    const held = new Promise<void>((resolve) => { release = resolve; });
    setArtifactsFetch(async () => { await held; return jsonResponse({ versions }); });
    const row: ArtifactRow = { id: "art-1", version_id: "v-old", root_frame_id: "original-frame", project_id: "original-project", producing_cell_id: "head-cell" };
    const pending = openViewer(row);
    row.root_frame_id = "changed-frame"; row.project_id = "changed-project";
    release(); await pending;
    expect(dockArtifact.value).toMatchObject({ root_frame_id: "original-frame", project_id: "original-project", version_id: "v-old", _exactVersion: true });
    expect((dockArtifact.value as ArtifactRow).producing_cell_id).toBeUndefined();
  });

  it("does not borrow ownership from another artifact or guess it for a bare deep link", async () => {
    await applyArtifactDeepLink({ artifactId: "art-1", versionId: "v-old" }, { id: "other", root_frame_id: "wrong-frame" });
    expect((dockArtifact.value as ArtifactRow).root_frame_id).toBeUndefined();
  });

  it("enriches an already open unknown exact tab and retains ownership after switching tabs", async () => {
    await applyArtifactDeepLink({ artifactId: "art-1", versionId: "v-old" });
    expect((dockArtifact.value as ArtifactRow).root_frame_id).toBeUndefined();
    await openViewer({ id: "art-1", version_id: "v-old", root_frame_id: "real-frame", project_id: "real-project", producing_cell_id: "wrong-head-cell" });
    openViewer({ id: "other" });
    setActiveTab(artifactTabKey({ id: "art-1", version_id: "v-old", _exactVersion: true }));
    expect(dockArtifact.value).toMatchObject({ root_frame_id: "real-frame", project_id: "real-project", version_id: "v-old" });
    expect((dockArtifact.value as ArtifactRow).producing_cell_id).toBeUndefined();
  });
});


describe("version-specific tabs", () => {
  beforeEach(() => resetStoreFields());
  it("keeps exact and latest side by side and closes only the selected identity", () => {
    const exact: ArtifactRow = { id: "a", version_id: "v1", _exactVersion: true };
    const latest: ArtifactRow = { id: "a", version_id: "v1" };
    addOpenTab(exact);
    addOpenTab(latest);
    expect(openTabs.value).toHaveLength(2);
    setActiveTab(artifactTabKey(exact));
    syncArtifactVersion({ id: "a", version_id: "v2" }, true);
    expect(dockArtifact.value).toBe(exact);
    expect(exact.version_id).toBe("v1");
    setActiveTab(artifactTabKey(latest));
    expect(viewerVersionState.value?.status).toBe("latest");
    expect((dockArtifact.value as ArtifactRow).version_id).toBe("v2");
    setActiveTab(artifactTabKey(exact));
    closeTab(artifactTabKey(exact));
    expect(openTabs.value).toEqual([latest]);
    expect(activeTab.value).toBe("a");
  });
  it("a missing pinned version cannot select an already open latest tab", async () => {
    const latest: ArtifactRow = { id: "a", version_id: "v-new" };
    addOpenTab(latest);
    setArtifactsFetch(async () => jsonResponse({ versions }));
    await applyArtifactDeepLink({ artifactId: "a", versionId: "missing" });
    expect(viewerVersionState.value?.status).toBe("stale");
    expect(dockArtifact.value).not.toBe(latest);
    setArtifactsFetch(null);
  });
  it("closing a background tab takes it off the tab bar (AUDIT A59)", () => {
    class Node {
      children: Node[] = []; className = ""; textContent = ""; title = "";
      classList = { add: (name: string) => { this.className += " " + name; } };
      onclick: ((event: { stopPropagation(): void }) => void) | null = null;
      set innerHTML(_value: string) { this.children = []; }      replaceChildren(...nodes: unknown[]): void {
        this.innerHTML = "";
        for (const node of nodes) this.appendChild(node as never);
      }

      appendChild(child: Node) { this.children.push(child); return child; }
    }
    const bar = new Node();
    vi.stubGlobal("document", { getElementById: (id: string) => (id === "dock-tabs" ? bar : null), createElement: () => new Node() });
    const names = () => bar.children.map((tab) => tab.children.find((node) => node.className === "t-name")?.textContent);
    try {
      addOpenTab({ id: "a", filename: "a.txt" });
      addOpenTab({ id: "b", filename: "b.txt" });
      setActiveTab("a");
      expect(names()).toEqual(["a.txt", "b.txt", "Notebook", "Action Timeline"]);
      closeTab("b");
      expect(activeTab.value).toBe("a");
      expect(names()).toEqual(["a.txt", "Notebook", "Action Timeline"]);
    } finally { vi.unstubAllGlobals(); }
  });
});


it("a failed session read shows Retry instead of an empty grid (AUDIT A26)", async () => {
  const { currentId } = await import("../../stores/session");
  const { renderFilesGrid } = await import("./ui");
  const { loadArtifacts } = await import("./load");
  const { filesReadFailed } = await import("./files-index");
  const { resetFilesIndexState } = await import("./state");
  const { filesT } = await import("./copy");
  const { translate } = await import("./api");
  class Node {
    children: Node[] = []; className = ""; textContent = ""; title = ""; src = "";
    dataset: Record<string, string> = {};
    onclick?: () => unknown;
    set innerHTML(_value: string) { this.children = []; }    replaceChildren(...nodes: unknown[]): void {
      this.innerHTML = "";
      for (const node of nodes) this.appendChild(node as never);
    }

    appendChild(child: Node) { this.children.push(child); return child; }
    setAttribute() {}
  }
  const walk = (node: Node): Node[] => [node, ...node.children.flatMap(walk)];
  const list = new Node();
  vi.stubGlobal("document", {
    getElementById: (id: string) => (id === "results-list" ? list : id === "results-count" ? new Node() : null),
    createElement: () => new Node(),
  });
  resetStoreFields();
  resetFilesIndexState();
  let reads = 0;
  setArtifactsFetch(async () => {
    reads += 1;
    return reads === 1
      ? jsonResponse({ error: "daemon restarting" }, 503)
      : jsonResponse([{ id: "x", filename: "x.bin", content_type: "application/octet-stream" }]);
  });
  try {
    currentId.value = "s";
    await loadArtifacts("s");
    renderFilesGrid();
    const texts = walk(list).map((node) => node.textContent);
    expect(texts).toContain(filesT("files.read.failed"));
    expect(texts).not.toContain(translate("files.empty"));
    walk(list).find((node) => node.textContent === translate("common.retry"))?.onclick?.();
    await vi.waitFor(() => expect(filesReadFailed()).toBe(false));
    expect(reads).toBe(2);
    renderFilesGrid();
    expect(walk(list).some((node) => node.className === "art")).toBe(true);
    expect(walk(list).some((node) => node.className.includes("files-read-error"))).toBe(false);
  } finally {
    vi.unstubAllGlobals();
    setArtifactsFetch(null);
    resetStoreFields();
  }
});


it("the Files grid says Loading, not empty, while the project index read is in flight (AUDIT A63)", async () => {
  const { filesScope } = await import("../../stores/artifacts");
  const { project } = await import("../../stores/session");
  const { renderFilesGrid } = await import("./ui");
  const { browseFiles } = await import("./files-index");
  const { resetFilesIndexState } = await import("./state");
  const { translate } = await import("./api");
  class Node {
    children: Node[] = []; className = ""; textContent = "";
    set innerHTML(_value: string) { this.children = []; }    replaceChildren(...nodes: unknown[]): void {
      this.innerHTML = "";
      for (const node of nodes) this.appendChild(node as never);
    }

    appendChild(child: Node) { this.children.push(child); return child; }
    setAttribute() {}
  }
  const list = new Node();
  const count = new Node();
  vi.stubGlobal("document", {
    getElementById: (id: string) => (id === "results-list" ? list : id === "results-count" ? count : null),
    createElement: () => new Node(),
  });
  resetStoreFields();
  resetFilesIndexState();
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  setArtifactsFetch(async () => { await held; return jsonResponse({ artifacts: [], next_cursor: null, has_more: false }); });
  try {
    filesScope.value = "project";
    project.value = "p";
    const reading = browseFiles({ reset: true });
    renderFilesGrid();
    expect(list.children.map((node) => node.textContent)).toEqual([translate("common.loading")]);
    expect(count.textContent).toBe("…");
    release();
    await reading;
    renderFilesGrid();
    expect(list.children.map((node) => node.textContent)).toEqual([translate("files.emptyProject")]);
    expect(count.textContent).toBe("0");
  } finally {
    vi.unstubAllGlobals();
    setArtifactsFetch(null);
    resetStoreFields();
  }
});


it("fullscreen download keeps the selected immutable version", async () => {
  const { openArtifact } = await import("../../islands/viewer");
  const download = { style: { display: "" }, href: "", setAttribute: vi.fn() };
  vi.stubGlobal("document", { querySelector: (selector: string) => selector === "#modal-download" ? download : null });
  try {
    openArtifact({ id: "a", filename: "table.csv", version_id: "v1", _exactVersion: true });
    expect(download.href).toBe("/v2/artifacts/a/versions?version_id=v1");
    expect(download.setAttribute).toHaveBeenCalledWith("download", "table.csv");
  } finally { vi.unstubAllGlobals(); }
});


it("conversation strip tiles open the latest tab rather than pinning the head at click time", async () => {
  const { artifacts } = await import("../../stores/artifacts");
  const { renderConversationArtifacts } = await import("./ui");
  class Node {
    children: Node[] = []; textContent = ""; className = ""; id = ""; src = "";
    onclick?: () => unknown;
    appendChild(child: Node) { this.children.push(child); return child; }
    insertBefore(child: Node) { this.children.push(child); return child; }
    querySelector() { return null; }
    remove() {}
  }
  resetStoreFields();
  viewerVersionState.value = null;
  const requests: string[] = [];
  const fetcher = vi.fn(async (url: string) => { requests.push(url); return jsonResponse({ versions }); });
  setArtifactsFetch(fetcher);
  // The list serializer stamps every row with the head's version_id.
  artifacts.value = [{ id: "art-1", filename: "notes.txt", content_type: "text/plain", version_id: "v-new", latest_version_id: "v-new" }];
  const host = new Node();
  vi.stubGlobal("document", {
    querySelectorAll: () => [],
    querySelector: () => null,
    getElementById: (id: string) => id === "messages" ? host : null,
    createElement: () => new Node(),
  });
  try {
    renderConversationArtifacts();
    const walk = (node: Node): Node[] => [node, ...node.children.flatMap(walk)];
    const tile = walk(host).find((node) => node.className === "tile");
    expect(tile).toBeDefined();
    await tile?.onclick?.();
    const state = viewerVersionState.value as { status?: string } | null;
    expect(state?.status).toBe("latest");
    const tabs = openTabs.value as ArtifactRow[];
    expect(tabs.map((row) => [row.id, row._exactVersion])).toEqual([["art-1", undefined]]);
    expect(activeTab.value).toBe("art-1");
    // openViewer would have resolved the pin through /versions; presentViewer
    // only lets the viewer read the latest bytes.
    expect(requests.some((url) => url.includes("/versions"))).toBe(false);
    for (let i = 0; i < 4; i++) await Promise.resolve();
  } finally {
    vi.unstubAllGlobals();
    setArtifactsFetch(null);
    resetStoreFields();
  }
});


it("openArtifactRef resolves uncached version_id via /osd/artifacts/resolve without requesting /artifacts/v-old/versions", async () => {
  resetStoreFields();
  viewerVersionState.value = null;
  const requests: string[] = [];
  setArtifactsFetch(async (url: string) => {
    requests.push(url);
    if (url.includes("/osd/artifacts/resolve")) {
      return jsonResponse({
        ok: true,
        matched_by: "version",
        artifact_id: "art-1",
        version_id: "v-old",
        filename: "summary.csv",
      });
    }
    return jsonResponse({ versions });
  });
  try {
    await openArtifactRef("v-old");
    expect(requests.some((url) => url.includes("/osd/artifacts/resolve?ref=v-old"))).toBe(true);
    expect(requests.some((url) => url.includes("/artifacts/v-old/versions"))).toBe(false);
    expect(requests.some((url) => url.includes("/artifacts/art-1/versions"))).toBe(true);
    const state = viewerVersionState.value as { status?: string } | null;
    expect(state?.status).toBe("exact");
    const docked = dockArtifact.value as ArtifactRow;
    expect(docked._exactVersion).toBe(true);
    expect(docked.id).toBe("art-1");
    expect(docked.version_id).toBe("v-old");
  } finally {
    setArtifactsFetch(null);
    resetStoreFields();
  }
});


it("conversation strip repaints reuse thumbnail reads and blob URLs (A2/D13)", async () => {
  const { artifacts } = await import("../../stores/artifacts");
  const { renderConversationArtifacts } = await import("./ui");
  const created: string[] = [];
  const revoked: string[] = [];
  let n = 0;
  vi.stubGlobal("URL", {
    createObjectURL: () => {
      const url = `blob:${++n}`;
      created.push(url);
      return url;
    },
    revokeObjectURL: (url: string) => {
      revoked.push(url);
    },
  });
  class Node {
    tagName: string;
    children: Node[] = [];
    parent: Node | null = null;
    className = "";
    textContent = "";
    title = "";
    src = "";
    dataset: Record<string, string> = {};
    style = { setProperty: () => {} };
    root: boolean;
    onclick?: () => unknown;
    classList = {
      add: (...names: string[]) => {
        for (const name of names) {
          if (!this.className.split(/\s+/).includes(name)) {
            this.className = (this.className ? this.className + " " : "") + name;
          }
        }
      },
      remove: (...names: string[]) => {
        this.className = this.className.split(/\s+/).filter((c) => c && !names.includes(c)).join(" ");
      },
      contains: (name: string) => this.className.split(/\s+/).includes(name),
      toggle: (name: string, on?: boolean) => {
        const next = on === undefined ? !this.className.split(/\s+/).includes(name) : on;
        if (next) this.classList.add(name);
        else this.classList.remove(name);
        return next;
      },
    };
    constructor(tag = "div", root = false) {
      this.tagName = tag;
      this.root = root;
    }
    get isConnected(): boolean {
      let node: Node | null = this;
      while (node) {
        if (node.root) return true;
        node = node.parent;
      }
      return false;
    }
    appendChild(child: Node) {
      child.parent = this;
      this.children.push(child);
      return child;
    }
    insertBefore(child: Node, ref: Node | null) {
      child.parent = this;
      const at = ref ? this.children.indexOf(ref) : -1;
      if (at < 0) this.children.push(child);
      else this.children.splice(at, 0, child);
      return child;
    }
    replaceChildren(...nodes: Node[]) {
      for (const child of this.children) child.parent = null;
      this.children = [];
      for (const child of nodes) this.appendChild(child);
    }
    remove() {
      if (!this.parent) return;
      this.parent.children = this.parent.children.filter((child) => child !== this);
      this.parent = null;
    }
    querySelector() {
      return null;
    }
    setAttribute() {}
  }
  const host = new Node("div", true);
  vi.stubGlobal("document", {
    querySelectorAll: (selector: string) => {
      if (selector === ".generated, .uploaded") {
        return host.children.filter((child) => child.className === "generated" || child.className === "uploaded");
      }
      return [];
    },
    querySelector: () => null,
    getElementById: (id: string) => (id === "messages" ? host : null),
    createElement: (tag: string) => new Node(tag),
  });
  resetStoreFields();
  const reads: string[] = [];
  setArtifactsFetch(async (url) => {
    reads.push(url);
    return new Response(new Uint8Array([1, 2, 3, 4]));
  });
  artifacts.value = [{ id: "pic", filename: "plot.png", content_type: "image/png", version_id: "v1", size_bytes: 4 }];
  const walk = (node: Node): Node[] => [node, ...node.children.flatMap(walk)];
  const srcs = () => host.children
    .filter((child) => child.className === "generated")
    .flatMap(walk)
    .filter((node) => node.className === "tile")
    .map((tile) => walk(tile).map((node) => node.src).find(Boolean));
  try {
    renderConversationArtifacts();
    await vi.waitFor(() => expect(srcs()).toEqual(["blob:1"]));
    expect(reads).toHaveLength(1);
    renderConversationArtifacts();
    await vi.waitFor(() => expect(srcs()).toEqual(["blob:1"]));
    for (let i = 0; i < 6; i++) await new Promise((resolve) => setTimeout(resolve, 0));
    expect(reads).toHaveLength(1);
    expect(created).toEqual(["blob:1"]);
    expect(revoked).toEqual([]);
    expect(n).toBe(1);
  } finally {
    vi.unstubAllGlobals();
    setArtifactsFetch(null);
    resetStoreFields();
  }
});


it("text comparison encodes artifact ids once and passes raw ids to artUrl (D16/B9)", async () => {
  const { textComparisonLinks } = await import("./FigureCompare");
  const { artUrl } = await import("./cache");
  resetStoreFields();
  try {
    const links = textComparisonLinks(
      "art/1 a",
      { version_id: "v1", ordinal: 1, filename: "a.txt" },
      { version_id: "v2", ordinal: 2, filename: "a.txt" },
    );
    expect(links.diffPath).toBe("/artifacts/art%2F1%20a/diff?from=v1&to=v2");
    expect(links.diffPath).not.toContain("%252F");
    expect(links.downloads).toEqual([
      "/v2/artifacts/art%2F1%20a/versions?version_id=v1",
      "/v2/artifacts/art%2F1%20a/versions?version_id=v2",
    ]);
    expect(artUrl({ id: "art/1 a" })).toBe("/v2/artifacts/art%2F1%20a");
  } finally {
    resetStoreFields();
  }
});

describe("Wave 3A dock roving tablist & drag-and-drop local preview", () => {
  it("moves focus and active tab across #dock-tabs with ArrowLeft/ArrowRight/Home/End", async () => {
    const { renderDockTabs } = await import("./ui");
    resetStoreFields();
    class TabNode {
      children: TabNode[] = [];
      className = "";
      title = "";
      type = "";
      innerHTML = "";
      textContent = "";
      tabIndex = -1;
      dataset: Record<string, string> = {};
      attrs: Record<string, string> = {};
      focusCount = 0;
      onclick: ((e?: unknown) => void) | null = null;
      onkeydown: ((e: unknown) => void) | null = null;
      constructor(readonly tagName = "div") {}
      classList = {
        add: (c: string) => {
          if (!this.className.split(/\s+/).includes(c)) this.className = (this.className + " " + c).trim();
        },
        remove: (c: string) => {
          this.className = this.className.split(/\s+/).filter((t) => t && t !== c).join(" ");
        },
        toggle: () => false,
        contains: (c: string) => this.className.split(/\s+/).includes(c),
      };
      appendChild(child: TabNode) { this.children.push(child); return child; }
      replaceChildren(...nodes: TabNode[]) { this.children = [...nodes]; }
      setAttribute(k: string, val: string) { this.attrs[k] = val; }
      toggleAttribute() {}
      focus() { this.focusCount += 1; }
      click() { this.onclick?.({}); }
    }
    const bar = new TabNode("div");
    const dockEl = new TabNode("aside");
    vi.stubGlobal("document", {
      getElementById: (id: string) => (id === "dock-tabs" ? bar : id === "rightdock" ? dockEl : null),
      createElement: (tag: string) => new TabNode(tag),
    });
    try {
      const a1: ArtifactRow = { id: "a1", filename: "one.csv" };
      const a2: ArtifactRow = { id: "a2", filename: "two.csv" };
      const a3: ArtifactRow = { id: "a3", filename: "three.csv" };
      openTabs.value = [a1, a2, a3];
      activeTab.value = "a1";
      renderDockTabs();
      expect(bar.attrs.role).toBe("tablist");
      expect(bar.children[0]!.tabIndex).toBe(0);
      expect(bar.children[0]!.attrs.role).toBe("tab");
      expect(bar.children[0]!.attrs["aria-selected"]).toBe("true");
      expect(bar.children[1]!.tabIndex).toBe(-1);

      const fire = (idx: number, key: string) => {
        const target = bar.children[idx]!;
        target.onkeydown?.({ target, key, isComposing: false, keyCode: 0, preventDefault: vi.fn() });
      };
      fire(0, "ArrowRight");
      expect(activeTab.value).toBe("a2");
      expect(bar.children[1]!.focusCount).toBe(1);
      expect(bar.children[1]!.tabIndex).toBe(0);

      fire(1, "End");
      expect(activeTab.value).toBe("a3");
      expect(bar.children[2]!.focusCount).toBe(1);

      fire(2, "ArrowLeft");
      expect(activeTab.value).toBe("a2");

      fire(1, "Home");
      expect(activeTab.value).toBe("a1");
    } finally {
      vi.unstubAllGlobals();
      resetStoreFields();
    }
  });

  it("creates an instant local preview tab on dock drop, forwards one upload, and swaps when artifact arrives", async () => {
    const { openLocalPreviewTabs, replaceLocalPreviewTab } = await import("./ui");
    resetStoreFields();
    const uploadFiles = vi.fn(async () => [{ filename: "plot.png", ok: true }]);
    const createObjectURL = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:drop-1");
    const revokeObjectURL = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    vi.stubGlobal("uploadFiles", uploadFiles);
    vi.stubGlobal("window", { uploadFiles });
    try {
      const file = new File(["png"], "plot.png", { type: "image/png" });
      openLocalPreviewTabs([file]);
      expect(uploadFiles).toHaveBeenCalledTimes(1);
      expect(uploadFiles).toHaveBeenCalledWith([file]);
      expect(createObjectURL).toHaveBeenCalledWith(file);
      const localTab = (openTabs.value as ArtifactRow[])[0]!;
      expect(localTab._localPreview).toBe(true);
      expect(localTab._localUrl).toBe("blob:drop-1");
      expect(dockArtifact.value).toBe(localTab);

      replaceLocalPreviewTab("srv-1", {
        filename: "plot.png",
        path: "plots/plot.png",
        content_type: "image/png",
        version_id: "v1",
        latest_sha256: "a".repeat(64),
        project_id: "proj-1",
      });
      expect(revokeObjectURL).toHaveBeenCalledWith("blob:drop-1");
      const finalTab = (openTabs.value as ArtifactRow[])[0]!;
      expect(finalTab.id).toBe("srv-1");
      expect(finalTab.checksum).toBe("a".repeat(64));
      expect(finalTab.path).toBe("plots/plot.png");
      expect(finalTab.project_id).toBe("proj-1");
      expect(finalTab._localPreview).toBeUndefined();
    } finally {
      createObjectURL.mockRestore();
      revokeObjectURL.mockRestore();
      vi.unstubAllGlobals();
      resetStoreFields();
    }
  });
});
