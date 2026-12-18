// @vitest-environment jsdom
import { h, render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setArtifactsFetch } from "./api";
import { MatrixPreview } from "./MatrixPreview";

vi.mock("../../islands/locator", () => ({
  activeArtifactLocator: () => undefined,
  openArtifactAside: () => undefined,
  renderLocatorComments: () => undefined,
  revealArtifactLocator: () => undefined,
}));

type Node = { type?: unknown; props?: Record<string, unknown> & { children?: unknown } };
const walk = (node: unknown, visit: (node: Node) => void): void => {
  if (Array.isArray(node)) { node.forEach((child) => walk(child, visit)); return; }
  if (!node || typeof node !== "object") return;
  const current = node as Node;
  visit(current);
  walk(current.props?.children, visit);
};
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

const first = {
  format: "h5ad",
  n_obs: 2,
  n_vars: 3,
  obs_columns: ["group", "score"],
  embedding_keys: ["umap", "pca"],
  obs: {
    group: { type: "categorical", sample_rows: 2, missing: 0, counts: { T: 1, B: 1 } },
    score: { type: "numeric", sample_rows: 2, missing: 0, counts: {}, min: 1, max: 2 },
  },
  embedding: {
    key: "umap",
    sampled: 2,
    total: 2,
    columnar: {
      format: "columnar_v1",
      x: [0, 1],
      y: [0, 1],
      color_mode: "categorical",
      color_codes: [0, 1],
      categories: ["T", "B"],
    },
  },
};

const second = {
  ...first,
  embedding: {
    key: "umap",
    sampled: 2,
    total: 2,
    columnar: {
      format: "columnar_v1",
      x: [0, 1],
      y: [0, 1],
      color_mode: "numeric",
      color_values: [1, 2],
    },
  },
};

const third = {
  ...second,
  embedding: {
    key: "pca",
    sampled: 2,
    total: 2,
    columnar: {
      format: "columnar_v1",
      x: [2, 3],
      y: [2, 3],
      color_mode: "numeric",
      color_values: [1, 2],
    },
  },
};

let root: HTMLDivElement;
const fakeCtx = {
  globalAlpha: 1,
  fillStyle: "",
  setTransform: vi.fn(),
  clearRect: vi.fn(),
  beginPath: vi.fn(),
  arc: vi.fn(),
  fill: vi.fn(),
};
let originalDpr: PropertyDescriptor | undefined;

beforeEach(() => {
  root = document.createElement("div");
  document.body.append(root);
  originalDpr = Object.getOwnPropertyDescriptor(window, "devicePixelRatio");
  Object.defineProperty(window, "devicePixelRatio", { configurable: true, value: 2 });
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(
    fakeCtx as unknown as CanvasRenderingContext2D,
  );
  fakeCtx.setTransform.mockClear();
  fakeCtx.arc.mockClear();
});

afterEach(async () => {
  await act(() => render(null, root));
  root.remove();
  setArtifactsFetch(null);
  vi.restoreAllMocks();
  if (originalDpr) Object.defineProperty(window, "devicePixelRatio", originalDpr);
  else delete (window as unknown as Record<string, unknown>).devicePixelRatio;
});

describe("MatrixPreview columnar rendering and keepPrevious", () => {
  it("requests columnar data, draws a HiDPI canvas, preserves zoom across color changes, and resets on embedding change", async () => {
    const pendingSecond = deferred<Response>();
    const pendingThird = deferred<Response>();
    const urls: string[] = [];
    setArtifactsFetch(async (url) => {
      urls.push(url);
      if (urls.length === 1) return Response.json(first);
      if (urls.length === 2) return pendingSecond.promise;
      return pendingThird.promise;
    });

    await act(() => render(
      h(MatrixPreview, { artifact: { id: "a1", filename: "counts.h5ad" }, url: "/api/v1/artifacts/a1" }),
      root,
    ));
    await vi.waitFor(() => expect(root.textContent).toContain("2 × 3"));
    expect(urls[0]).toContain("/osd/preview/matrix?");
    expect(urls[0]).toContain("format=columnar");
    const canvas = root.querySelector<HTMLCanvasElement>("canvas")!;
    expect(canvas.width).toBe(1360);
    expect(canvas.height).toBe(730);
    await vi.waitFor(() => expect(fakeCtx.setTransform).toHaveBeenCalledWith(2, 0, 0, 2, 0, 0));
    expect(root.textContent).toContain("umap · 显示 2 / 2 个观察");

    const range = root.querySelector<HTMLInputElement>('input[type="range"]')!;
    await act(async () => {
      range.value = "3";
      range.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(root.querySelector<HTMLInputElement>('input[type="range"]')!.value).toBe("3");

    const obsSelect = [...root.querySelectorAll<HTMLSelectElement>("select")]
      .find((select) => [...select.options].some((option) => option.value === "score"))!;
    await act(async () => {
      obsSelect.value = "score";
      obsSelect.dispatchEvent(new Event("change", { bubbles: true }));
      await Promise.resolve();
    });
    await vi.waitFor(() => expect(urls.length).toBe(2));
    expect(urls[1]).toContain("color=score");
    expect(root.querySelector(".renderer-refreshing")?.textContent).toContain("更新中…");
    expect(root.querySelector("canvas")).not.toBeNull();
    expect(root.textContent).toContain("umap · 显示 2 / 2 个观察");
    expect(root.querySelector<HTMLInputElement>('input[type="range"]')!.value).toBe("3");

    await act(async () => {
      pendingSecond.resolve(Response.json(second));
      await pendingSecond.promise;
    });
    await vi.waitFor(() => expect(root.querySelector(".renderer-refreshing")).toBeNull());
    expect(root.textContent).toContain("最小值 1");
    expect(root.querySelector<HTMLInputElement>('input[type="range"]')!.value).toBe("3");

    const embeddingSelect = [...root.querySelectorAll<HTMLSelectElement>("select")]
      .find((select) => [...select.options].some((option) => option.value === "pca"))!;
    await act(async () => {
      embeddingSelect.value = "pca";
      embeddingSelect.dispatchEvent(new Event("change", { bubbles: true }));
      await Promise.resolve();
    });
    await vi.waitFor(() => expect(urls.length).toBe(3));
    expect(urls[2]).toContain("embedding=pca");
    await act(async () => {
      pendingThird.resolve(Response.json(third));
      await pendingThird.promise;
    });
    await vi.waitFor(() => expect(root.textContent).toContain("pca · 显示 2 / 2 个观察"));
    expect(root.querySelector<HTMLInputElement>('input[type="range"]')!.value).toBe("1");
  });
});
