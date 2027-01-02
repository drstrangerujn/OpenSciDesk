import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const hooks = vi.hoisted(() => {
  const stores = new Map<string, unknown[]>();
  const effects: Array<() => void> = [];
  let slots: unknown[] = [];
  let cursor = 0;
  let updates = 0;
  return {
    effects,
    updates: () => updates,
    reset() {
      stores.clear();
      effects.length = 0;
      updates = 0;
    },
    begin(key: string) {
      if (!stores.has(key)) stores.set(key, []);
      slots = stores.get(key)!;
      cursor = 0;
    },
    useState(initial: unknown) {
      const store = slots;
      const index = cursor++;
      if (store.length === index) store.push(typeof initial === "function" ? (initial as () => unknown)() : initial);
      return [
        store[index],
        (value: unknown) => {
          updates += 1;
          store[index] = typeof value === "function" ? (value as (prev: unknown) => unknown)(store[index]) : value;
        },
      ];
    },
    useRef(initial: unknown) {
      const index = cursor++;
      if (slots.length === index) slots.push({ current: initial });
      return slots[index];
    },
    useEffect(fn: () => void, deps: unknown[]) {
      const index = cursor++;
      const old = slots[index] as unknown[] | undefined;
      if (old && deps.every((value, i) => value === old[i])) return;
      slots[index] = deps;
      effects.push(() => void fn());
    },
  };
});

vi.mock("preact/hooks", () => ({ useState: hooks.useState, useRef: hooks.useRef, useEffect: hooks.useEffect }));

const mocks = vi.hoisted(() => ({ fetch: vi.fn(), hint: vi.fn(), alive: (): boolean => true }));
vi.mock("../../i18n", () => ({
  LANG: "en",
  t: (key: string, ...args: unknown[]) => [key, ...args].join(" "),
  tOptional: () => null,
  onLanguageChange: () => () => undefined,
}));
vi.mock("./use-timer-lease", () => ({ useAlive: () => mocks.alive, useTimerLease: () => ({}) }));
vi.mock("../../features/customize/actions", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../features/customize/actions")>()),
  refreshCustTab: vi.fn(),
}));
vi.mock("../../features/customize/host", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../features/customize/host")>()),
  confirmAction: () => true,
  hint: mocks.hint,
}));

import { currentId } from "../../stores/session";
import { PermissionsTab } from "./PermissionsTab";

type Node = {
  type?: unknown;
  key?: unknown;
  props?: Record<string, unknown> & { children?: unknown; disabled?: boolean; onClick?: () => unknown };
};

const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

function expand(node: unknown, path: string): unknown {
  if (Array.isArray(node)) return node.map((child, i) => expand(child, `${path}/${i}`));
  if (!node || typeof node !== "object") return node;
  const vnode = node as Node;
  if (typeof vnode.type === "function") {
    const where = `${path}/${vnode.type.name}:${String(vnode.key ?? "")}`;
    hooks.begin(where);
    return expand((vnode.type as (props: unknown) => unknown)(vnode.props), where);
  }
  return { ...vnode, props: { ...vnode.props, children: expand(vnode.props?.children, path) } };
}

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
  return find(current.props?.children, match);
}

const render = () => expand({ type: PermissionsTab, props: {} }, "root");

async function settle(): Promise<void> {
  hooks.effects.splice(0).forEach((effect) => effect());
  for (let i = 0; i < 10; i += 1) await Promise.resolve();
  await new Promise((resolve) => setTimeout(resolve, 0));
}

const APPROVALS = {
  items: [
    {
      id: "ap-1",
      rule: "bash:exec",
      summary: "rm tmp.txt",
      status: "pending",
      scope: "once",
      action_sha256: "sha-1",
    },
    {
      id: "gr-1",
      rule: "fs:write",
      summary: "results/",
      status: "approved",
      scope: "session",
      action_sha256: "sha-2",
      revoked_at: null,
    },
  ],
  next: null,
};

beforeEach(() => {
  hooks.reset();
  mocks.fetch.mockReset();
  mocks.hint.mockReset();
  currentId.value = "f-1";
  vi.stubGlobal("fetch", mocks.fetch);
});
afterEach(() => {
  currentId.value = null;
  vi.unstubAllGlobals();
});

describe("PermissionsTab /v2/approvals contract", () => {
  it("renders pending approvals and decides them via POST /v2/approvals/{id}/decide", async () => {
    mocks.fetch.mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/v2/approvals") return Promise.resolve(response(APPROVALS));
      if (url === "/v2/approvals/ap-1/decide" && init?.method === "POST") {
        return Promise.resolve(response({ id: "ap-1", status: "approved" }));
      }
      return Promise.resolve(response({}));
    });
    render();
    await settle();

    const tree = render();
    expect(find(tree, (n) => n.props?.["data-approval-id"] === "ap-1")).not.toBeNull();
    expect(find(tree, (n) => n.props?.["data-grant-id"] === "gr-1")).not.toBeNull();

    const allowOnce = find(tree, (n) => n.type === "button" && n.props?.["data-decide"] === "once")!;
    await allowOnce.props!.onClick!();
    await settle();

    const decideCall = mocks.fetch.mock.calls.find(([url]) => url === "/v2/approvals/ap-1/decide");
    expect(decideCall).toBeTruthy();
    expect(JSON.parse(String((decideCall![1] as RequestInit).body))).toEqual({
      decision: "approved",
      action_sha256: "sha-1",
      scope: "once",
    });
    expect(mocks.hint).toHaveBeenCalledWith("toast.perm.ruleUpdated");
  });

  it("formats /v2 nested error envelope when decision fails with 409", async () => {
    mocks.fetch.mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/v2/approvals") return Promise.resolve(response(APPROVALS));
      if (url === "/v2/approvals/ap-1/decide" && init?.method === "POST") {
        return Promise.resolve(
          response({ error: { code: "action_changed", message: "action payload changed" } }, 409),
        );
      }
      return Promise.resolve(response({}));
    });
    render();
    await settle();

    const denyBtn = find(render(), (n) => n.type === "button" && n.props?.["data-decide"] === "deny")!;
    await denyBtn.props!.onClick!();
    await settle();

    expect(mocks.hint).toHaveBeenCalledWith(
      "toast.perm.updateFailed action payload changed",
      true,
    );
  });

  it("revokes standing grants via DELETE /v2/grants/{id} without calling legacy /osd/permissions", async () => {
    mocks.fetch.mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/v2/approvals") return Promise.resolve(response(APPROVALS));
      if (url === "/v2/grants/gr-1" && init?.method === "DELETE") {
        return Promise.resolve(response({ id: "gr-1", revoked: true }));
      }
      return Promise.resolve(response({}));
    });
    render();
    await settle();

    const resetBtn = find(render(), (n) => n.type === "button" && n.props?.children === "cust.perm.resetBtn")!;
    await resetBtn.props!.onClick!();
    await settle();

    expect(mocks.fetch).toHaveBeenCalledWith(
      "/v2/grants/gr-1",
      expect.objectContaining({ method: "DELETE" }),
    );
    expect(mocks.fetch.mock.calls.some(([url]) => String(url).includes("/permissions"))).toBe(false);
    expect(mocks.hint).toHaveBeenCalledWith("toast.perm.resetDone");
  });
});
