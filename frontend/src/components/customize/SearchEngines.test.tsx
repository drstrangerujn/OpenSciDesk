import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// The API-key input on Settings → Network submits on Enter — unless the Enter
// belongs to an IME composition (pinyin candidate confirmation), which must
// not save a half-typed key.

const hookState: unknown[] = [];
let hookCursor = 0;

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
  useRef: (initial: unknown) => ({ current: initial }),
  useEffect: () => undefined,
}));

const mocks = vi.hoisted(() => ({ api: vi.fn(), hint: vi.fn() }));
vi.mock("../../features/customize/api", () => ({ api: mocks.api, apiErrorText: (e: unknown) => String(e) }));
vi.mock("../../features/customize/host", () => ({ hint: mocks.hint }));
vi.mock("./use-timer-lease", () => ({ useAlive: () => () => true, useTimerLease: () => ({}) }));

import { SearchEngines } from "./SearchEngines";

type Node = {
  type?: unknown;
  props?: Record<string, unknown> & {
    children?: unknown;
    onInput?: (e: unknown) => void;
    onKeyDown?: (e: unknown) => void;
  };
};

function find(node: unknown, match: (node: Node) => boolean): Node | null {
  if (Array.isArray(node)) {
    for (const child of node) {
      const found = find(child, match);
      if (found) return found;
    }
    return null;
  }
  if (!node || typeof node !== "object") return null;
  const current = node as Node;
  if (match(current)) return current;
  // A component vnode is lazy: descend into the component's own output too.
  if (typeof current.type === "function") {
    const inner = (current.type as (props: unknown) => unknown)(current.props);
    const found = find(inner, match);
    if (found) return found;
  }
  return find(current.props?.children, match);
}

const RAW = {
  engines: [{ id: "tavily", enabled: true, accepts_key: true, key_configured: false }],
};

function keyInput() {
  hookCursor = 0;
  const tree = SearchEngines({ raw: RAW, onSaved: () => undefined }) as Node;
  return find(tree, (node) => typeof node.props?.["data-engine-key"] === "string");
}

const enter = (extra: Record<string, unknown>) => ({
  key: "Enter",
  preventDefault: vi.fn(),
  ...extra,
});

async function settle(): Promise<void> {
  for (let i = 0; i < 10; i += 1) await Promise.resolve();
  await new Promise((resolve) => setTimeout(resolve, 0));
}

describe("SearchEngines API-key Enter vs IME", () => {
  beforeEach(() => {
    hookState.length = 0;
    hookCursor = 0;
    mocks.api.mockReset();
    mocks.hint.mockReset();
    mocks.api.mockResolvedValue({ engines: RAW.engines });
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("an IME composition Enter does not save, a plain Enter does", async () => {
    keyInput()!.props!.onInput!({ target: { value: "sk-test" } });
    const input = keyInput()!;

    input.props!.onKeyDown!(enter({ isComposing: true }));
    input.props!.onKeyDown!(enter({ keyCode: 229 }));
    expect(mocks.api).not.toHaveBeenCalled();

    input.props!.onKeyDown!(enter({}));
    await settle();
    expect(mocks.api).toHaveBeenCalledWith(
      "/search/config",
      expect.objectContaining({ method: "POST" }),
    );
    expect(JSON.stringify((mocks.api.mock.calls[0]?.[1] as { body: string }).body)).toContain("sk-test");
  });
});
