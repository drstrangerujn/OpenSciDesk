import { afterEach, describe, expect, it, vi } from "vitest";
import {
  annotationId, annotationIsHeld, annotationStatus, buildAnnotationLocator,
  closeAnnotDraft, normalizeDragRect, openAnnotations, renderAnnotatableImage, renderPins,
  simplifyLassoPoints, updateAnnotBadge, updateAnnotatableImage,
} from "./annot";
import { setArtifactsFetch } from "../features/artifacts/api";
import { filesT } from "../features/artifacts/copy";
import { annotations, _annotDraft } from "../stores/session";
import { resetStoreFields } from "../stores/signal-field";

const viewerSession = vi.hoisted(() => ({ dirty: vi.fn() }));
vi.mock("../features/artifacts/viewer-session", () => ({
  setViewerPaneDirty: (...args: unknown[]) => viewerSession.dirty(...args),
}));

describe("figure annotation geometry", () => {
  it("normalizes a backwards drag and keeps the bounds on the image", () => {
    expect(normalizeDragRect([1.2, 0.75], [0.25, -0.1]))
      .toEqual({ rel_x: 0.25, rel_y: 0, rel_w: 0.75, rel_h: 0.75 });
  });

  it("uses the same top-left bounds for a circle or box and a point for a pin", () => {
    expect(buildAnnotationLocator("circle", [0.75, 0.5], [0.25, 0.25]))
      .toEqual({ shape: "circle", rel_x: 0.25, rel_y: 0.25, rel_w: 0.5, rel_h: 0.25 });
    expect(buildAnnotationLocator("rect", [0.25, 0.25], [0.75, 0.5]))
      .toEqual({ shape: "rect", rel_x: 0.25, rel_y: 0.25, rel_w: 0.5, rel_h: 0.25 });
    expect(buildAnnotationLocator("pin", [0.75, 0.25], [0.25, 0.5]))
      .toEqual({ shape: "pin", rel_x: 0.25, rel_y: 0.5 });
  });

  it("keeps lasso bounds even if the loop ends where it began", () => {
    const points: Array<[number, number]> = [[0, 0], [0.5, 0], [0.5, 0.5], [0, 0.5], [0, 0]];
    expect(buildAnnotationLocator("lasso", points[0]!, points[4]!, points)).toMatchObject({
      shape: "lasso", rel_x: 0, rel_y: 0, rel_w: 0.5, rel_h: 0.5,
      points: points.slice(0, -1),
    });
  });

  it("clamps and thins a long path to the server's 128-point limit", () => {
    const points: Array<[number, number]> = Array.from({ length: 300 }, (_, i) => [i / 250, i % 2]);
    const simplified = simplifyLassoPoints(points);
    expect(simplified).toHaveLength(128);
    expect(simplified[0]).toEqual([0, 0]);
    expect(simplified.at(-1)).toEqual([1, 1]);
    expect(simplified.every(([x, y]) => x >= 0 && x <= 1 && y >= 0 && y <= 1)).toBe(true);
  });
});

describe("annotationStatus (app.js:9244-9253)", () => {
  it("maps reserved/pending to pending and unknown rather than open", () => {
    expect(annotationStatus({ status: "open" })).toBe("open");
    expect(annotationStatus({ status: "sent" })).toBe("sent");
    expect(annotationStatus({ status: "resolved" })).toBe("resolved");
    expect(annotationStatus({ status: "dismissed" })).toBe("dismissed");
    expect(annotationStatus({ status: "reserved" })).toBe("pending");
    expect(annotationStatus({ status: "pending" })).toBe("pending");
    expect(annotationStatus({ status: "weird" })).toBe("unknown");
    expect(annotationStatus({})).toBe("open");
  });

  it("holds pending and unknown pins so the user cannot delete them", () => {
    expect(annotationIsHeld({ status: "pending" })).toBe(true);
    expect(annotationIsHeld({ status: "reserved" })).toBe(true);
    expect(annotationIsHeld({ status: "weird" })).toBe(true);
    expect(annotationIsHeld({ status: "open" })).toBe(false);
    expect(annotationIsHeld({ status: "sent" })).toBe(false);
  });

  it("annotationId prefers id then annotation_id", () => {
    expect(annotationId({ id: "a", annotation_id: "b" })).toBe("a");
    expect(annotationId({ annotation_id: "b" })).toBe("b");
    expect(annotationId(null)).toBeFalsy();
  });
});

describe("openAnnotations (app.js:8966)", () => {
  it("filters status===open from the session store", () => {
    resetStoreFields();
    annotations.value = [
      { id: "1", status: "open" },
      { id: "2", status: "sent" },
      { id: "3", status: "pending" },
    ];
    expect(openAnnotations().map((a) => a.id)).toEqual(["1"]);
    resetStoreFields();
  });
});

describe("composer comment list (AUDIT A47)", () => {
  class FakeEl {
    children: FakeEl[] = [];
    parent: FakeEl | null = null;
    id = ""; className = ""; title = ""; textContent = ""; disabled = false;
    classList = { add() {}, remove() {} };
    isConnected = true;
    attrs: Record<string, string> = {};
    setAttribute(name: string, value: string): void { this.attrs[name] = value; }
    addEventListener(): void {}
    removeEventListener(): void {}
    onclick: ((event: { stopPropagation(): void; preventDefault(): void }) => unknown) | null = null;
    get parentElement(): FakeEl | null { return this.parent; }
    set innerHTML(_value: string) {
      for (const child of this.children) child.parent = null;
      this.children = [];
    }    replaceChildren(...nodes: unknown[]): void {
      this.innerHTML = "";
      for (const node of nodes) this.appendChild(node as never);
    }

    appendChild(child: FakeEl): FakeEl { child.parent = this; this.children.push(child); return child; }
    insertBefore(child: FakeEl, next: FakeEl): FakeEl {
      child.parent = this;
      this.children.splice(this.children.indexOf(next), 0, child);
      return child;
    }
    remove(): void {
      if (this.parent) this.parent.children = this.parent.children.filter((node) => node !== this);
      this.parent = null;
    }
    contains(node: unknown): boolean { return walk(this).includes(node as FakeEl); }
  }
  const walk = (node: FakeEl): FakeEl[] => [node, ...node.children.flatMap(walk)];
  const click = (node: FakeEl | undefined) => node?.onclick?.({ stopPropagation() {}, preventDefault() {} });

  afterEach(() => {
    setArtifactsFetch(null);
    vi.unstubAllGlobals();
    resetStoreFields();
  });

  it("mounts the attachment badge above a composer without a badge slot", () => {
    const card = new FakeEl();
    const composer = card.appendChild(new FakeEl());
    composer.id = "composer";
    vi.stubGlobal("document", {
      createElement: () => new FakeEl(),
      querySelector: (selector: string) => walk(card).find((node) => "#" + node.id === selector) ?? null,
    });
    annotations.value = [{ id: "1", status: "open" }];
    updateAnnotBadge();
    expect(card.children.map((child) => child.id)).toEqual(["annot-bar", "composer"]);
    expect(walk(card).some((child) => /已标 1 处图注|1 figure mark attached/.test(child.textContent))).toBe(true);
  });

  it("reopens the list on the repainted chip after removing one comment", async () => {
    resetStoreFields();
    const bar = new FakeEl();
    bar.id = "annot-bar";
    vi.stubGlobal("document", {
      createElement: () => new FakeEl(),
      addEventListener() {},
      removeEventListener() {},
      querySelectorAll: () => [],
      querySelector: (sel: string) => {
        if (sel === "#annot-bar") return bar;
        if (sel === "#annot-bar .annot-chip") return walk(bar).find((node) => node.className === "annot-chip") ?? null;
        if (sel === "#annot-list-pop") return walk(bar).find((node) => node.id === "annot-list-pop") ?? null;
        return null;
      },
    });
    setArtifactsFetch(async () => new Response("{}"));
    annotations.value = [
      { id: "1", status: "open", number: 1, body: "first" },
      { id: "2", status: "open", number: 2, body: "second" },
    ];
    updateAnnotBadge();
    click(walk(bar).find((node) => node.className === "annot-chip-main"));
    const list = () => walk(bar).find((node) => node.id === "annot-list-pop");
    expect(list()).toBeDefined();
    click(walk(list()!).find((node) => node.className === "annot-mini danger"));
    await vi.waitFor(() => expect(openAnnotations().map((an) => an.id)).toEqual(["2"]));
    await vi.waitFor(() => expect(list()).toBeDefined());
    const rows = walk(list()!).filter((node) => node.className === "annot-list-row");
    expect(rows).toHaveLength(1);
  });

  it("shows the classified failure card when an image preview read is refused", async () => {
    const body = new FakeEl();
    vi.stubGlobal("document", {
      createElement: () => new FakeEl(),
      createElementNS: () => new FakeEl(),
      addEventListener() {},
      removeEventListener() {},
      querySelectorAll: () => [],
      querySelector: () => null,
    });
    setArtifactsFetch(async () => new Response("no", { status: 413 }));
    renderAnnotatableImage(
      body as unknown as HTMLElement,
      { id: "pic", filename: "plot.png", content_type: "image/png" },
      "/api/v1/artifacts/pic",
    );
    await vi.waitFor(() =>
      expect(walk(body).some((node) => (node.className || "").includes("renderer-fallback"))).toBe(true),
    );
    expect(walk(body).some((node) => node.textContent === filesT("viewer.read.retry"))).toBe(true);
    expect(walk(body).some((node) => node.textContent === "plot.png" && (node.className || "").includes("annot-img"))).toBe(
      false,
    );
  });
});

/* ─── Wave 3A: draft protection (D1), draft pin "•" (D14), focusable pins
      (C2-4), and zero-flash in-place byte updates ─── */

/** A tree-aware fake element whose listeners can be fired by hand. */
class StageEl {
  children: StageEl[] = [];
  parent: StageEl | null = null;
  page = false;
  className = "";
  id = "";
  title = "";
  tagName: string;
  attrs: Record<string, string> = {};
  dataset: Record<string, string> = {};
  style: Record<string, string> = {};
  listeners: Record<string, Array<(event: unknown) => void>> = {};
  tabIndex = -1;
  scrollTop = 0;
  scrollLeft = 0;
  clientWidth = 100;
  clientHeight = 100;
  disabled = false;
  onclick: ((event: { stopPropagation(): void }) => void) | null = null;
  onkeydown: ((event: { key: string; preventDefault(): void; stopPropagation(): void }) => void) | null = null;
  private text = "";
  private srcValue = "";
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase();
  }
  get isConnected(): boolean {
    return this.page || (!!this.parent && this.parent.isConnected);
  }
  get textContent(): string {
    return this.text + this.children.map((child) => child.textContent).join("");
  }
  set textContent(value: string) {
    this.clear();
    this.text = value;
  }
  get src(): string {
    return this.srcValue;
  }
  set src(value: string) {
    this.srcValue = value;
    domLog.push(`src:${value}`);
  }
  get innerHTML(): string {
    return "";
  }
  set innerHTML(_value: string) {
    this.clear();
  }
  get parentElement(): StageEl | null {
    return this.parent;
  }
  get classList() {
    const tokens = () => this.className.split(/\s+/).filter(Boolean);
    return {
      add: (...names: string[]) => {
        const present = new Set(tokens());
        for (const name of names) if (!present.has(name)) this.className = [...tokens(), name].join(" ");
      },
      remove: (...names: string[]) => {
        this.className = tokens().filter((token) => !names.includes(token)).join(" ");
      },
      contains: (name: string) => tokens().includes(name),
      toggle: (name: string, force?: boolean) => {
        const on = force === undefined ? !tokens().includes(name) : force;
        if (on) this.classList.add(name);
        else this.classList.remove(name);
        return on;
      },
    };
  }
  appendChild(child: StageEl): StageEl {
    child.parent?.removeChild(child);
    child.parent = this;
    this.children.push(child);
    return child;
  }
  private removeChild(child: StageEl): void {
    this.children = this.children.filter((node) => node !== child);
    child.parent = null;
  }
  replaceChildren(...nodes: StageEl[]): void {
    this.clear();
    for (const node of nodes) this.appendChild(node);
  }
  remove(): void {
    if (this.parent) this.parent.removeChild(this);
    this.parent = null;
  }
  private clear(): void {
    for (const child of this.children) child.parent = null;
    this.children = [];
    this.text = "";
  }
  setAttribute(name: string, value: string): void {
    this.attrs[name] = value;
  }
  getAttribute(name: string): string | null {
    return this.attrs[name] ?? null;
  }
  removeAttribute(name: string): void {
    delete this.attrs[name];
  }
  addEventListener(type: string, fn: (event: unknown) => void): void {
    (this.listeners[type] ??= []).push(fn);
  }
  removeEventListener(type: string, fn: (event: unknown) => void): void {
    this.listeners[type] = (this.listeners[type] || []).filter((handler) => handler !== fn);
  }
  fire(type: string, event: Record<string, unknown>): void {
    for (const fn of [...(this.listeners[type] || [])]) fn(event);
  }
  setPointerCapture(): void {}
  focus(): void {}
  contains(node: unknown): boolean {
    return node === this || this.children.some((child) => child.contains(node));
  }
  closest(): StageEl | null {
    return null;
  }
  getBoundingClientRect(): { left: number; top: number; right: number; bottom: number; width: number; height: number } {
    return { left: 0, top: 0, right: 100, bottom: 100, width: 100, height: 100 };
  }
  *walk(): Generator<StageEl> {
    yield this;
    for (const child of this.children) yield* child.walk();
  }
  querySelector(selector: string): StageEl | null {
    return this.querySelectorAll(selector)[0] ?? null;
  }
  querySelectorAll(selector: string): StageEl[] {
    const match = (node: StageEl): boolean =>
      selector.split(",").some((part) => {
        const term = part.trim().replace(/^\./, "");
        if (!term) return false;
        if (part.trim().startsWith(".")) return node.className.split(/\s+/).includes(term);
        return node.tagName === term.toUpperCase();
      });
    const found: StageEl[] = [];
    for (const node of this.walk()) if (node !== this && match(node)) found.push(node);
    return found;
  }
}

const domLog: string[] = [];

function stubStageDocument(): void {
  vi.stubGlobal("document", {
    createElement: (tag: string) => new StageEl(tag),
    createElementNS: (_ns: string, tag: string) => new StageEl(tag),
    addEventListener() {},
    removeEventListener() {},
    querySelectorAll: () => [],
    querySelector: () => null,
  });
  vi.stubGlobal("requestAnimationFrame", (fn: () => void) => {
    fn();
    return 0;
  });
}

function stubObjectUrls(): { created: string[]; revoked: string[] } {
  const created: string[] = [];
  const revoked: string[] = [];
  let seq = 0;
  vi.stubGlobal("URL", {
    createObjectURL: () => {
      seq += 1;
      const url = `blob:${seq}`;
      created.push(url);
      domLog.push(`create:${url}`);
      return url;
    },
    revokeObjectURL: (url: string) => {
      revoked.push(url);
      domLog.push(`revoke:${url}`);
    },
  });
  return { created, revoked };
}

describe("figure annotation draft (D1 / D14)", () => {
  afterEach(() => {
    setArtifactsFetch(null);
    vi.unstubAllGlobals();
    resetStoreFields();
  });

  function mountStage(): { body: StageEl; layer: () => StageEl; zoom: () => StageEl } {
    stubStageDocument();
    stubObjectUrls();
    setArtifactsFetch(async () => new Response(new Uint8Array([1, 2, 3, 4])));
    const body = new StageEl();
    body.page = true;
    renderAnnotatableImage(
      body as unknown as HTMLElement,
      { id: "pic", filename: "plot.png", content_type: "image/png", version_id: "v1" },
      "/api/v1/artifacts/pic",
    );
    const layer = () => [...body.walk()].find((node) => node.classList.contains("annot-layer"))!;
    const zoom = () => [...body.walk()].find((node) => node.classList.contains("annot-zoom"))!;
    return { body, layer, zoom };
  }

  it("a draft opens with a • pin and marks the pane dirty until closed", async () => {
    viewerSession.dirty.mockReset();
    const { body, layer } = mountStage();
    await vi.waitFor(() => expect(domLog.some((entry) => entry.startsWith("src:blob:"))).toBe(true));

    layer().fire("pointerdown", { button: 0, pointerId: 1, target: layer(), clientX: 30, clientY: 30 });
    layer().fire("pointerup", { pointerId: 1, clientX: 32, clientY: 31 });

    const draftPin = layer().children.find((node) => node.classList.contains("annot-pin"));
    expect(draftPin).toBeDefined();
    // D14: no invented number — the unsaved draft is a bullet.
    expect(draftPin!.textContent).toBe("•");
    expect(draftPin!.attrs["aria-label"]).toBeDefined();
    // D1: the owning pane is dirty while the draft is open.
    expect(viewerSession.dirty).toHaveBeenLastCalledWith(expect.anything(), true);

    const draft = _annotDraft.value as { pop: unknown } | null;
    expect(draft?.pop).toBeDefined();
    closeAnnotDraft();
    expect(_annotDraft.value).toBeNull();
    expect(layer().children.some((node) => node.classList.contains("annot-pin"))).toBe(false);
    // Clearing the draft releases the pane.
    expect(viewerSession.dirty).toHaveBeenLastCalledWith(expect.anything(), false);
    void body;
  });

  it("saved pins are keyboard-operable buttons (C2-4)", () => {
    stubStageDocument();
    resetStoreFields();
    annotations.value = [
      { artifact_id: "pic", version_id: "v1", x: 0.2, y: 0.4, number: 3, body: "tighten axis", status: "open" },
    ];
    const stage = new StageEl();
    stage.page = true;
    const layer = new StageEl();
    layer.className = "annot-layer";
    stage.appendChild(layer);
    renderPins(stage as unknown as never, { id: "pic", version_id: "v1" });
    const pin = layer.children.find((node) => node.classList.contains("annot-pin"))!;
    expect(pin.tabIndex).toBe(0);
    expect(pin.attrs["role"]).toBe("button");
    expect(pin.attrs["aria-label"]).toContain("3");
    expect(pin.attrs["aria-label"]).toContain("tighten axis");
    // Enter and Space both open the saved annotation's popup.
    for (const key of ["Enter", " "]) {
      pin.onkeydown?.({ key, preventDefault: () => {}, stopPropagation: () => {} });
      const pop = layer.children.find((node) => node.classList.contains("annot-pop"));
      expect(pop).toBeDefined();
      (pop as unknown as StageEl).remove();
    }
  });
});

describe("zero-flash in-place image update", () => {
  afterEach(() => {
    setArtifactsFetch(null);
    vi.unstubAllGlobals();
    resetStoreFields();
  });

  it("re-rendering the same artifact swaps bytes in place and revokes the old URL only after the swap", async () => {
    domLog.length = 0;
    stubStageDocument();
    const urls = stubObjectUrls();
    setArtifactsFetch(async () => new Response(new Uint8Array([9, 9, 9])));
    const body = new StageEl();
    body.page = true;
    const art = { id: "pic", filename: "plot.png", content_type: "image/png", version_id: "v1" };
    renderAnnotatableImage(body as unknown as HTMLElement, art, "/api/v1/artifacts/pic");
    await vi.waitFor(() => expect(domLog).toContain("src:blob:1"));

    const stage = [...body.walk()].find((node) => node.classList.contains("annot-stage"))!;
    const img = [...stage.walk()].find((node) => node.classList.contains("annot-img"))!;
    const zoom = [...body.walk()].find((node) => node.classList.contains("annot-zoom"))!;
    zoom.scrollTop = 77;
    zoom.scrollLeft = 5;

    // A live version update of the SAME artifact re-renders in place: the
    // stage, its zoom pane and the reader's position all survive.
    renderAnnotatableImage(
      body as unknown as HTMLElement,
      { ...art, version_id: "v2" },
      "/api/v1/artifacts/pic?_=2",
    );
    await vi.waitFor(() => expect(img.src).toBe("blob:2"));

    const stageAfter = [...body.walk()].find((node) => node.classList.contains("annot-stage"))!;
    expect(stageAfter).toBe(stage);
    expect([...body.walk()].filter((node) => node.classList.contains("annot-stage"))).toHaveLength(1);
    expect(zoom.scrollTop).toBe(77);
    expect(zoom.scrollLeft).toBe(5);
    // The previous object URL is revoked strictly AFTER the new bytes land.
    const srcTwo = domLog.indexOf("src:blob:2");
    const revokeOne = domLog.indexOf("revoke:blob:1");
    expect(srcTwo).toBeGreaterThanOrEqual(0);
    expect(revokeOne).toBeGreaterThan(srcTwo);
    expect(urls.revoked).toEqual(["blob:1"]);
  });

  it("updateAnnotatableImage works from an ancestor and keeps the stage mounted", async () => {
    domLog.length = 0;
    stubStageDocument();
    stubObjectUrls();
    setArtifactsFetch(async () => new Response(new Uint8Array([7, 7])));
    const body = new StageEl();
    body.page = true;
    const art = { id: "mri", filename: "mri.png", content_type: "image/png", version_id: "v1" };
    renderAnnotatableImage(body as unknown as HTMLElement, art, "/api/v1/artifacts/mri");
    await vi.waitFor(() => expect(domLog).toContain("src:blob:1"));
    const before = [...body.walk()].find((node) => node.classList.contains("annot-stage"))!;
    updateAnnotatableImage(body as unknown as HTMLElement, { ...art, version_id: "v2" }, "/api/v1/artifacts/mri?_=2");
    await vi.waitFor(() => expect(domLog).toContain("src:blob:2"));
    const after = [...body.walk()].find((node) => node.classList.contains("annot-stage"))!;
    expect(after).toBe(before);
    expect(domLog.indexOf("revoke:blob:1")).toBeGreaterThan(domLog.indexOf("src:blob:2"));
  });

  it("a failing update read keeps the committed image on screen", async () => {
    domLog.length = 0;
    stubStageDocument();
    stubObjectUrls();
    let calls = 0;
    setArtifactsFetch(async () => {
      calls += 1;
      return calls === 1 ? new Response(new Uint8Array([1])) : new Response("gone", { status: 500 });
    });
    const body = new StageEl();
    body.page = true;
    const art = { id: "x", filename: "x.png", content_type: "image/png" };
    renderAnnotatableImage(body as unknown as HTMLElement, art, "/api/v1/artifacts/x");
    await vi.waitFor(() => expect(domLog).toContain("src:blob:1"));
    const img = [...body.walk()].find((node) => node.classList.contains("annot-img"))!;
    renderAnnotatableImage(body as unknown as HTMLElement, { ...art, version_id: "v2" }, "/api/v1/artifacts/x?_=2");
    await new Promise((resolve) => setTimeout(resolve, 0));
    await new Promise((resolve) => setTimeout(resolve, 0));
    // The committed bytes stay; no revoke of the live URL.
    expect(img.src).toBe("blob:1");
    expect(domLog).not.toContain("revoke:blob:1");
  });
});
