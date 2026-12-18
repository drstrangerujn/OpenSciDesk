import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const hookState: unknown[] = [];
let hookCursor = 0;
const effects: Array<() => void> = [];

vi.mock("preact/hooks", () => ({
  useState: (initial: unknown) => {
    const index = hookCursor++;
    if (hookState.length === index) {
      hookState.push(typeof initial === "function" ? (initial as () => unknown)() : initial);
    }
    return [
      hookState[index],
      (value: unknown) => {
        hookState[index] =
          typeof value === "function" ? (value as (prev: unknown) => unknown)(hookState[index]) : value;
      },
    ];
  },
  useRef: (initial: unknown) => {
    const index = hookCursor++;
    if (hookState.length === index) hookState.push({ current: initial });
    return hookState[index];
  },
  useEffect: (fn: () => void, deps: unknown[]) => {
    const index = hookCursor++;
    const old = hookState[index] as unknown[] | undefined;
    if (old && deps.every((value, i) => value === old[i])) return;
    hookState[index] = deps;
    effects.push(() => void fn());
  },
}));

const mocks = vi.hoisted(() => ({
  fetch: vi.fn(),
  custTab: vi.fn(),
  alive: (): boolean => true,
  theme: "light",
  layout: "comfortable",
  lang: "system",
  setLang: vi.fn(),
}));
vi.mock("../../i18n", () => ({
  LANG: "en",
  t: (key: string, ...args: unknown[]) => [key, ...args].join(" "),
  tOptional: () => null,
  langPreference: () => mocks.lang,
  setLang: mocks.setLang,
  onLanguageChange: () => () => undefined,
}));
vi.mock("./use-timer-lease", () => ({ useAlive: () => mocks.alive, useTimerLease: () => ({}) }));
vi.mock("../../features/customize/actions", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../features/customize/actions")>()),
  custTab: mocks.custTab,
}));
vi.mock("../../features/theme/theme", () => ({
  getTheme: () => mocks.theme,
  setTheme: (mode: string) => {
    mocks.theme = mode;
  },
}));
vi.mock("../../features/customize/layout", () => ({
  getLayout: () => mocks.layout,
  setLayout: (name: string) => {
    mocks.layout = name;
  },
}));

import { GeneralTab } from "./GeneralTab";
import { Seg } from "./ui";
import { ThemePreview } from "./ThemePreview";
import { PalettePreview } from "./PalettePreview";
import { DiagnosticsTab } from "./DiagnosticsTab";
import { ProductUpdate } from "./ProductUpdate";

type Node = {
  type?: unknown;
  props?: Record<string, unknown> & { children?: unknown; value?: string; onPick?: (value: string) => void };
};

function findAll(node: unknown, type: unknown, out: Node[] = []): Node[] {
  if (Array.isArray(node)) {
    node.forEach((child) => findAll(child, type, out));
    return out;
  }
  if (!node || typeof node !== "object") return out;
  const current = node as Node;
  if (current.type === type) out.push(current);
  findAll(current.props?.children, type, out);
  return out;
}

function segments(node: unknown, out: Node[] = []): Node[] {
  return findAll(node, Seg, out);
}

function render(): Node {
  hookCursor = 0;
  return GeneralTab() as Node;
}

beforeEach(() => {
  hookState.length = 0;
  hookCursor = 0;
  effects.length = 0;
  mocks.theme = "light";
  mocks.layout = "comfortable";
  mocks.lang = "system";
  mocks.setLang.mockReset().mockImplementation((value: string) => {
    mocks.lang = value;
  });
  mocks.custTab.mockReset();
  mocks.fetch.mockReset().mockImplementation(() => Promise.resolve(new Response("{}")));
  vi.stubGlobal("fetch", mocks.fetch);
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe("General theme and layout", () => {
  it("move their own control without remounting or re-reading the tab", async () => {
    render();
    effects.splice(0).forEach((effect) => effect());
    await vi.waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));

    let tree = render();
    const theme = findAll(tree, ThemePreview)[0]!;
    const [layout] = segments(tree);
    theme!.props!.onPick!("dark");
    layout!.props!.onPick!("compact");

    tree = render();
    const shownTheme = findAll(tree, ThemePreview)[0]!;
    const [shownLayout] = segments(tree);
    expect(shownTheme!.props!.value).toBe("dark");
    expect(shownLayout!.props!.value).toBe("compact");
    expect(mocks.custTab).not.toHaveBeenCalled();
    expect(effects).toHaveLength(0);
    expect(mocks.fetch).toHaveBeenCalledTimes(1);
  });
});

describe("General language", () => {
  it("offers following the system and shows it until a language is picked", () => {
    const [, language] = segments(render());
    expect(language!.props!.value).toBe("system");
    const options = language!.props!.options as Array<[string, string]>;
    expect(options.map(([value]) => value)).toEqual(["zh", "en", "system"]);
    expect(options[2]![1]).toBe("System");

    language!.props!.onPick!("en");
    expect(mocks.setLang).toHaveBeenLastCalledWith("en");
    expect(segments(render())[1]!.props!.value).toBe("en");

    language!.props!.onPick!("system");
    expect(mocks.setLang).toHaveBeenLastCalledWith("system");
    expect(segments(render())[1]!.props!.value).toBe("system");
  });
});

describe("General mode pruning", () => {
  it("shows the palette picker only in Expert mode and never embeds Diagnostics", () => {
    hookState.length = 0;
    hookCursor = 0;
    effects.length = 0;
    const simple = GeneralTab({ expert: false }) as Node;
    expect(findAll(simple, PalettePreview)).toHaveLength(0);
    expect(findAll(simple, DiagnosticsTab)).toHaveLength(0);

    hookState.length = 0;
    hookCursor = 0;
    effects.length = 0;
    const expert = GeneralTab({ expert: true }) as Node;
    expect(findAll(expert, PalettePreview)).toHaveLength(1);
    expect(findAll(expert, DiagnosticsTab)).toHaveLength(0);
  });
});

describe("General update card", () => {
  it("mounts the check-for-updates card without issuing a write", async () => {
    const tree = render();
    const found: unknown[] = [];
    const walk = (node: unknown): void => {
      if (Array.isArray(node)) return node.forEach(walk);
      if (!node || typeof node !== "object") return;
      const current = node as Node;
      if (current.type === ProductUpdate) found.push(current);
      walk(current.props?.children);
    };
    walk(tree);
    expect(found).toHaveLength(1);

    effects.splice(0).forEach((effect) => effect());
    await vi.waitFor(() => expect(mocks.fetch).toHaveBeenCalled());
    // GeneralTab's own read is GET-only; ProductUpdate owns update checks
    // once mounted, and no write happens on open.
    expect(
      mocks.fetch.mock.calls.every(([, init]) => (init?.method || "GET") === "GET"),
    ).toBe(true);
  });

  it("shows the product version in simple mode", () => {
    hookCursor = 0;
    const tree = GeneralTab({ expert: false }) as Node;
    const found: unknown[] = [];
    const walk = (node: unknown): void => {
      if (Array.isArray(node)) return node.forEach(walk);
      if (!node || typeof node !== "object") return;
      const current = node as Node;
      if (current.type === ProductUpdate) found.push(current);
      walk(current.props?.children);
    };
    walk(tree);
    expect(found).toHaveLength(1);
  });
});
