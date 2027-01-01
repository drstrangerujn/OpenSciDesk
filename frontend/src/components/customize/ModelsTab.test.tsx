import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const hookState: unknown[] = [];
let hookCursor = 0;
const effects: Array<() => void> = [];

vi.mock("preact/hooks", () => ({
  useState: (initial: unknown) => {
    const index = hookCursor++;
    if (hookState.length === index) hookState.push(initial);
    return [hookState[index], (value: unknown) => {
      hookState[index] = typeof value === "function" ? (value as (prev: unknown) => unknown)(hookState[index]) : value;
    }];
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

const mocks = vi.hoisted(() => ({ fetch: vi.fn(), alive: (): boolean => true }));
vi.mock("../../i18n", () => ({
  LANG: "en",
  t: (key: string) => key,
  tOptional: () => null,
  onLanguageChange: () => undefined,
}));
vi.mock("./use-timer-lease", () => ({ useAlive: () => mocks.alive }));
vi.mock("../../features/customize/actions", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../features/customize/actions")>()),
  custTab: () => undefined,
}));

import { CapabilityBadges } from "../onboarding/CapabilityBadges";
import { TwoStepDelete } from "./TwoStepDelete";
import {
  EndpointModelPanel,
  LocalEndpointRow,
  ModelsTab,
  OpenCodeSubscriptionCard,
  ProfileGroup,
  ProfileRow,
  profileKeyLabel,
} from "./ModelsTab";

type Node = { type?: unknown; ref?: unknown; props?: Record<string, unknown> & { children?: unknown } };
const response = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });

function render(): Node {
  hookCursor = 0;
  return ModelsTab() as Node;
}
function content(node: unknown): string {
  if (Array.isArray(node)) return node.map(content).join(" ");
  if (typeof node === "string" || typeof node === "number") return String(node);
  return node && typeof node === "object" ? content((node as Node).props?.children) : "";
}
function tagged(node: unknown, key: string): Node[] {
  const found: Node[] = [];
  const walk = (current: unknown): void => {
    if (Array.isArray(current)) return current.forEach(walk);
    if (!current || typeof current !== "object") return;
    const n = current as Node;
    if (n.props && key in n.props) found.push(n);
    walk(n.props?.children);
  };
  walk(node);
  return found;
}

const LIVE_PROVIDERS = {
  providers: [
    {
      name: "openai",
      kind: "openai_chat",
      base_url: "https://gateway.example.test/v1",
      has_credential: true,
      credential_name: "openai_api_key",
      is_local: false,
      models: [],
    },
  ],
  presets: [],
  default_provider: "openai",
  default_model: "research-model",
  reviewer_model: "",
};

async function open(routes: Record<string, () => Response>): Promise<Node> {
  mocks.fetch.mockImplementation((url: string) => {
    const base = url.split("?")[0]!;
    const route = Object.keys(routes).find(
      (path) => base === path || base === "/v2" + path || base === "/osd" + path || base === "/api/v1" + path,
    );
    return Promise.resolve(route ? routes[route]!() : response({ error: "nope" }, 404));
  });
  render();
  effects.splice(0).forEach((effect) => effect());
  await vi.waitFor(() => expect(mocks.fetch).toHaveBeenCalled());
  // Let the awaited responses settle into state before reading the tree.
  for (let i = 0; i < 10; i += 1) await Promise.resolve();
  await new Promise((resolve) => setTimeout(resolve, 0));
  return render();
}

beforeEach(() => {
  hookState.length = 0;
  hookCursor = 0;
  effects.length = 0;
  mocks.fetch.mockReset();
  vi.stubGlobal("fetch", mocks.fetch);
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("ModelsTab active configuration", () => {
  it("shows the environment/settings model when no profile is saved", async () => {
    const tree = await open({
      "/v2/providers": () => response(LIVE_PROVIDERS),
      "/v2/auth/chatgpt-plan": () => response({ state: "login_required", available: false, models: [] }),
    });
    const text = content(tree);
    expect(text).toContain("research-model");
    expect(text).not.toContain("cust.models.empty2");
    const row = tagged(tree, "data-live-model")[0];
    expect(row).toBeTruthy();
    expect(content(row)).toContain("cust.models.hasKey");
    expect(content(row)).toMatch(/environment/i);
  });

  it("shows a model id shaped like a credential prefix as itself, not [redacted]", async () => {
    const tree = await open({
      "/v2/providers": () => response({ ...LIVE_PROVIDERS, default_model: "ark-code-latest" }),
      "/v2/auth/chatgpt-plan": () => response({ state: "login_required", available: false, models: [] }),
    });
    const row = content(tagged(tree, "data-live-model")[0]);
    expect(row).toContain("ark-code-latest");
    expect(row).not.toContain("[redacted]");
  });

  it("still redacts a real key that ended up in the live row", async () => {
    const pasted = "sk-proj-fake-Q3vT9wXk2LmN8pRz4YbC7dFh1JsA6uEo";
    const tree = await open({
      "/v2/providers": () =>
        response({
          ...LIVE_PROVIDERS,
          default_model: pasted,
          providers: [{ ...LIVE_PROVIDERS.providers[0]!, base_url: "https://proxy.example/v1?key=s3cr3tv4lu3" }],
        }),
      "/v2/auth/chatgpt-plan": () => response({ state: "login_required", available: false, models: [] }),
    });
    const row = content(tagged(tree, "data-live-model")[0]);
    expect(row).not.toContain("Q3vT9wXk2LmN8pRz4YbC7dFh1JsA6uEo");
    expect(row).not.toContain("s3cr3tv4lu3");
    expect(row).toContain("[redacted]");
  });

  it("redacts an Ark key that ended up in the live row", async () => {
    const pasted = ["ark-fake", "3f2a9c1e", "7b4d", "4e8a", "9c2f", "1a2b3c4d5e6f", "ab12c"].join("-");
    const tree = await open({
      "/v2/providers": () => response({ ...LIVE_PROVIDERS, default_model: pasted }),
      "/v2/auth/chatgpt-plan": () => response({ state: "login_required", available: false, models: [] }),
    });
    const row = content(tagged(tree, "data-live-model")[0]);
    expect(row).not.toContain("3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f");
    expect(row).toContain("[redacted]");
  });

  it("keeps the empty state when nothing is configured anywhere", async () => {
    const tree = await open({
      "/v2/providers": () =>
        response({
          ...LIVE_PROVIDERS,
          providers: [{ ...LIVE_PROVIDERS.providers[0]!, has_credential: false }],
        }),
      "/v2/auth/chatgpt-plan": () => response({ state: "login_required", available: false, models: [] }),
    });
    expect(tagged(tree, "data-live-model")).toHaveLength(0);
    expect(content(tree)).toContain("cust.models.empty2");
  });

  it("does not add a second active row when a saved profile is active", async () => {
    const tree = await open({
      "/v2/providers": () =>
        response({
          ...LIVE_PROVIDERS,
          default_model: "openai/research-model",
          providers: [{ ...LIVE_PROVIDERS.providers[0]!, models: ["research-model"] }],
        }),
      "/v2/auth/chatgpt-plan": () => response({ state: "login_required", available: false, models: [] }),
    });
    expect(tagged(tree, "data-live-model")).toHaveLength(0);
  });

  it("still lists profiles when chatgpt-plan status cannot be read", async () => {
    const tree = await open({
      "/v2/providers": () =>
        response({
          ...LIVE_PROVIDERS,
          default_model: "",
          providers: [{ ...LIVE_PROVIDERS.providers[0]!, models: ["m"] }],
        }),
    });
    expect(tagged(tree, "data-live-model")).toHaveLength(0);
    expect(content(tree)).not.toContain("versions.load.err");
  });
});

describe("local endpoint add", () => {
  it("adds a local model once however often Add is pressed while the write is in flight", async () => {
    let finish!: (value: Response) => void;
    mocks.fetch.mockImplementation((url: string, init?: RequestInit) =>
      url === "/v2/settings" && init?.method === "PATCH"
        ? new Promise<Response>((resolve) => (finish = resolve))
        : Promise.resolve(response({ settings: {} })),
    );
    const patches = () =>
      mocks.fetch.mock.calls.filter(([url, init]) => url === "/v2/settings" && (init as RequestInit)?.method === "PATCH");
    const endpoint = {
      label: "Ollama",
      provider: "ollama" as const,
      base_url: "http://127.0.0.1:11434/v1",
      models: ["llama3"],
      default_model: "llama3",
    };
    const row = () => {
      hookCursor = 0;
      return LocalEndpointRow({ endpoint, profiles: [] }) as Node;
    };
    const add = () => (row().props!.children as Node[]).find((node) => node?.type === "button")!;

    void (add().props!.onClick as () => Promise<void>)();
    expect(add().props!.disabled).toBe(true);
    void (add().props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(patches()).toHaveLength(1));
    expect(JSON.parse(String((patches()[0]![1] as RequestInit).body)).providers.ollama.models).toEqual(["llama3"]);

    finish(response({ settings: {} }));
    await vi.waitFor(() => expect(add().props!.disabled).toBe(false));
    expect(patches()).toHaveLength(1);
  });
});

describe("composer model list after a profile change", () => {
  const modelReads = () =>
    mocks.fetch.mock.calls.filter(
      ([url, init]) => url === "/v2/providers" && (!(init as RequestInit)?.method || (init as RequestInit).method === "GET"),
    ).length;
  const find = (node: unknown, match: (node: Node) => boolean): Node | null => {
    if (Array.isArray(node)) {
      for (const child of node) {
        const found = find(child, match);
        if (found) return found;
      }
      return null;
    }
    if (!node || typeof node !== "object") return null;
    const current = node as Node;
    return match(current) ? current : find(current.props?.children, match);
  };

  it("re-reads the list after a profile is added via /v2/settings", async () => {
    await open({
      "/v2/providers": () => response(LIVE_PROVIDERS),
      "/v2/auth/chatgpt-plan": () => response({ state: "login_required", available: false, models: [] }),
      "/v2/settings": () => response({ settings: {} }),
    });
    const before = modelReads();
    const name = find(render(), (node) => node.type === "input" && node.props?.placeholder === "cust.models.namePlaceholder")!;
    (name.props!.onInput as (e: unknown) => void)({ target: { value: "Second" } });
    const add = find(render(), (node) => node.type === "button" && node.props?.class === "solid-btn")!;
    await (add.props!.onClick as () => Promise<void>)();
    expect(mocks.fetch.mock.calls.some(([url, init]) => url === "/v2/settings" && (init as RequestInit)?.method === "PATCH")).toBe(true);
    expect(modelReads()).toBeGreaterThan(before);
  });

  it("re-reads the list after a profile that is not active is deleted", async () => {
    mocks.fetch.mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/v2/settings" && (!init?.method || init.method === "GET")) {
        return Promise.resolve(
          response({
            settings: {
              providers: {
                other: { kind: "openai_chat", base_url: "", credential_name: "other_key", models: ["m-2"] },
              },
            },
          }),
        );
      }
      return Promise.resolve(response({ providers: [], presets: [], settings: {}, deleted: true }));
    });
    const props = {
      p: { id: "other/m-2", provider_name: "other", name: "Other", model: "m-2" },
      activeId: "openai/m-1",
      protocols: [],
      onEdit: () => {},
    };
    const renderRow = (): Node => {
      hookCursor = 0;
      return expandTree(ProfileRow(props)) as Node;
    };
    const trigger = find(renderRow(), (node) => node.props?.class === "icon-ghost")!;
    (trigger.props!.onClick as () => void)();
    const confirm = find(renderRow(), (node) => node.props?.class === "outline-btn small danger")!;
    (confirm.props!.onClick as () => void)();
    await vi.waitFor(() =>
      expect(
        mocks.fetch.mock.calls.some(
          ([url, init]) =>
            url === "/v2/credentials/other_key" && (init as RequestInit)?.method === "DELETE",
        ),
      ).toBe(true),
    );
    await vi.waitFor(() =>
      expect(
        mocks.fetch.mock.calls.some(
          ([url, init]) =>
            url === "/v2/settings" && (init as RequestInit)?.method === "PATCH",
        ),
      ).toBe(true),
    );
    await vi.waitFor(() => expect(modelReads()).toBeGreaterThanOrEqual(1));
  });

  it("re-reads the list after a local model is added", async () => {
    mocks.fetch.mockImplementation(() => Promise.resolve(response({ providers: [], presets: [], settings: {} })));
    hookCursor = 0;
    const row = LocalEndpointRow({
      endpoint: { label: "Ollama", provider: "ollama", base_url: "http://127.0.0.1:11434/v1", models: ["llama3"], default_model: "llama3" },
      profiles: [],
    }) as Node;
    const add = (row.props!.children as Node[]).find((node) => node?.type === "button")!;
    await (add.props!.onClick as () => Promise<void>)();
    expect(modelReads()).toBeGreaterThanOrEqual(1);
  });
});

describe("profile key label", () => {
  it("names an environment credential instead of reporting no key", () => {
    expect(profileKeyLabel({ has_api_key: false, credential_source: "environment" })).toMatch(/environment/i);
    expect(profileKeyLabel({ has_api_key: true, credential_source: "profile" })).toBe("cust.models.hasKey");
    expect(profileKeyLabel({ has_api_key: false, credential_source: "local", base_url: "http://10.0.0.5:8000/v1" })).toBe(
      "cust.models.local.keyless",
    );
    expect(profileKeyLabel({ has_api_key: false, credential_source: "missing" })).toBe("cust.models.noKey");
    // An older daemon sends no `credential_source`: the loopback rule still applies.
    expect(profileKeyLabel({ has_api_key: false, base_url: "http://127.0.0.1:11434/v1" })).toBe("cust.models.local.keyless");
  });
});

// M2 / P0-01: the row must explain the next request from the server's
// effective-capability projection, with provenance, instead of leaving the
// last probe observation to speak for it.
function findNode(node: unknown, match: (node: Node) => boolean): Node | null {
  if (Array.isArray(node)) {
    for (const child of node) {
      const found = findNode(child, match);
      if (found) return found;
    }
    return null;
  }
  if (!node || typeof node !== "object") return null;
  const current = node as Node;
  if (match(current)) return current;
  return findNode(current.props?.children, match);
}

function badgeTree(tree: unknown): Node | null {
  const vnode = findNode(tree, (node) => node.type === CapabilityBadges);
  return vnode
    ? ((vnode.type as (props: unknown) => unknown)(vnode.props) as Node)
    : null;
}

function badgeText(tree: unknown): string {
  const rendered = badgeTree(tree);
  return rendered ? content(rendered) : "";
}

function buttonByText(tree: unknown, label: string): Node | null {
  return findNode(
    tree,
    (node) => node.type === "button" && content(node).trim() === label,
  );
}

function savedProfile(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id: "mp-1",
    name: "Saved",
    provider: "chatgpt",
    model: "m",
    base_url: "",
    has_api_key: true,
    ...overrides,
  };
}

function renderProfile(p: Record<string, unknown>): Node {
  hookCursor = 0;
  return ProfileRow({ p, activeId: "", protocols: [], onEdit: () => undefined }) as Node;
}

describe("M2 model capability provenance", () => {
  it("shows the last observation and the next request as two labelled lines", () => {
    hookState.length = 0;
    const tree = renderProfile(
      savedProfile({
        capability_receipt: {
          native_tool_call: "unknown",
          streaming: "true",
          stale: false,
          native_completion: false,
          reachable: true,
          observed_at: 1761177600000,
        },
        effective_capabilities: {
          tool_calling: { value: true, source: "catalog" },
          streaming: { value: true, source: "probe" },
        },
      }),
    );
    const text = badgeText(tree);
    expect(text).toContain("Last test observation");
    expect(text).toContain("Next request uses");
    // A catalogue default is labelled as such; it is not a measured pass.
    expect(text).toContain("on (catalogue default)");
    expect(text).toContain("on (measured)");
    expect(text).toContain("native tool call · unknown");
    expect(text).toContain("observed ");

    const effective = tagged(badgeTree(tree), "data-effective-field");
    expect(effective.map((pill) => pill.props!["data-effective-field"])).toEqual([
      "tool_calling",
      "streaming",
    ]);
    expect(effective.map((pill) => pill.props!["data-source"])).toEqual([
      "catalog",
      "probe",
    ]);
    const observed = tagged(badgeTree(tree), "data-state");
    expect(observed.map((pill) => pill.props!["data-state"])).toEqual([
      "unknown",
      "true",
    ]);
  });

  it("adopts the projection returned by a probe instead of the previous one", async () => {
    hookState.length = 0;
    const p = savedProfile({
      capability_receipt: {
        native_tool_call: "unknown",
        streaming: "unknown",
        stale: false,
        native_completion: false,
        reachable: false,
      },
    });
    let tree = renderProfile(p);
    expect(badgeText(tree)).not.toContain("Next request uses");

    mocks.fetch.mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/v2/providers/probe" && init?.method === "POST") {
        return Promise.resolve(
          response({
            ok: true,
            model_ids: ["m"],
            models: [{ id: "m" }],
            capability_receipt: {
              native_tool_call: "true",
              streaming: "unknown",
              stale: false,
              native_completion: false,
              reachable: true,
              observed_at: 1761177600000,
            },
            effective_capabilities: {
              tool_calling: { value: true, source: "probe" },
              streaming: { value: false, source: "catalog" },
            },
          }),
        );
      }
      return Promise.resolve(response({ ok: true }));
    });

    const test = buttonByText(tree, "cust.models.test")!;
    expect(test).toBeTruthy();
    await (test.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() =>
      expect(badgeText(renderProfile(p))).toContain("Next request uses"),
    );

    tree = renderProfile(p);
    const text = badgeText(tree);
    expect(text).toContain("on (measured)");
    expect(text).toContain("off (catalogue default)");
  });

  it("ignores a projection that is not the two-field B.3 shape", () => {
    hookState.length = 0;
    const tree = renderProfile(
      savedProfile({
        capability_receipt: {
          native_tool_call: "true",
          streaming: "unknown",
          stale: false,
          native_completion: true,
          reachable: true,
        },
        effective_capabilities: {
          tool_calling: { value: true, source: "catalog" },
          streaming: { value: true, source: "catalog" },
          // An extra field is not the B.3 shape: the whole projection is
          // ignored rather than half-believed.
          vision: { value: true, source: "catalog" },
        },
      }),
    );
    const text = badgeText(tree);
    expect(text).toContain("native tool call · true");
    expect(text).not.toContain("Next request uses");
    expect(tagged(badgeTree(tree), "data-effective-field")).toHaveLength(0);
  });

  it("keeps the old observation and projection when the probe fails", async () => {
    // A persistence/transport failure must not turn the failed probe into a
    // new observation or a new next-request decision.
    hookState.length = 0;
    const p = savedProfile({
      capability_receipt: {
        native_tool_call: "true",
        streaming: "unknown",
        stale: false,
        native_completion: true,
        reachable: true,
        observed_at: 1761177600000,
      },
      effective_capabilities: {
        tool_calling: { value: true, source: "explicit_override" },
        streaming: { value: false, source: "catalog" },
      },
    });
    let tree = renderProfile(p);
    const before = badgeText(tree);
    expect(before).toContain("on (explicit config)");

    mocks.fetch.mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/v2/providers/probe" && init?.method === "POST") {
        return Promise.resolve(response({ error: "receipt could not be persisted" }, 500));
      }
      return Promise.resolve(response({ ok: true }));
    });
    await (buttonByText(tree, "cust.models.test")!.props!.onClick as () => Promise<void>)();
    tree = renderProfile(p);
    const after = badgeText(tree);
    // The observation and the next-request decision are the old ones; only the
    // unknown observation row gains the reason the failed attempt reported.
    expect(after).toContain("native tool call · true");
    expect(after).toContain("on (explicit config)");
    expect(after).toContain("off (catalogue default)");
    expect(after).toContain("receipt could not be persisted");
    const effective = tagged(badgeTree(tree), "data-effective-field");
    expect(effective.map((pill) => pill.props!["data-source"])).toEqual([
      "explicit_override",
      "catalog",
    ]);
    const observed = tagged(badgeTree(tree), "data-state");
    expect(observed.map((pill) => pill.props!["data-state"])).toEqual([
      "true",
      "unknown",
    ]);
  });

  it("keeps the previous display when the service sends no projection", () => {
    hookState.length = 0;
    const tree = renderProfile(
      savedProfile({
        capability_receipt: {
          native_tool_call: "true",
          streaming: "false",
          stale: false,
          native_completion: true,
          reachable: true,
        },
      }),
    );
    const text = badgeText(tree);
    expect(text).toContain("native tool call · true");
    expect(text).toContain("streaming · false");
    expect(text).not.toContain("Next request uses");
    expect(tagged(badgeTree(tree), "data-effective-field")).toHaveLength(0);
  });
});

// --- multi-model endpoint save (fetch once, check, save in one act) ---------

// `ModelsTab()` returns a shallow vdom: nested function components are vnodes
// until invoked. These tests need the inside of the panel and the groups, so
// expansion expands exactly those — in document order, which is the order the
// real renderer would give their hooks. Other components (ModelSettings, the
// capability badges) are left alone: expanding the whole tree would need the
// wider store state those tests never set up.
const EXPAND = [EndpointModelPanel, ProfileGroup, ProfileRow, TwoStepDelete];

function expandTree(node: unknown): unknown {
  if (Array.isArray(node)) return node.map(expandTree);
  if (!node || typeof node !== "object") return node;
  const n = node as Node;
  if (EXPAND.includes(n.type as never)) {
    return expandTree((n.type as (props: unknown) => unknown)(n.props));
  }
  if (n.props && n.props.children !== undefined) {
    return { ...n, props: { ...n.props, children: expandTree(n.props.children) } };
  }
  return n;
}

function renderAll(expert = true): Node {
  hookCursor = 0;
  return expandTree(ModelsTab({ expert })) as Node;
}

function byText(node: unknown, text: string): Node | null {
  return findNode(node, (n) => n.type === "button" && content(n).includes(text));
}

async function openWith(routes: Record<string, () => Response>): Promise<Node> {
  return open(routes);
}

function byPlaceholder(tree: unknown, placeholder: string): Node {
  const found = findNode(
    tree,
    (n) => n.type === "input" && n.props?.placeholder === placeholder,
  );
  expect(found).toBeTruthy();
  return found!;
}

function getRef(node: Node): { current: { value: string } | null } | undefined {
  return (node.ref ?? node.props?.ref) as { current: { value: string } | null } | undefined;
}

function typeInto(tree: unknown, placeholder: string, value: string): void {
  const input = byPlaceholder(tree, placeholder);
  if (typeof input.props?.onInput === "function") {
    (input.props.onInput as (e: unknown) => void)({ target: { value } });
  } else {
    const refObj = getRef(input);
    if (refObj && typeof refObj === "object") {
      refObj.current = { value };
    }
  }
}

function countChecked(node: unknown): number {
  if (Array.isArray(node)) return node.reduce((sum, child) => sum + countChecked(child), 0);
  if (!node || typeof node !== "object") return 0;
  const row = node as Node;
  return (
    (row.type === "input" && row.props?.checked === true ? 1 : 0) +
    countChecked(row.props?.children)
  );
}

const TAB_READS = {
  "/v2/providers": () => response({ ...LIVE_PROVIDERS, providers: [{ ...LIVE_PROVIDERS.providers[0]!, models: [] }] }),
  "/v2/auth/chatgpt-plan": () => response({ state: "login_required", available: false, models: [] }),
  "/v2/settings": () => response({ settings: {} }),
};

describe("endpoint model panel: fetch, check, save once", () => {
  it("probes models via /v2/providers/probe, clears API key immediately, and saves models to /v2/settings without secret", async () => {
    await openWith({
      ...TAB_READS,
      "/v2/providers/probe": () =>
        response({ ok: true, model_ids: ["m-a", "m-b", "m-c"], models: [{ id: "m-a" }, { id: "m-b" }, { id: "m-c" }] }),
    });
    const tree = render();
    typeInto(tree, "cust.models.namePlaceholder", "relay");
    typeInto(tree, "cust.models.baseUrlPlaceholder", "https://relay.example/v1");
    typeInto(tree, "API Key", "sk-panel-0000000001");
    const fetchBtn = byText(renderAll(), "Fetch all models from endpoint")!;
    await (fetchBtn.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));
    // API key input must be cleared immediately after POST /v2/providers/probe.
    const keyRef = getRef(byPlaceholder(render(), "API Key"));
    expect(keyRef?.current?.value).toBe("");
    const list = tagged(renderAll(), "data-endpoint-models")[0]!;
    expect(countChecked(list)).toBe(4);

    // Enter key again for explicit credential storage before saving provider.
    typeInto(render(), "API Key", "sk-panel-0000000001");
    mocks.fetch.mockImplementation((url: string, init?: RequestInit) => {
      if (url.startsWith("/v2/credentials/") && init?.method === "PUT") {
        return Promise.resolve(response({ name: "relay_api_key", stored: true }));
      }
      if (url === "/v2/settings") return Promise.resolve(response({ settings: {} }));
      return Promise.resolve(response({ ...LIVE_PROVIDERS, providers: [] }));
    });
    const save = byText(renderAll(), "cust.models.addBtn")!;
    await (save.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() =>
      expect(
        mocks.fetch.mock.calls.some(
          ([url, init]) => url === "/v2/credentials/relay_api_key" && (init as RequestInit)?.method === "PUT",
        ),
      ).toBe(true),
    );
    expect(keyRef?.current?.value).toBe("");
    const patch = mocks.fetch.mock.calls.find(
      ([url, init]) => url === "/v2/settings" && (init as RequestInit)?.method === "PATCH",
    )!;
    const body = JSON.parse(String((patch[1] as RequestInit).body));
    expect(body.providers.relay).toEqual({
      kind: "openai_chat",
      base_url: "https://relay.example/v1",
      credential_name: "relay_api_key",
      models: ["m-a", "m-b", "m-c"],
    });
    expect(JSON.stringify(body)).not.toContain("sk-panel-0000000001");
    expect(mocks.fetch.mock.calls.some(([url]) => url === "/v2/providers")).toBe(true);
  });

  it("names the endpoint a fetch failure belongs to, redacts any secret, and retries clean", async () => {
    let fail = true;
    await openWith({
      ...TAB_READS,
      "/v2/providers/probe": () =>
        fail
          ? response({ error: "the endpoint rejected the API key sk-panel-secret-9999" }, 502)
          : response({ ok: true, model_ids: ["m-a"], models: [{ id: "m-a" }] }),
    });
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://relay.example/v1");
    typeInto(render(), "API Key", "sk-panel-secret-9999");
    const fetch = () => byText(renderAll(), "Fetch all models from endpoint")!;
    await (fetch().props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(content(renderAll())).toContain("relay.example"));
    const errText = content(renderAll());
    expect(errText).toContain("the endpoint rejected the API key");
    expect(errText).not.toContain("sk-panel-secret-9999");
    expect(errText).not.toMatch(/api\.openai\.com/);
    expect(fetch().props!.disabled).toBeFalsy();

    fail = false;
    await (fetch().props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));
  });

  it("keeps manual entry usable when the endpoint returns no models", async () => {
    await openWith({
      ...TAB_READS,
      "/v2/providers/probe": () => response({ ok: true, model_ids: [], models: [] }),
    });
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://relay.example/v1");
    const fetchBtn = byText(renderAll(), "Fetch all models from endpoint")!;
    await (fetchBtn.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(content(renderAll())).toContain("No models returned"));
    expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(0);
    expect(byText(renderAll(), "cust.models.addBtn")).toBeTruthy();
  });

  it("flags a list the endpoint truncated instead of calling it full", async () => {
    await openWith({
      ...TAB_READS,
      "/v2/providers/probe": () =>
        response({
          ok: true,
          model_ids: ["m-a", "m-b"],
          models: [{ id: "m-a" }, { id: "m-b" }],
          truncated: true,
          truncation_reason: "page_budget",
        }),
    });
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://relay.example/v1");
    const fetchBtn = byText(renderAll(), "Fetch all models from endpoint")!;
    await (fetchBtn.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() =>
      expect(tagged(renderAll(), "data-discovery-truncated")).toHaveLength(1),
    );
    const text = content(renderAll());
    expect(text).toContain("page limit reached");
    expect(text).not.toContain("page_budget");
    expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1);
    expect(byText(renderAll(), "cust.models.addBtn")).toBeTruthy();
  });

  it("keeps hidden selections while filtering and names the filtered scope", async () => {
    await openWith({
      ...TAB_READS,
      "/v2/providers/probe": () =>
        response({ ok: true, model_ids: ["m-a", "m-b", "m-c"], models: [{ id: "m-a" }, { id: "m-b" }, { id: "m-c" }] }),
    });
    typeInto(renderAll(), "cust.models.namePlaceholder", "relay");
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://relay.example/v1");
    const fetchBtn = byText(renderAll(), "Fetch all models from endpoint")!;
    await (fetchBtn.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));
    const checkboxes = (list: Node): Node[] => {
      const found: Node[] = [];
      (function walk(n: unknown) {
        if (Array.isArray(n)) return n.forEach(walk);
        if (!n || typeof n !== "object") return;
        const row = n as Node;
        if (row.type === "input" && row.props?.type === "checkbox") found.push(row);
        walk(row.props?.children);
      })(list);
      return found;
    };
    (checkboxes(tagged(renderAll(), "data-endpoint-models")[0]!)[1]!.props!.onChange as (e: unknown) => void)({ target: { checked: false } });

    const search = byPlaceholder(renderAll(), "Filter by model ID…")!;
    (search.props!.onInput as (e: unknown) => void)({ target: { value: "m-b" } });
    let list = tagged(renderAll(), "data-endpoint-models")[0]!;
    expect(checkboxes(list)).toHaveLength(2);
    expect(countChecked(list)).toBe(1);

    (search.props!.onInput as (e: unknown) => void)({ target: { value: "" } });
    list = tagged(renderAll(), "data-endpoint-models")[0]!;
    expect(checkboxes(list)).toHaveLength(4);
    expect(countChecked(list)).toBe(2);

    (search.props!.onInput as (e: unknown) => void)({ target: { value: "m-a" } });
    list = tagged(renderAll(), "data-endpoint-models")[0]!;
    const selectShown = byText(list, "Select the 1 shown")!;
    await (selectShown.props!.onClick as () => Promise<void>)();
    list = tagged(renderAll(), "data-endpoint-models")[0]!;
    expect(countChecked(list)).toBe(2);

    const save = byText(renderAll(), "cust.models.addBtn")!;
    await (save.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() =>
      expect(
        mocks.fetch.mock.calls.some(
          ([url, init]) => url === "/v2/settings" && (init as RequestInit)?.method === "PATCH",
        ),
      ).toBe(true),
    );
    const patch = mocks.fetch.mock.calls.find(
      ([url, init]) => url === "/v2/settings" && (init as RequestInit)?.method === "PATCH",
    )!;
    expect(JSON.parse(String((patch[1] as RequestInit).body)).providers.relay.models.sort()).toEqual([
      "m-a",
      "m-b",
      "m-c",
    ]);
  });

  it("says when the filter matches nothing", async () => {
    await openWith({
      ...TAB_READS,
      "/v2/providers/probe": () => response({ ok: true, model_ids: ["m-a"], models: [{ id: "m-a" }] }),
    });
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://relay.example/v1");
    const fetchBtn = byText(renderAll(), "Fetch all models from endpoint")!;
    await (fetchBtn.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));
    (byPlaceholder(renderAll(), "Filter by model ID…")!.props!.onInput as (e: unknown) => void)({
      target: { value: "no-such-model" },
    });
    expect(tagged(renderAll(), "data-endpoint-models-empty")).toHaveLength(1);
  });

  it("saves the manually entered model alone when nothing is checked", async () => {
    await openWith({
      ...TAB_READS,
      "/v2/providers/probe": () => response({ ok: true, model_ids: ["m-a", "m-b"], models: [{ id: "m-a" }, { id: "m-b" }] }),
    });
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://relay.example/v1");
    const fetchBtn = byText(renderAll(), "Fetch all models from endpoint")!;
    await (fetchBtn.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));
    const list = tagged(renderAll(), "data-endpoint-models")[0]!;
    const header = (list.props!.children as Node[]).find((n) => n.type === "label")!;
    const selectAll = (header.props!.children as Node[]).find((n) => n.type === "input")!;
    (selectAll.props!.onChange as (e: unknown) => void)({ target: { checked: false } });
    typeInto(renderAll(), "cust.models.namePlaceholder", "Solo");
    typeInto(renderAll(), "cust.models.modelPlaceholder2", "m-solo");
    const save = byText(renderAll(), "cust.models.addBtn")!;
    await (save.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() =>
      expect(
        mocks.fetch.mock.calls.some(
          ([url, init]) => url === "/v2/settings" && (init as RequestInit)?.method === "PATCH",
        ),
      ).toBe(true),
    );
    const patch = mocks.fetch.mock.calls.find(
      ([url, init]) => url === "/v2/settings" && (init as RequestInit)?.method === "PATCH",
    )!;
    expect(JSON.parse(String((patch[1] as RequestInit).body)).providers.solo.models).toEqual(["m-solo"]);
  });

  it("clears fetched models, filter query, and warnings when opening Add provider or completing a batch save", async () => {
    await openWith({
      ...TAB_READS,
      "/v2/providers/probe": () =>
        response({ ok: true, model_ids: ["cmd-a", "cmd-b"], models: [{ id: "cmd-a" }, { id: "cmd-b" }], truncated: true, truncation_reason: "page_budget" }),
    });
    typeInto(renderAll(), "cust.models.namePlaceholder", "Relay Provider");
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://api.example.test/provider/v1");
    typeInto(render(), "API Key", "sk-cmd-0000000001");
    const fetchBtn = byText(renderAll(), "Fetch all models from endpoint")!;
    await (fetchBtn.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));
    expect(tagged(renderAll(), "data-discovery-truncated")).toHaveLength(1);
    (byPlaceholder(renderAll(), "Filter by model ID…").props!.onInput as (e: unknown) => void)({
      target: { value: "cmd-a" },
    });

    const addBtn = byText(renderAll(), "+ Add provider / models")!;
    (addBtn.props!.onClick as () => void)();
    let nextTree = renderAll();
    expect(tagged(nextTree, "data-endpoint-models")).toHaveLength(0);
    expect(tagged(nextTree, "data-discovery-truncated")).toHaveLength(0);
    expect(byPlaceholder(nextTree, "cust.models.namePlaceholder").props!.value).toBe("");
    expect(byPlaceholder(nextTree, "cust.models.baseUrlPlaceholder").props!.value).toBe("");

    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://api.example.test/provider/v1");
    await (byText(renderAll(), "Fetch all models from endpoint")!.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));
    await (byText(renderAll(), "cust.models.addBtn")!.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-profile-form")[0]!.props!.open).toBe(false));
    nextTree = renderAll();
    expect(tagged(nextTree, "data-endpoint-models")).toHaveLength(0);
  });

  it("clears fetched models and stale sync provider when editing Base URL or Protocol", async () => {
    const relayProviderProfiles = () =>
      response({
        providers: [
          {
            name: "relay",
            kind: "openai_chat",
            base_url: "https://api.example.test/provider/v1",
            has_credential: true,
            credential_name: "relay_key",
            is_local: false,
            models: ["z-ai/glm-5.3-flash"],
          },
        ],
        presets: [],
        default_provider: "relay",
        default_model: "relay/z-ai/glm-5.3-flash",
        reviewer_model: "",
      });
    await openWith({
      ...TAB_READS,
      "/v2/providers": relayProviderProfiles,
      "/v2/providers/probe": () =>
        response({ ok: true, model_ids: ["z-ai/glm-5.3-flash", "claude-sonnet-5-5"], models: [] }),
    });
    const group = tagged(renderAll(), "data-profile-group")[0]!;
    const syncBtn = findNode(group, (n) => n.type === "button" && content(n).includes("Sync / add models"))!;
    (syncBtn.props!.onClick as () => void)();
    await (byText(renderAll(), "Fetch all models from endpoint")!.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));

    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://new-api.example/v1");
    let updated = renderAll();
    expect(tagged(updated, "data-endpoint-models")).toHaveLength(0);
    expect(content(tagged(updated, "data-profile-form")[0]!)).not.toContain("Leave blank when syncing");

    await (byText(renderAll(), "Fetch all models from endpoint")!.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));
    const probeCalls = mocks.fetch.mock.calls.filter(
      ([url, init]) => url === "/v2/providers/probe" && (init as RequestInit)?.method === "POST",
    );
    const secondBody = JSON.parse(String((probeCalls[1]![1] as RequestInit).body));
    expect(secondBody.base_url).toBe("https://new-api.example/v1");
    expect(secondBody.provider).toBeUndefined();

    const protocolSelect = findNode(
      tagged(renderAll(), "data-profile-form")[0]!,
      (n) => n.type === "select" && n.props?.value === "openai_chat",
    )!;
    (protocolSelect.props!.onChange as (e: unknown) => void)({ target: { value: "anthropic" } });
    updated = renderAll();
    expect(tagged(updated, "data-endpoint-models")).toHaveLength(0);
  });

  it("ignores an in-flight discovery response after resetting or changing Base URL", async () => {
    let resolveSlow!: (value: Response) => void;
    await openWith(TAB_READS);
    mocks.fetch.mockImplementation((url: string, init?: RequestInit) =>
      url === "/v2/providers/probe" && init?.method === "POST"
        ? new Promise<Response>((resolve) => (resolveSlow = resolve))
        : Promise.resolve(response({})),
    );
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://slow.example/v1");
    const pending = (byText(renderAll(), "Fetch all models from endpoint")!.props!.onClick as () => Promise<void>)();
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://fresh.example/v1");
    renderAll();

    resolveSlow(response({ ok: true, model_ids: ["stale-model"], models: [{ id: "stale-model" }] }));
    await pending;
    const after = renderAll();
    expect(tagged(after, "data-endpoint-models")).toHaveLength(0);
    expect(content(after)).not.toContain("stale-model");
  });
});

describe("configured list groups", () => {
  const providersPayload = () =>
    response({
      providers: [
        { name: "relay", kind: "openai_chat", base_url: "https://relay.example/v1", has_credential: true, credential_name: "relay_key", is_local: false, models: ["m-a", "m-b"] },
        { name: "vendor", kind: "openai_chat", base_url: "https://api.vendor.example/v1", has_credential: true, credential_name: "vendor_key", is_local: false, models: ["m-a"] },
      ],
      presets: [],
      default_provider: "relay",
      default_model: "relay/m-a",
      reviewer_model: "",
    });

  it("collapses to the provider name alone; details live inside", async () => {
    await openWith({ ...TAB_READS, "/v2/providers": providersPayload });
    const groups = tagged(renderAll(), "data-profile-group");
    expect(groups).toHaveLength(2);
    const primaryNames = groups.map((group) =>
      content(findNode((group.props!.children as Node[])[0]!, (n) => n.props?.class === "nm")),
    );
    expect(primaryNames[0]).toBe("relay");
    expect(primaryNames[1]).toBe("vendor");
    const counts = groups.map((group) =>
      content(findNode((group.props!.children as Node[])[0]!, (n) => n.props?.class === "prof-group-count")),
    );
    expect(counts[0]).toBe("2 models");
    expect(content((groups[0]!.props!.children as Node[])[0]!)).not.toContain("https://relay.example/v1");
    expect(groups.every((group) => !group.props!.open)).toBe(true);
    const meta = tagged(groups[0]!, "data-group-meta")[0]!;
    const metaText = content(meta);
    expect(metaText).toContain("https://relay.example/v1");
    expect(metaText).toContain("cust.models.activePill");
    expect(content(tagged(groups[1]!, "data-group-meta")[0]!)).toContain("https://api.vendor.example/v1");
    expect(content(groups[0]!)).toContain("m-a");
  });

  it("keeps edit and delete reachable inside a group and wraps row actions in .prof-row-actions", async () => {
    await openWith({
      ...TAB_READS,
      "/v2/providers": providersPayload,
      "/v2/settings": () =>
        response({
          settings: {
            providers: {
              relay: { kind: "openai_chat", base_url: "https://relay.example/v1", credential_name: "relay_key", models: ["m-a", "m-b"] },
            },
          },
        }),
    });
    const group = tagged(renderAll(), "data-profile-group")[0]!;
    const actionBars = tagged(group, "class").filter((n) => n.props?.class === "prof-row-actions");
    expect(actionBars).toHaveLength(2);
    expect(content(actionBars[0]!)).toContain("common.edit");
    const trigger = findNode(group, (n) => n.type === "button" && n.props?.class === "icon-ghost")!;
    (trigger.props!.onClick as () => void)();
    const armed = tagged(renderAll(), "data-profile-group")[0]!;
    const confirm = findNode(armed, (n) => n.props?.class === "outline-btn small danger")!;
    await (confirm.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() =>
      expect(
        mocks.fetch.mock.calls.some(
          ([url, init]) => url === "/v2/settings" && (init as RequestInit)?.method === "PATCH",
        ),
      ).toBe(true),
    );
  });

  it("syncs models for a saved provider group reusing its stored provider credential via /v2/providers/probe", async () => {
    await openWith({
      ...TAB_READS,
      "/v2/providers": providersPayload,
      "/v2/providers/probe": () => response({ ok: true, model_ids: ["m-a", "m-b", "m-d"], models: [] }),
    });
    const group = tagged(renderAll(), "data-profile-group")[0]!;
    const syncBtn = findNode(group, (n) => n.type === "button" && content(n).includes("Sync / add models"))!;
    await (syncBtn.props!.onClick as () => Promise<void>)();

    const form = tagged(renderAll(), "data-profile-form")[0]!;
    expect(form.props!.open).toBe(true);
    const fetchBtn = byText(renderAll(), "Fetch all models from endpoint")!;
    await (fetchBtn.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));

    const probeCall = mocks.fetch.mock.calls.find(
      ([url, init]) => url === "/v2/providers/probe" && (init as RequestInit)?.method === "POST",
    )!;
    const probeBody = JSON.parse(String((probeCall[1] as RequestInit).body));
    expect(probeBody.provider).toBe("relay");
    expect(probeBody.api_key).toBeUndefined();

    const save = byText(renderAll(), "cust.models.addBtn")!;
    await (save.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() =>
      expect(
        mocks.fetch.mock.calls.some(
          ([url, init]) => url === "/v2/settings" && (init as RequestInit)?.method === "PATCH",
        ),
      ).toBe(true),
    );
    const patchCall = mocks.fetch.mock.calls.find(
      ([url, init]) => url === "/v2/settings" && (init as RequestInit)?.method === "PATCH",
    )!;
    const patchBody = JSON.parse(String((patchCall[1] as RequestInit).body));
    expect(patchBody.providers.relay.models).toEqual(["m-a", "m-b", "m-d"]);
  });
});

describe("page layout: groups on the page, form in its own disclosure", () => {
  const providersPayload = () =>
    response({
      providers: [
        { name: "relay", kind: "openai_chat", base_url: "https://relay.example/v1", has_credential: true, is_local: false, models: ["m-a"] },
      ],
      presets: [],
      default_provider: "relay",
      default_model: "",
      reviewer_model: "",
    });

  it("shows the configured groups directly in Simple mode, with no wrapping disclosure", async () => {
    await openWith({ ...TAB_READS, "/v2/providers": providersPayload });
    const tree = renderAll(false);
    expect(tagged(tree, "data-profile-group")).toHaveLength(1);
    expect(content(tree)).not.toContain("自定义 API 与模型配置档");
    const form = tagged(tree, "data-profile-form")[0]!;
    expect(form.props!["data-profile-form"]).toBe("add");
    expect(form.props!.open).toBeFalsy();
    expect(content((form.props!.children as Node[])[0]!)).toBe("cust.models.addHeading");
  });

  it("opens and targets the form when a row's edit is pressed", async () => {
    await openWith({ ...TAB_READS, "/v2/providers": providersPayload });
    const group = tagged(renderAll(), "data-profile-group")[0]!;
    const editButton = findNode(group, (n) => n.type === "button" && content(n) === "common.edit")!;
    await (editButton.props!.onClick as () => Promise<void>)();
    const form = tagged(renderAll(), "data-profile-form")[0]!;
    expect(form.props!["data-profile-form"]).toBe("edit");
    expect(form.props!.open).toBe(true);
    expect(content((form.props!.children as Node[])[0]!)).toBe("cust.models.editHeading");
    const keyInput = byPlaceholder(renderAll(), "cust.models.keyPlaceholderSet")!;
    expect(keyInput.props!.value).toBeUndefined();
    const cancel = byText(renderAll(), "cust.models.cancelEdit")!;
    await (cancel.props!.onClick as () => Promise<void>)();
    expect(tagged(renderAll(), "data-profile-form")[0]!.props!.open).toBe(false);
  });

  it("omits Edit/Delete on catalog-managed ChatGPT Plan rows, refreshes plan catalog via /v2/auth/chatgpt-plan, and filters large groups", async () => {
    const many = Array.from({ length: 13 }, (_, idx) => ({
      id: `relay/m-${idx + 1}`,
      name: `relay · m-${idx + 1}`,
      provider: "openai_chat",
      provider_name: "relay",
      base_url: "https://relay.example/v1",
      model: idx === 12 ? "special-needle-model" : `m-${idx + 1}`,
      has_api_key: true,
    }));
    const catalogPayload = () =>
      response({
        providers: [
          {
            name: "relay",
            kind: "openai_chat",
            base_url: "https://relay.example/v1",
            has_credential: true,
            is_local: false,
            models: many.map((m) => m.model),
          },
        ],
        presets: [],
        default_provider: "chatgpt_plan",
        default_model: "chatgpt_plan/gpt-6.2-sol",
        reviewer_model: "",
      });
    await openWith({
      ...TAB_READS,
      "/v2/providers": catalogPayload,
      "/v2/auth/chatgpt-plan": () =>
        response({
          state: "connected",
          available: true,
          models: [{ slug: "gpt-6.2-sol", display_name: "GPT-6.2 Sol" }],
        }),
    });
    const groups = tagged(renderAll(), "data-profile-group");
    expect(groups).toHaveLength(2);
    const planGroup = groups.find((g) =>
      String(g.props?.["data-profile-group"] || "").startsWith("chatgpt_plan\n"),
    )!;
    expect(planGroup).toBeTruthy();
    expect(content(planGroup)).not.toContain("common.edit");
    expect(findNode(planGroup, (n) => n.props?.class === "icon-ghost")).toBeNull();

    const refreshBtn = findNode(planGroup, (n) => n.type === "button" && content(n) === "Refresh plan models")!;
    await (refreshBtn.props!.onClick as () => Promise<void>)();
    expect(
      mocks.fetch.mock.calls.some(([url]) => url === "/v2/auth/chatgpt-plan?refresh=1"),
    ).toBe(true);

    hookState.length = 0;
    hookCursor = 0;
    const manyGroup = {
      key: "openai_chat\nhttps://relay.example/v1",
      provider: "openai_chat",
      endpoint: "https://relay.example/v1",
      host: "relay.example",
      label: "relay",
      labelSource: "vendor" as const,
      profiles: many,
    };
    const renderManyGroup = () => {
      hookCursor = 0;
      return expandTree(
        ProfileGroup({
          group: manyGroup,
          activeId: "",
          protocols: [{ value: "openai_chat", label: "OpenAI Compat" }],
          onEdit: () => undefined,
        }),
      ) as Node;
    };
    const initialGroup = renderManyGroup();
    const filterInput = findNode(
      initialGroup,
      (n) => n.type === "input" && String(n.props?.class || "").includes("prof-group-filter"),
    )!;
    expect(filterInput).toBeTruthy();
    (filterInput.props!.onInput as (e: { currentTarget: { value: string } }) => void)({
      currentTarget: { value: "special-needle" },
    });
    const filteredRelay = renderManyGroup();
    expect(content(filteredRelay)).toContain("special-needle-model");
    expect(content(filteredRelay)).not.toContain("relay · m-2");
  });

  it("deletes a whole provider group via two-step confirm calling DELETE /v2/credentials and PATCH /v2/settings", async () => {
    mocks.fetch.mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/v2/settings" && (!init?.method || init.method === "GET")) {
        return Promise.resolve(
          response({
            settings: {
              providers: {
                commandcode: {
                  kind: "openai_chat",
                  base_url: "https://api.commandcode.ai/provider/v1",
                  credential_name: "commandcode_key",
                  models: ["m1", "m2"],
                },
              },
            },
          }),
        );
      }
      return Promise.resolve(response({ ok: true, settings: {}, providers: [], presets: [], deleted: true }));
    });
    hookState.length = 0;
    hookCursor = 0;
    const deleted: string[][] = [];
    const group = {
      key: "openai_chat\nhttps://api.commandcode.ai/provider/v1",
      provider: "openai_chat",
      endpoint: "https://api.commandcode.ai/provider/v1",
      host: "api.commandcode.ai",
      label: "CommandCode",
      labelSource: "vendor" as const,
      profiles: [
        { id: "commandcode/m1", provider_name: "commandcode", name: "CommandCode · m1", provider: "openai_chat", base_url: "https://api.commandcode.ai/provider/v1" },
        { id: "commandcode/m2", provider_name: "commandcode", name: "CommandCode · m2", provider: "openai_chat", base_url: "https://api.commandcode.ai/provider/v1" },
      ],
    };
    const renderGroup = () => {
      hookCursor = 0;
      return expandTree(
        ProfileGroup({
          group,
          activeId: "",
          protocols: [{ value: "openai_chat", label: "OpenAI Compat" }],
          onEdit: () => undefined,
          onGroupDeleted: (ids) => deleted.push(ids),
        }),
      ) as Node;
    };
    const trigger = findNode(
      renderGroup(),
      (n) => n.type === "button" && n.props?.["data-delete-group-trigger"] === "true",
    )!;
    expect(trigger).toBeTruthy();
    (trigger.props!.onClick as () => void)();
    const confirm = findNode(
      renderGroup(),
      (n) => n.type === "button" && n.props?.["data-delete-group-confirm"] === "true",
    )!;
    expect(confirm).toBeTruthy();
    await (confirm.props!.onClick as () => Promise<void>)();
    expect(
      mocks.fetch.mock.calls.some(
        ([url, init]) => url === "/v2/credentials/commandcode_key" && (init as RequestInit)?.method === "DELETE",
      ),
    ).toBe(true);
    const patchCall = mocks.fetch.mock.calls.find(
      ([url, init]) => url === "/v2/settings" && (init as RequestInit)?.method === "PATCH",
    );
    expect(patchCall).toBeTruthy();
    expect(JSON.parse(String((patchCall![1] as RequestInit).body))).toEqual({ providers: {} });
    expect(deleted).toEqual([["commandcode/m1", "commandcode/m2"]]);
  });

  it("syncs OpenCode Go subscription models via /osd/models/opencode/sync and clears the key input immediately", async () => {
    mocks.fetch.mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/osd/models/opencode/sync" && init?.method === "POST") {
        return Promise.resolve(
          response({ ok: true, plan: "go", created_count: 27, updated_count: 0, skipped_count: 0 }),
        );
      }
      return Promise.resolve(response({ providers: [], presets: [] }));
    });
    hookState.length = 0;
    hookCursor = 0;
    const renderCard = () => {
      hookCursor = 0;
      return expandTree(OpenCodeSubscriptionCard({ profiles: [] })) as Node;
    };
    const keyInput = findNode(
      renderCard(),
      (n) => n.type === "input" && n.props?.type === "password",
    )!;
    const keyRef = getRef(keyInput)!;
    keyRef.current = { value: "oc-go-test-key" };
    const syncBtn = findNode(
      renderCard(),
      (n) => n.type === "button" && n.props?.["data-opencode-sync-btn"] === "true",
    )!;
    await (syncBtn.props!.onClick as () => Promise<void>)();
    expect(keyRef.current?.value).toBe("");
    const call = mocks.fetch.mock.calls.find(
      ([url, init]) =>
        url === "/osd/models/opencode/sync" && (init as RequestInit)?.method === "POST",
    );
    expect(call).toBeTruthy();
    expect(JSON.parse(String((call![1] as RequestInit).body))).toEqual({
      plan: "go",
      include_free: false,
      api_key: "oc-go-test-key",
    });
  });
});
