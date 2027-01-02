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
  hint: vi.fn(),
  alive: (): boolean => true,
}));
vi.mock("../../i18n", () => ({
  LANG: "en",
  t: (key: string, ...args: unknown[]) => [key, ...args].join(" "),
  tOptional: () => null,
  onLanguageChange: () => () => undefined,
}));
vi.mock("./use-timer-lease", () => ({ useAlive: () => mocks.alive }));
vi.mock("../../features/customize/host", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../features/customize/host")>()),
  hint: mocks.hint,
}));
vi.mock("../../features/customize/actions", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../features/customize/actions")>()),
  refreshCustTab: vi.fn(),
}));
vi.mock("../../features/send/environment", () => ({
  refreshEnvironmentStatus: vi.fn(async () => ({ environments: [] })),
}));

import { ComputeTab } from "./ComputeTab";

type Node = {
  type?: unknown;
  props?: Record<string, unknown> & { children?: unknown };
};

const reply = (body: unknown) =>
  Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve(JSON.stringify(body)) });

function text(node: unknown): string {
  if (Array.isArray(node)) return node.map(text).join(" ");
  if (typeof node === "string" || typeof node === "number") return String(node);
  return node && typeof node === "object" ? text((node as Node).props?.children) : "";
}

function render(): Node {
  hookCursor = 0;
  return ComputeTab() as Node;
}

async function flush(): Promise<void> {
  for (let i = 0; i < 30; i += 1) await Promise.resolve();
}

beforeEach(() => {
  hookState.length = 0;
  hookCursor = 0;
  effects.length = 0;
  mocks.hint.mockReset();
  mocks.fetch.mockReset().mockImplementation((url: string) => {
    if (url === "/osd/compute/local-host") {
      return reply({
        python_version: "3.12.8",
        cpu: { cores: 16 },
        memory: { total_gb: 64 },
        gpu: { available: true, name: "RTX 4090" },
      });
    }
    return reply({});
  });
  vi.stubGlobal("fetch", mocks.fetch);
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe("ComputeTab /osd/compute/local-host", () => {
  it("reads host specs from /osd/compute/local-host without calling removed /compute/jobs or /kernel/install routes", async () => {
    render();
    effects.splice(0).forEach((effect) => effect());
    await flush();

    const treeText = text(render());
    expect(treeText).toContain("Python 3.12.8");
    expect(treeText).toContain("16 CPU");
    expect(treeText).toContain("64 GB RAM");
    expect(treeText).toContain("RTX 4090");

    const urls = mocks.fetch.mock.calls.map(([url]) => String(url));
    expect(urls).toContain("/osd/compute/local-host");
    expect(urls.some((u) => u.includes("/compute/jobs"))).toBe(false);
    expect(urls.some((u) => u.includes("/compute/gpu"))).toBe(false);
    expect(urls.some((u) => u.includes("/compute/local/hostinfo"))).toBe(false);
    expect(urls.some((u) => u.includes("/kernel/install"))).toBe(false);
  });
});
