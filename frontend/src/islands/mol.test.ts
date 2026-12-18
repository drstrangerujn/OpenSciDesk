import { readFileSync, readdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";
import { _molView } from "../stores/artifacts";
import { currentId } from "../stores/session";
import { resetStoreFields } from "../stores/signal-field";
import { filesT, readFailureText } from "../features/artifacts/copy";
import { abortPreviewReads, beginPreviewRead } from "../features/artifacts/api";
import { formatDockingViewPrompt, forgetMolViews, MOL_VENDOR_SRC, molRetheme, molTeardown, molViewFor, molecule, rememberMolView } from "./mol";
import { clearComposerStructuredRefs, composerStructuredRefs } from "../features/send/composer-context";

const here = dirname(fileURLToPath(import.meta.url));
const artifactsDir = join(here, "../features/artifacts");

const CDN = "https://3Dmol.org/build/3Dmol-min.js";
const STATIC_IMPORT = /(?:from|import)\s*\(?\s*['"][^'"]*3dmol[^'"]*['"]/i;
const REQUIRE_3DMOL = /require\s*\(\s*['"][^'"]*3dmol[^'"]*['"]/i;

describe("docking view reference", () => {
  it("retains the filename, full camera vector and selected residue", () => {
    const prompt = formatDockingViewPrompt("pose.pdb", [10, -3.14159265359, 0], "链 A · TYR123 · CA");
    expect(prompt).toContain("pose.pdb");
    expect(prompt).toContain("[10,-3.14159265359,0]");
    expect(prompt).toContain("链 A · TYR123 · CA");
    expect(prompt).toContain("重绘对接图");
  });

  it("omits an unavailable camera vector and residue", () => {
    const prompt = formatDockingViewPrompt("apo.pdb", []);
    expect(prompt).toContain("apo.pdb");
    expect(prompt).not.toMatch(/getView|\[\]|选中残基|undefined/);
  });
});

function codeLines(src: string): string[] {
  return src.split("\n").filter((line) => {
    const stripped = line.trim();
    return stripped !== "" && !stripped.startsWith("//") && !stripped.startsWith("*");
  });
}

function collectLaneSources(): Array<{ path: string; src: string }> {
  const files: Array<{ path: string; src: string }> = [];
  for (const name of readdirSync(here)) {
    if (!name.endsWith(".ts") || name.endsWith(".test.ts")) continue;
    files.push({ path: join(here, name), src: readFileSync(join(here, name), "utf8") });
  }
  files.push({
    path: join(artifactsDir, "renderers.ts"),
    src: readFileSync(join(artifactsDir, "renderers.ts"), "utf8"),
  });
  return files;
}

describe("3Dmol lazy injection (app.js:9665-9672)", () => {
  it("loads only the vendored script URL", () => {
    expect(MOL_VENDOR_SRC).toBe("/static/vendor/3Dmol-min.js");
  });

  it("loads only the vendored script without any CDN URL reference", () => {
    const src = readFileSync(join(here, "mol.ts"), "utf8");
    expect(src).not.toContain(CDN);
    expect(src).toContain('s.src = MOL_VENDOR_SRC');
    expect(src).toContain("Vendored copy only");
    const inject = src.slice(src.indexOf("Vendored copy only"));
    expect(inject).toContain("document.head.appendChild(s)");
    expect(inject).toContain("el(\"script\")");
  });

  it("has no static import of 3Dmol and no live CDN URL in lane sources", () => {
    const files = collectLaneSources();
    const offenders: string[] = [];
    for (const file of files) {
      if (STATIC_IMPORT.test(file.src) || REQUIRE_3DMOL.test(file.src)) {
        offenders.push(`${file.path}: static import/require of 3Dmol`);
      }
      for (const line of codeLines(file.src)) {
        if (line.includes(CDN) || /https?:\/\/3[Dd]mol\.org/.test(line)) {
          offenders.push(`${file.path}: live CDN URL: ${line.trim()}`);
        }
      }
    }
    expect(offenders).toEqual([]);
  });
});

describe("3Dmol viewer lifetimes (AUDIT A37)", () => {
  class FakeEl {
    children: FakeEl[] = [];
    parent: FakeEl | null = null;
    page = false;
    className = "";
    textContent = "";
    src = "";
    style: Record<string, string> = {};
    classList = { add() {}, remove() {} };
    attrs: Record<string, string> = {};
    onclick: (() => void) | null = null;
    onload: (() => void) | null = null;
    onerror: (() => void) | null = null;
    constructor(readonly tagName = "div") {}
    get isConnected(): boolean {
      return this.page || (!!this.parent && this.parent.isConnected);
    }
    set innerHTML(_value: string) {
      for (const child of this.children) child.parent = null;
      this.children = [];
    }    replaceChildren(...nodes: unknown[]): void {
      this.innerHTML = "";
      for (const node of nodes) this.appendChild(node as never);
    }

    appendChild(child: FakeEl): FakeEl {
      child.parent = this;
      this.children.push(child);
      return child;
    }
    setAttribute(name: string, value: string): void {
      this.attrs[name] = value;
    }
    remove(): void {
      if (this.parent) this.parent.children = this.parent.children.filter((node) => node !== this);
      this.parent = null;
    }
    contains(other: FakeEl): boolean {
      return this === other || this.children.some((child) => child.contains(other));
    }
    querySelector(): FakeEl | null {
      return this.children.find((node) => node.tagName === "canvas") ?? null;
    }
  }
  const walk = (node: FakeEl): FakeEl[] => [node, ...node.children.flatMap(walk)];
  const settle = () => new Promise<void>((resolve) => setTimeout(resolve, 0));

  function setup(sharedContext = false) {
    resetStoreFields();
    const head = new FakeEl("head");
    head.page = true;
    vi.stubGlobal("document", { head, createElement: (tag: string) => new FakeEl(tag) });
    const page = new FakeEl();
    page.page = true;
    const views: FakeEl[] = [];
    const sharedLoseContext = vi.fn();
    const sharedGl = { getExtension: () => ({ loseContext: sharedLoseContext }) };
    const runtime = {
      createViewer: vi.fn((view: FakeEl) => {
        views.push(view);
        const loseContext = sharedContext ? sharedLoseContext : vi.fn();
        const gl = sharedContext ? sharedGl : { getExtension: () => ({ loseContext }) };
        view.appendChild(Object.assign(new FakeEl("canvas"), {
          getContext: () => null, // 3Dmol may own an offscreen WebGL2 context.
        }));
        return {
          addModel: () => ({ selectedAtoms: () => [] }), setStyle() {}, zoomTo() {}, render: vi.fn(), clear: vi.fn(), loseContext,
          setBackgroundColor: vi.fn(),
          getRenderer: () => ({ getContext: () => gl }),
        };
      }),
    };
    let releaseA!: () => void;
    const heldA = new Promise<void>((resolve) => { releaseA = resolve; });
    const fetch = vi.fn(async (url: string) => {
      if (url === "/a.pdb") await heldA;
      return new Response("ATOM      1  CA  ALA A   1       0.000   0.000   0.000\n");
    });
    vi.stubGlobal("fetch", fetch);
    const host = (node: FakeEl) => node as unknown as HTMLElement;
    return { head, page, views, runtime, releaseA, fetch, host };
  }

  afterEach(() => {
    abortPreviewReads();
    molTeardown();
    vi.unstubAllGlobals();
    resetStoreFields();
  });

  it("inspects the docked ligand and quotes its camera even when snapshot upload fails", async () => {
    const { page, host } = setup();
    currentId.value = "session";
    const atom = { atom: "C1", resn: "LIG", resi: 4, chain: "B", hetflag: true, x: 1, y: 2, z: 3 };
    const setStyle = vi.fn();
    const addSurface = vi.fn(() => Promise.reject(new Error("no surface worker")));
    const addLabel = vi.fn();
    const removeAllLabels = vi.fn();
    const setClickable = vi.fn((_sel: unknown, _enabled: boolean, _pick: (a: typeof atom) => void) => {});
    vi.stubGlobal("$3Dmol", {
      SurfaceType: { VDW: 1 },
      createViewer: () => ({
        addModel: () => ({ selectedAtoms: () => [atom, { atom: "CA" }, { resn: "HOH", hetflag: true }] }),
        setStyle, addSurface, addLabel, removeAllLabels, setClickable,
        zoomTo() {}, render() {}, getView: () => [2, 4, 6], pngURI: () => "data:image/png;base64,AA==",
      }),
    });
    const fetch = vi.fn(async (url: string, _init?: RequestInit) =>
      url === "/pose.pdb" ? new Response("structure") : new Response("upload refused", { status: 413 }));
    vi.stubGlobal("fetch", fetch);
    const composer = { value: "Existing request", focus: vi.fn(), dispatchEvent: vi.fn() };
    vi.stubGlobal("document", {
      ...document,
      getElementById: (id: string) => id === "composer" ? composer : null,
      querySelector: () => null,
    });

    molecule(host(page), "/pose.pdb", "pose.pdb");
    await vi.waitFor(() => expect(setStyle).toHaveBeenCalledWith(
      { hetflag: true, not: { resn: ["HOH", "WAT", "DOD"] } },
      { stick: { colorscheme: "greenCarbon", radius: 0.22 } },
    ));
    expect(addSurface).toHaveBeenCalledWith(1, { opacity: 0.52 }, expect.objectContaining({ hetflag: false }));
    expect(walk(page).find((el) => el.className === "mol-style on")?.textContent).toBe("对接口袋");
    setClickable.mock.calls[0]![2](atom);
    expect(addLabel).toHaveBeenCalledWith("LIG4", expect.objectContaining({ position: atom }));
    expect(walk(page).find((el) => el.className === "mol-picked")?.textContent).toBe("链 B · LIG4 · C1");
    walk(page).find((el) => el.className === "mol-capture")!.onclick!();
    expect(composer.value).toContain("Existing request\n\n");
    expect(composer.value).toContain("[2,4,6]");
    expect(composer.value).toContain("链 B · LIG4 · C1");
    expect(composer.dispatchEvent.mock.calls[0]?.[0]).toMatchObject({ type: "input", bubbles: true });
    expect(composer.focus).toHaveBeenCalledOnce();
    await vi.waitFor(() => expect(fetch).toHaveBeenCalledWith("/api/v1/frames/session/uploads", expect.objectContaining({
      method: "POST", body: expect.any(FormData),
    })));
    walk(page).find((el) => el.className === "mol-clear-label")!.onclick!();
    expect(walk(page).find((el) => el.className === "mol-picked")?.textContent).toBe("");
    expect(removeAllLabels).toHaveBeenCalledTimes(2);
  });

  it("lets only the latest structure in a container create its viewer", async () => {
    const { page, views, runtime, releaseA, host } = setup();
    vi.stubGlobal("$3Dmol", runtime);
    const first = page.appendChild(new FakeEl());
    const second = first;
    beginPreviewRead(host(first));
    molecule(host(first), "/a.pdb", "a.pdb");
    molecule(host(second), "/b.pdb", "b.pdb");
    await vi.waitFor(() => expect(views).toHaveLength(1));
    releaseA();
    for (let i = 0; i < 3; i++) await settle();
    expect(views).toHaveLength(1);
    expect(walk(second)).toContain(views[0]);
    expect(_molView.value).toBe(views[0]);
  });

  it.each([false, true])("keeps dock and fullscreen alive with shared context = %s", async (shared) => {
    const { page, views, runtime, releaseA, host } = setup(shared);
    vi.stubGlobal("$3Dmol", runtime);
    const dock = page.appendChild(new FakeEl());
    const modal = page.appendChild(new FakeEl());
    const modalBody = modal.appendChild(new FakeEl());
    beginPreviewRead(host(modal));
    molecule(host(dock), "/a.pdb", "a.pdb");
    molecule(host(modalBody), "/b.pdb", "b.pdb");
    await vi.waitFor(() => expect(views).toHaveLength(1));
    releaseA();
    await vi.waitFor(() => expect(views).toHaveLength(2));
    const modalViewer = runtime.createViewer.mock.results[0]!.value;
    const dockViewer = runtime.createViewer.mock.results[1]!.value;
    // The dock completed last, but the modal was the last view opened.
    expect(_molView.value).toBe(views[0]);
    expect(modalViewer.clear).not.toHaveBeenCalled();
    expect(dockViewer.clear).not.toHaveBeenCalled();
    molRetheme(true);
    expect(modalViewer.setBackgroundColor).toHaveBeenLastCalledWith("#1c1c19");
    expect(dockViewer.setBackgroundColor).toHaveBeenLastCalledWith("#1c1c19");
    abortPreviewReads(host(modal));
    expect(modalViewer.clear).toHaveBeenCalledTimes(1);
    expect(modalViewer.loseContext).toHaveBeenCalledTimes(shared ? 0 : 1);
    expect(dockViewer.clear).not.toHaveBeenCalled();
    expect(dockViewer.loseContext).not.toHaveBeenCalled();
    expect(_molView.value).toBe(views[1]);
    molRetheme(false);
    expect(dockViewer.setBackgroundColor).toHaveBeenLastCalledWith("white");
    expect(modalViewer.setBackgroundColor).toHaveBeenCalledTimes(1);
    molTeardown(host(dock));
    expect(dockViewer.clear).toHaveBeenCalledTimes(1);
    expect(dockViewer.loseContext).toHaveBeenCalledTimes(1);
    expect(_molView.value).toBeNull();
  });

  it("creates no viewer for a structure whose view was replaced", async () => {
    const { page, views, runtime, releaseA, host } = setup();
    vi.stubGlobal("$3Dmol", runtime);
    const first = page.appendChild(new FakeEl());
    molecule(host(first), "/a.pdb", "a.pdb");
    first.remove();
    releaseA();
    for (let i = 0; i < 3; i++) await settle();
    expect(views).toHaveLength(0);
    expect(_molView.value).toBeNull();
  });

  it("aborts the structure read when the viewer is torn down", async () => {
    const { page, runtime, host } = setup();
    vi.stubGlobal("$3Dmol", runtime);
    let aborted = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async (_url: string, init?: RequestInit) =>
          new Response(
            new ReadableStream<Uint8Array>({
              start(controller) {
                init?.signal?.addEventListener("abort", () => {
                  aborted += 1;
                  controller.error(new DOMException("aborted", "AbortError"));
                });
              },
              pull() {
                /* waits for the abort */
              },
            }),
          ),
      ),
    );
    const first = page.appendChild(new FakeEl());
    molecule(host(first), "/a.pdb", "a.pdb");
    await vi.waitFor(() => expect(vi.mocked(globalThis.fetch)).toHaveBeenCalledTimes(1));
    molTeardown();
    await vi.waitFor(() => expect(aborted).toBe(1));
  });

  it("shows the read failure instead of feeding an error page to the viewer", async () => {
    const { page, runtime, host } = setup();
    const createViewer = vi.fn(runtime.createViewer);
    vi.stubGlobal("$3Dmol", { ...runtime, createViewer });
    let missing = true;
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        missing
          ? new Response("missing", { status: 404 })
          : new Response("ATOM      1  CA  ALA A   1       1.000   2.000   3.000\n"),
      ),
    );
    const first = page.appendChild(new FakeEl());
    molecule(host(first), "/missing.pdb", "missing.pdb");
    await vi.waitFor(() =>
      expect(walk(first).some((node) => node.className === "renderer-fallback")).toBe(true),
    );
    // The error body is never parsed as structure data.
    expect(createViewer).not.toHaveBeenCalled();
    const card = walk(first).find((node) => node.className === "renderer-fallback")!;
    expect(walk(card).map((node) => node.textContent)).toContain(
      filesT("viewer.read.failedStatus", 404),
    );
    expect(readFailureText(new Error("x"))).toBe(filesT("viewer.read.failed"));
    const retry = walk(card).find(
      (node) => node.tagName === "button" && node.textContent === filesT("viewer.read.retry"),
    );
    expect(retry).toBeTruthy();
    missing = false;
    retry!.onclick?.();
    await vi.waitFor(() => expect(createViewer).toHaveBeenCalledTimes(1));
  });

  it("aborts the previous structure's read when its container opens a new structure", async () => {
    const { page, runtime, host } = setup();
    vi.stubGlobal("$3Dmol", runtime);
    let aborted = 0;
    const signals: AbortSignal[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(
        (_url: string, init?: RequestInit) =>
          new Promise<Response>((_resolve, reject) => {
            const signal = init?.signal;
            if (!signal) {
              reject(new Error("no abort signal"));
              return;
            }
            signals.push(signal);
            signal.addEventListener("abort", () => {
              aborted += 1;
              reject(new DOMException("aborted", "AbortError"));
            });
          }),
      ),
    );
    const first = page.appendChild(new FakeEl());
    const second = first;
    molecule(host(first), "/a.pdb", "a.pdb");
    await vi.waitFor(() => expect(signals.length).toBe(1));
    molecule(host(second), "/b.pdb", "b.pdb");
    await vi.waitFor(() => expect(signals.length).toBe(2));
    expect(aborted).toBe(1);
    expect(signals[0]!.aborted).toBe(true);
    expect(signals[1]!.aborted).toBe(false);
  });

  it("injects the vendored script once for structures opened before it loads", async () => {
    const { head, page, views, runtime, fetch, releaseA, host } = setup();
    const first = page.appendChild(new FakeEl());
    const second = page.appendChild(new FakeEl());
    molecule(host(first), "/a.pdb", "a.pdb");
    molecule(host(second), "/b.pdb", "b.pdb");
    const scripts = head.children.filter((node) => node.tagName === "script");
    expect(scripts).toHaveLength(1);
    expect(scripts[0]!.src).toBe(MOL_VENDOR_SRC);
    vi.stubGlobal("$3Dmol", runtime);
    scripts[0]!.onload?.();
    releaseA();
    await vi.waitFor(() => expect(views).toHaveLength(2));
    for (let i = 0; i < 3; i++) await settle();
    expect(views).toHaveLength(2);
    expect(views.filter((view) => walk(second).includes(view))).toHaveLength(1);
    expect(views.filter((view) => walk(first).includes(view))).toHaveLength(1);
    expect(fetch).toHaveBeenCalledTimes(2);
  });
});

/* ─── Wave 3A: per-artifact view/style persistence + mol: structured refs ─── */

describe("3Dmol view persistence (Wave 3A)", () => {
  class FakeNode {
    children: FakeNode[] = [];
    parent: FakeNode | null = null;
    page = false;
    className = "";
    textContent = "";
    style: Record<string, string> = {};
    attrs: Record<string, string> = {};
    onclick: (() => void) | null = null;
    constructor(readonly tagName = "div") {}
    get isConnected(): boolean {
      return this.page || (!!this.parent && this.parent.isConnected);
    }
    set innerHTML(_value: string) {
      for (const child of this.children) child.parent = null;
      this.children = [];
    }
    replaceChildren(...nodes: unknown[]): void {
      this.innerHTML = "";
      for (const node of nodes) this.appendChild(node as never);
    }
    appendChild(child: FakeNode): FakeNode {
      child.parent = this;
      this.children.push(child);
      return child;
    }
    setAttribute(name: string, value: string): void {
      this.attrs[name] = value;
    }
    getAttribute(name: string): string | null {
      return this.attrs[name] ?? null;
    }
    remove(): void {
      if (this.parent) this.parent.children = this.parent.children.filter((node) => node !== this);
      this.parent = null;
    }
    contains(other: FakeNode): boolean {
      return this === other || this.children.some((child) => child.contains(other));
    }
    querySelector(): FakeNode | null {
      return this.children.find((node) => node.tagName === "canvas") ?? null;
    }
  }
  const walk = (node: FakeNode): FakeNode[] => [node, ...node.children.flatMap(walk)];
  const host = (node: FakeNode) => node as unknown as HTMLElement;

  const atoms = [
    { atom: "CA", resn: "ALA", resi: 1, chain: "A", hetflag: false, x: 0, y: 0, z: 0 },
    { atom: "CA", resn: "GLY", resi: 2, chain: "B", hetflag: false, x: 1, y: 1, z: 1 },
  ];

  function setupViewer() {
    resetStoreFields();
    forgetMolViews();
    const head = new FakeNode("head");
    head.page = true;
    vi.stubGlobal("document", { head, createElement: (tag: string) => new FakeNode(tag) });
    const setView = vi.fn();
    const zoomTo = vi.fn();
    const viewer = {
      addModel: () => ({ selectedAtoms: () => atoms }),
      setStyle: vi.fn(),
      removeAllSurfaces: vi.fn(),
      setClickable: vi.fn(),
      addLabel: vi.fn(),
      removeAllLabels: vi.fn(),
      render: vi.fn(),
      clear: vi.fn(),
      getView: () => [2, 4, 6],
      setView,
      zoomTo,
      getRenderer: () => ({ getContext: () => null }),
    };
    vi.stubGlobal("$3Dmol", { createViewer: () => viewer });
    vi.stubGlobal("fetch", vi.fn(async () => new Response("ATOM      1  CA  ALA A   1\n")));
    return { viewer, setView, zoomTo };
  }

  afterEach(() => {
    abortPreviewReads();
    molTeardown();
    forgetMolViews();
    vi.unstubAllGlobals();
    resetStoreFields();
  });

  it("captures the view on teardown and restores style, chains and camera on reopen", async () => {
    const { setView, zoomTo } = setupViewer();
    const page = new FakeNode();
    page.page = true;
    const container = page.appendChild(new FakeNode());
    const art = { id: "m1", filename: "kinase.pdb", version_id: "v1" };
    molecule(host(container), "/kinase.pdb", "kinase.pdb", art);
    await vi.waitFor(() => expect(zoomTo).toHaveBeenCalledTimes(1));
    expect(setView).not.toHaveBeenCalled();

    // The user picks a style and hides chain A.
    walk(container).find((node) => node.textContent === "Stick")!.onclick!();
    const chainA = walk(container).find((node) => node.textContent === "链 A")!;
    chainA.onclick!();

    molTeardown(host(container));
    const saved = molViewFor("m1")!;
    expect(saved.camera).toEqual([2, 4, 6]);
    expect(saved.style).toBe("stick");
    expect(saved.chosenStyle).toBe(true);
    expect(saved.hiddenChains).toEqual(["A"]);

    // Reopen: the saved view is restored, not the first-open default.
    const reopened = page.appendChild(new FakeNode());
    molecule(host(reopened), "/kinase.pdb", "kinase.pdb", art);
    await vi.waitFor(() => expect(setView).toHaveBeenCalledWith([2, 4, 6]));
    expect(zoomTo).toHaveBeenCalledTimes(1);
    expect(walk(reopened).find((node) => node.textContent === "Stick")!.className).toContain("on");
    const restoredChain = walk(reopened).find((node) => node.textContent === "链 A")!;
    expect(restoredChain.getAttribute("aria-pressed")).toBe("false");
    expect(walk(reopened).find((node) => node.textContent === "链 B")!.getAttribute("aria-pressed")).toBe("true");
  });

  it("capture quotes the camera into the composer AND attaches a mol: structured chip", async () => {
    const { zoomTo } = setupViewer();
    const page = new FakeNode();
    page.page = true;
    const container = page.appendChild(new FakeNode());
    const composer = { value: "", focus: vi.fn(), dispatchEvent: vi.fn() };
    vi.stubGlobal("document", {
      ...(globalThis.document as object),
      head: new FakeNode("head"),
      createElement: (tag: string) => new FakeNode(tag),
      getElementById: (id: string) => (id === "composer" ? composer : null),
      querySelector: () => null,
    });
    const art = { id: "pose1", filename: "pose.pdb", version_id: "v9" };
    molecule(host(container), "/pose.pdb", "pose.pdb", art);
    // The capture button exists before the scene boots; wait for the boot
    // itself (first open, no saved camera → zoomTo) before clicking it.
    await vi.waitFor(() => expect(zoomTo).toHaveBeenCalledTimes(1));
    walk(container).find((node) => node.className === "mol-capture")!.onclick!();
    expect(composer.value).toContain("[2,4,6]");
    const refs = composerStructuredRefs.value;
    expect(refs).toHaveLength(1);
    expect(refs[0]).toMatchObject({
      artifact_id: "pose1",
      version_id: "v9",
      filename: "pose.pdb",
    });
    expect(refs[0]!.locator).toMatchObject({ kind: "mol", view: [2, 4, 6] });
    clearComposerStructuredRefs();
  });

  it("the cache is bounded and oldest entries drop first", () => {
    for (let i = 0; i < 30; i += 1) rememberMolView(`art-${i}`, { style: "cartoon" });
    expect(molViewFor("art-0")).toBeUndefined();
    expect(molViewFor("art-5")).toBeUndefined();
    expect(molViewFor("art-6")).toBeDefined();
    expect(molViewFor("art-29")).toBeDefined();
    forgetMolViews();
    expect(molViewFor("art-29")).toBeUndefined();
  });
});
