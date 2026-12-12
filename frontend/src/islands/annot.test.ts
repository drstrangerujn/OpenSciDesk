import { afterEach, describe, expect, it, vi } from "vitest";
import {
  annotationId, annotationIsHeld, annotationStatus, buildAnnotationLocator,
  normalizeDragRect, openAnnotations, renderAnnotatableImage, simplifyLassoPoints, updateAnnotBadge,
} from "./annot";
import { setArtifactsFetch } from "../features/artifacts/api";
import { filesT } from "../features/artifacts/copy";
import { annotations } from "../stores/session";
import { resetStoreFields } from "../stores/signal-field";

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
