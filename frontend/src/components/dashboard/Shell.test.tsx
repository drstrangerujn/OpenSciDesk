/**
 * What the Shell's first paint shows before any route has run.
 *
 * The first view waits for the locale chunks (features/sessions/boot.ts), and
 * the Shell used to paint the dashboard -- Projects and Recent sessions with
 * empty lists -- while it did. A deep link to a session therefore landed on
 * the wrong screen for the whole wait: seconds on a relay or tunnel link.
 * A path that routes into the workspace now starts with neither view shown
 * and a neutral loading indicator between them.
 */
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("preact/hooks", () => ({
  useEffect: () => undefined,
  useState: (initial: unknown) => [typeof initial === "function" ? (initial as () => unknown)() : initial, () => {}],
  useMemo: (factory: () => unknown) => factory(),
  useRef: (value: unknown) => ({ current: value }),
}));
vi.mock("../../features/sessions/boot", () => ({ bindWorkbench: () => Promise.resolve() }));
vi.mock("../../features/artifacts/boot", () => ({ finishArtifactsBoot: () => undefined }));
vi.mock("../../features/messages/components", () => ({ HistoryLoadStatus: () => null }));
const modelSelectMock = vi.hoisted(() => ({
  ModelSelect: () => null,
  EffortSelect: () => null,
}));
vi.mock("./ModelSelect", () => modelSelectMock);

import { setCustomizeExpertMode } from "../../features/customize/state";
import { ModelSelect, EffortSelect } from "./ModelSelect";
import { Shell } from "./Shell";

type VNode = { type?: unknown; props?: Record<string, unknown> & { children?: unknown } };

function byId(tree: unknown, id: string): VNode | null {
  if (Array.isArray(tree)) {
    for (const child of tree) {
      const hit = byId(child, id);
      if (hit) return hit;
    }
    return null;
  }
  if (!tree || typeof tree !== "object") return null;
  const node = tree as VNode;
  if (node.props?.id === id) return node;
  return byId(node.props?.children, id);
}

function classes(node: VNode | null): string[] {
  return String(node?.props?.class || "").split(/\s+/).filter(Boolean);
}

/** The class lists of every element from the root down to `id`, or null. */
function ancestry(tree: unknown, id: string, trail: string[][] = []): string[][] | null {
  if (Array.isArray(tree)) {
    for (const child of tree) {
      const hit = ancestry(child, id, trail);
      if (hit) return hit;
    }
    return null;
  }
  if (!tree || typeof tree !== "object") return null;
  const node = tree as VNode;
  const here = [...trail, classes(node)];
  if (node.props?.id === id) return here;
  return ancestry(node.props?.children, id, here);
}

function paintAt(pathname: string): unknown {
  vi.stubGlobal("location", { pathname });
  return Shell();
}

function someNode(tree: unknown, test: (node: VNode) => boolean): boolean {
  if (Array.isArray(tree)) return tree.some((child) => someNode(child, test));
  if (!tree || typeof tree !== "object") return false;
  const node = tree as VNode;
  if (test(node)) return true;
  return someNode(node.props?.children, test);
}

function countType(tree: unknown, type: unknown): number {
  if (Array.isArray(tree)) return tree.reduce((sum, child) => sum + countType(child, type), 0);
  if (!tree || typeof tree !== "object") return 0;
  const node = tree as VNode;
  return (node.type === type ? 1 : 0) + countType(node.props?.children, type);
}

/** Lazy components from preact/compat carry `displayName: "Lazy"`. */
function countLazy(tree: unknown): number {
  if (Array.isArray(tree)) return tree.reduce((sum, child) => sum + countLazy(child), 0);
  if (!tree || typeof tree !== "object") return 0;
  const node = tree as VNode;
  const type = node.type as { displayName?: string } | undefined;
  return (typeof node.type === "function" && type?.displayName === "Lazy" ? 1 : 0)
    + countLazy(node.props?.children);
}

afterEach(() => {
  setCustomizeExpertMode(false);
  vi.unstubAllGlobals();
});

describe("the Shell repainted after a language switch", () => {
  it("offers an unbound project-folder input and an inline directory picker", () => {
    const tree = paintAt("/");
    const input = byId(tree, "pm-folder");
    expect(input?.props).not.toHaveProperty("value");
    expect(input?.props?.["aria-describedby"]).toBe("pm-folder-help pm-history-help");
    expect(byId(tree, "pm-history-help")).not.toBeNull();
    expect(byId(tree, "pm-browse")?.props?.onClick).toBeTypeOf("function");
    expect(classes(byId(tree, "pm-folder-picker"))).toContain("hidden");
  });
  it("does not bind the session title the router writes", () => {
    // A bound `value` is compared with the live input on every repaint, so a
    // language switch put "会话" back over the session's name.
    const title = byId(paintAt("/projects/p-1/frames/f-1"), "conv-title");
    expect(title?.props).not.toHaveProperty("value");
    expect(title?.props?.defaultValue).toBe("会话");
  });
});

describe("the Shell before the first route", () => {
  it("does not paint the dashboard under a session deep link", () => {
    const tree = paintAt("/projects/p-1/frames/f-1");
    expect(classes(byId(tree, "dashboard"))).toContain("hidden");
    expect(classes(byId(tree, "workspace"))).toContain("hidden");
    const loading = byId(tree, "route-loading");
    expect(loading).not.toBeNull();
    expect(loading?.props?.hidden).toBeFalsy();
  });

  it("does not paint the dashboard under a project deep link", () => {
    const tree = paintAt("/projects/p-1");
    expect(classes(byId(tree, "dashboard"))).toContain("hidden");
    expect(byId(tree, "route-loading")?.props?.hidden).toBeFalsy();
  });

  it("puts New project in the hero as the one primary action, beside Import", () => {
    const tree = paintAt("/");
    expect(classes(byId(tree, "dash-new-project"))).toContain("solid-btn");
    expect(classes(byId(tree, "dash-import-session"))).toContain("outline-btn");
    for (const id of ["dash-new-project", "dash-import-session", "session-package-input"]) {
      const trail = ancestry(tree, id) || [];
      expect(trail.some((cls) => cls.includes("dash-hero"))).toBe(true);
      expect(trail.some((cls) => cls.includes("dash-head"))).toBe(false);
    }
  });

  it("paints the dashboard at the root, with no loading indicator", () => {
    for (const pathname of ["/", "/settings", "/projectsX/p-1"]) {
      const tree = paintAt(pathname);
      expect(classes(byId(tree, "dashboard"))).not.toContain("hidden");
      expect(classes(byId(tree, "workspace"))).toContain("hidden");
      expect(byId(tree, "route-loading")?.props?.hidden).toBe(true);
    }
  });
});

describe("research-focused Shell pruning", () => {
  it("keeps decorative and migration clutter out of Simple mode", () => {
    const tree = paintAt("/");
    for (const id of [
      "dash-import-operon", "osd-archive-btn", "dash-running-count", "dash-running",
      "settings-gear", "ws-theme",
    ]) {
      expect(byId(tree, id), id).toBeNull();
    }
    for (const selector of [".wm-beta", ".lang-seg", ".side-foot"]) {
      const cls = selector.slice(1);
      expect(someNode(tree, (node) => classes(node).includes(cls)), selector).toBe(false);
    }
    expect(countLazy(tree)).toBe(0);
    expect(countType(tree, EffortSelect)).toBe(0);
    expect(countType(tree, ModelSelect)).toBe(1);
  });

  it("reveals the Expert-only dashboard, archive and effort controls without restoring duplicate chrome", () => {
    setCustomizeExpertMode(true);
    const tree = paintAt("/");
    expect(byId(tree, "dash-import-operon")).not.toBeNull();
    expect(byId(tree, "osd-archive-btn")).not.toBeNull();
    expect(countLazy(tree)).toBe(1);
    expect(countType(tree, EffortSelect)).toBe(1);
    expect(countType(tree, ModelSelect)).toBe(1);
    for (const id of ["settings-gear", "ws-theme", "dash-running-count", "dash-running"]) {
      expect(byId(tree, id), id).toBeNull();
    }
    expect(someNode(tree, (node) => classes(node).includes("lang-seg"))).toBe(false);
  });
});
