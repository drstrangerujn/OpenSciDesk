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

type Node = { type?: unknown; props?: Record<string, unknown> & { children?: unknown } };
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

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

const LIVE = {
  provider: "chatgpt",
  model: "research-model",
  base_url: "https://gateway.example.test/v1",
  has_api_key: true,
};

async function open(routes: Record<string, () => Response>): Promise<Node> {
  mocks.fetch.mockImplementation((url: string) => {
    const route = Object.keys(routes).find((path) => url === "/api/v1" + path);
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
      "/model-profiles": () => response({ profiles: [], active_id: "", protocols: ["chatgpt"] }),
      "/config/llm": () => response(LIVE),
    });
    const text = content(tree);
    expect(text).toContain("research-model");
    expect(text).not.toContain("cust.models.empty2");
    const row = tagged(tree, "data-live-model")[0];
    expect(row).toBeTruthy();
    expect(content(row)).toContain("cust.models.hasKey");
    // The key itself is never in the payload, so it cannot be in the row; the
    // row says where the configuration comes from instead.
    expect(content(row)).toMatch(/environment/i);
  });

  it("shows a model id shaped like a credential prefix as itself, not [redacted]", async () => {
    // `ark-code-latest` is the Ark router's default id; the generic credential
    // regex (`ark-` + 8 chars) turned the row's title into "[redacted]".
    const tree = await open({
      "/model-profiles": () => response({ profiles: [], active_id: "", protocols: ["chatgpt"] }),
      "/config/llm": () => response({ ...LIVE, model: "ark-code-latest" }),
    });
    const row = content(tagged(tree, "data-live-model")[0]);
    expect(row).toContain("ark-code-latest");
    expect(row).not.toContain("[redacted]");
  });

  it("still redacts a real key that ended up in the live row", async () => {
    const pasted = "sk-proj-fake-Q3vT9wXk2LmN8pRz4YbC7dFh1JsA6uEo";
    const tree = await open({
      "/model-profiles": () => response({ profiles: [], active_id: "", protocols: ["chatgpt"] }),
      "/config/llm": () =>
        response({ ...LIVE, model: pasted, base_url: "https://proxy.example/v1?key=s3cr3tv4lu3" }),
    });
    const row = content(tagged(tree, "data-live-model")[0]);
    expect(row).not.toContain("Q3vT9wXk2LmN8pRz4YbC7dFh1JsA6uEo");
    expect(row).not.toContain("s3cr3tv4lu3");
    expect(row).toContain("[redacted]");
  });

  it("redacts an Ark key that ended up in the live row", async () => {
    const pasted = ["ark-fake", "3f2a9c1e", "7b4d", "4e8a", "9c2f", "1a2b3c4d5e6f", "ab12c"].join("-");
    const tree = await open({
      "/model-profiles": () => response({ profiles: [], active_id: "", protocols: ["chatgpt"] }),
      "/config/llm": () => response({ ...LIVE, model: pasted }),
    });
    const row = content(tagged(tree, "data-live-model")[0]);
    expect(row).not.toContain("3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f");
    expect(row).toContain("[redacted]");
  });

  it("keeps the empty state when nothing is configured anywhere", async () => {
    const tree = await open({
      "/model-profiles": () => response({ profiles: [], active_id: "", protocols: ["chatgpt"] }),
      "/config/llm": () => response({ ...LIVE, has_api_key: false }),
    });
    expect(tagged(tree, "data-live-model")).toHaveLength(0);
    expect(content(tree)).toContain("cust.models.empty2");
  });

  it("does not add a second active row when a saved profile is active", async () => {
    const tree = await open({
      "/model-profiles": () =>
        response({
          profiles: [{ id: "mp-1", name: "Primary", provider: "chatgpt", model: "research-model", has_api_key: true }],
          active_id: "mp-1",
          protocols: ["chatgpt"],
        }),
      "/config/llm": () => response(LIVE),
    });
    expect(tagged(tree, "data-live-model")).toHaveLength(0);
  });

  it("still lists profiles when the live configuration cannot be read", async () => {
    const tree = await open({
      "/model-profiles": () =>
        response({
          profiles: [{ id: "mp-1", name: "Saved", provider: "chatgpt", model: "m", has_api_key: true }],
          active_id: "",
          protocols: ["chatgpt"],
        }),
    });
    expect(tagged(tree, "data-live-model")).toHaveLength(0);
    expect(content(tree)).not.toContain("versions.load.err");
  });
});

describe("local endpoint add", () => {
  it("adds a local model once however often Add is pressed while the write is in flight", async () => {
    let finish!: (value: Response) => void;
    mocks.fetch.mockImplementation((_url: string, init?: RequestInit) =>
      init?.method === "POST"
        ? new Promise<Response>((resolve) => (finish = resolve))
        : Promise.resolve(response({})),
    );
    const posts = () => mocks.fetch.mock.calls.filter(([, init]) => (init as RequestInit)?.method === "POST");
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
    expect(posts()).toHaveLength(1);
    expect(JSON.parse(String((posts()[0]![1] as RequestInit).body)).provider).toBe("ollama");

    finish(response({ id: "mp-local" }));
    await vi.waitFor(() => expect(add().props!.disabled).toBe(false));
    expect(posts()).toHaveLength(1);
  });
});

describe("composer model list after a profile change", () => {
  // `#model-select` renders from what GET /models answered at the last read.
  const modelReads = () =>
    mocks.fetch.mock.calls.filter(([url, init]) => url === "/api/v1/models" && !(init as RequestInit)?.method)
      .length;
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

  it("re-reads the list after a profile is added", async () => {
    await open({
      "/model-profiles": () => response({ profiles: [], active_id: "", protocols: ["chatgpt"] }),
      "/config/llm": () => response(LIVE),
    });
    const name = find(render(), (node) => node.type === "input" && node.props?.placeholder === "cust.models.namePlaceholder")!;
    (name.props!.onInput as (e: unknown) => void)({ target: { value: "Second" } });
    const add = find(render(), (node) => node.type === "button" && node.props?.class === "solid-btn")!;
    await (add.props!.onClick as () => Promise<void>)();
    expect(mocks.fetch.mock.calls.some(([url, init]) => url === "/api/v1/model-profiles" && (init as RequestInit)?.method === "POST")).toBe(true);
    expect(modelReads()).toBe(1);
  });

  it("re-reads the list after a profile that is not active is deleted", async () => {
    mocks.fetch.mockImplementation(() => Promise.resolve(response({})));
    const props = { p: { id: "mp-2", name: "Other" }, activeId: "mp-1", protocols: [], onEdit: () => {} };
    const renderRow = (): Node => {
      hookCursor = 0;
      return expandTree(ProfileRow(props)) as Node;
    };
    // First press arms the inline question; the confirm press deletes.
    const trigger = find(renderRow(), (node) => node.props?.class === "icon-ghost")!;
    (trigger.props!.onClick as () => void)();
    const confirm = find(renderRow(), (node) => node.props?.class === "outline-btn small danger")!;
    (confirm.props!.onClick as () => void)();
    await vi.waitFor(() =>
      expect(
        mocks.fetch.mock.calls.some(
          ([url, init]) =>
            url === "/api/v1/model-profiles/mp-2" && (init as RequestInit)?.method === "DELETE",
        ),
      ).toBe(true),
    );
    await vi.waitFor(() => expect(modelReads()).toBe(1));
    expect(mocks.fetch.mock.calls[0]).toEqual(["/api/v1/model-profiles/mp-2", expect.objectContaining({ method: "DELETE" })]);
  });

  it("re-reads the list after a local model is added", async () => {
    mocks.fetch.mockImplementation(() => Promise.resolve(response({ id: "mp-local" })));
    hookCursor = 0;
    const row = LocalEndpointRow({
      endpoint: { label: "Ollama", provider: "ollama", base_url: "http://127.0.0.1:11434/v1", models: ["llama3"], default_model: "llama3" },
      profiles: [],
    }) as Node;
    const add = (row.props!.children as Node[]).find((node) => node?.type === "button")!;
    await (add.props!.onClick as () => Promise<void>)();
    expect(modelReads()).toBe(1);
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
      if (url === "/api/v1/model-profiles/mp-1/probe" && init?.method === "POST") {
        return Promise.resolve(
          response({
            reachable: true,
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
      if (url === "/api/v1/model-profiles/mp-1/probe" && init?.method === "POST") {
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

function typeInto(tree: unknown, placeholder: string, value: string): void {
  (byPlaceholder(tree, placeholder).props!.onInput as (e: unknown) => void)({
    target: { value },
  });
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
  "/model-profiles": () =>
    response({ profiles: [], active_id: "", protocols: ["chatgpt"] }),
  "/config/llm": () => response(LIVE),
};

describe("endpoint model panel: fetch, check, save once", () => {
  it("saves every checked model in one batch request sharing the endpoint and key", async () => {
    await openWith({
      ...TAB_READS,
      "/model-profiles/discover": () =>
        response({ models: ["m-a", "m-b", "m-c"], default_model: "m-a", count: 3 }),
      "/model-profiles/batch": () =>
        response({ created: [], created_count: 3, skipped: [], skipped_count: 0 }),
    });
    let tree = render();
    typeInto(tree, "cust.models.baseUrlPlaceholder", "https://relay.example/v1");
    typeInto(tree, "API Key", "sk-panel-0000000001");
    const fetchBtn = byText(renderAll(), "Fetch all models from endpoint")!;
    await (fetchBtn.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));
    const list = tagged(renderAll(), "data-endpoint-models")[0]!;
    // The endpoint's real list arrives checked: saving the whole list is one
    // click, and unchecking is the per-model edit. Four checked inputs: the
    // select-all header plus the three models.
    expect(countChecked(list)).toBe(4);

    const save = byText(renderAll(), "cust.models.addBtn")!;
    await (save.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() =>
      expect(
        mocks.fetch.mock.calls.some(
          ([url, init]) =>
            url === "/api/v1/model-profiles/batch" && (init as RequestInit)?.method === "POST",
        ),
      ).toBe(true),
    );
    const batch = mocks.fetch.mock.calls.find(
      ([url, init]) =>
        url === "/api/v1/model-profiles/batch" && (init as RequestInit)?.method === "POST",
    )!;
    const body = JSON.parse(String((batch[1] as RequestInit).body));
    expect(body).toEqual({
      provider: "chatgpt",
      base_url: "https://relay.example/v1",
      api_key: "sk-panel-0000000001",
      models: ["m-a", "m-b", "m-c"],
    });
    // The composer list is refreshed so the new profiles are selectable.
    expect(mocks.fetch.mock.calls.some(([url]) => url === "/api/v1/models")).toBe(true);
    tree = render();
  });

  it("reports models skipped as already configured instead of saving them twice", async () => {
    const hints: string[] = [];
    vi.stubGlobal("window", { hint: (message: string) => hints.push(message) });
    try {
      await openWith({
        ...TAB_READS,
        "/model-profiles/discover": () => response({ models: ["m-a", "m-b"], count: 2 }),
        "/model-profiles/batch": () =>
          response({
            created: [],
            created_count: 1,
            skipped: [{ model: "m-b", profile_id: "mp-9", reason: "already_configured" }],
            skipped_count: 1,
          }),
      });
      typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://relay.example/v1");
      const fetchBtn = byText(renderAll(), "Fetch all models from endpoint")!;
      await (fetchBtn.props!.onClick as () => Promise<void>)();
      await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));
      const save = byText(renderAll(), "cust.models.addBtn")!;
      await (save.props!.onClick as () => Promise<void>)();
      await vi.waitFor(() => expect(hints.length).toBeGreaterThan(0));
      expect(hints.some((message) => /skip/i.test(message) && message.includes("1"))).toBe(true);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("names the endpoint a fetch failure belongs to and retries clean", async () => {
    let fail = true;
    await openWith({
      ...TAB_READS,
      "/model-profiles/discover": () =>
        fail
          ? response({ error: "the endpoint rejected the API key" }, 502)
          : response({ models: ["m-a"], count: 1 }),
    });
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://relay.example/v1");
    const fetch = () => byText(renderAll(), "Fetch all models from endpoint")!;
    await (fetch().props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(content(renderAll())).toContain("relay.example"));
    const errText = content(renderAll());
    expect(errText).toContain("the endpoint rejected the API key");
    // A third-party relay's failure must not read as OpenAI's.
    expect(errText).not.toMatch(/api\.openai\.com/);
    expect(fetch().props!.disabled).toBeFalsy();

    fail = false;
    await (fetch().props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));
  });

  it("keeps manual entry usable when the endpoint returns no models", async () => {
    await openWith({
      ...TAB_READS,
      "/model-profiles/discover": () => response({ models: [], count: 0 }),
    });
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://relay.example/v1");
    const fetchBtn = byText(renderAll(), "Fetch all models from endpoint")!;
    await (fetchBtn.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(content(renderAll())).toContain("No models returned"));
    expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(0);
    // The single-create path still stands for the manually typed model.
    expect(byText(renderAll(), "cust.models.addBtn")).toBeTruthy();
  });

  it("flags a list the endpoint truncated instead of calling it full", async () => {
    await openWith({
      ...TAB_READS,
      "/model-profiles/discover": () =>
        response({
          models: ["m-a", "m-b"],
          count: 2,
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
    // The checkbox list still renders what was read, and stays saveable.
    expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1);
    expect(byText(renderAll(), "cust.models.addBtn")).toBeTruthy();
  });

  it("keeps hidden selections while filtering and names the filtered scope", async () => {
    await openWith({
      ...TAB_READS,
      "/model-profiles/discover": () =>
        response({ models: ["m-a", "m-b", "m-c"], count: 3 }),
      "/model-profiles/batch": () =>
        response({ created: [], created_count: 3, skipped: [], skipped_count: 0 }),
    });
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
    // inputs[0] is the select-all header; the three models follow in order.
    (checkboxes(tagged(renderAll(), "data-endpoint-models")[0]!)[1]!.props!.onChange as (e: unknown) => void)({ target: { checked: false } });

    // Filtering shows only the match; the other choices are untouched.
    const search = byPlaceholder(renderAll(), "Filter by model ID…")!;
    (search.props!.onInput as (e: unknown) => void)({ target: { value: "m-b" } });
    let list = tagged(renderAll(), "data-endpoint-models")[0]!;
    expect(checkboxes(list)).toHaveLength(2);
    expect(countChecked(list)).toBe(1);

    // Clearing the filter brings the hidden models back with their state.
    (search.props!.onInput as (e: unknown) => void)({ target: { value: "" } });
    list = tagged(renderAll(), "data-endpoint-models")[0]!;
    expect(checkboxes(list)).toHaveLength(4);
    expect(countChecked(list)).toBe(2);

    // The filtered scope is its own named action; "select all" stays global.
    (search.props!.onInput as (e: unknown) => void)({ target: { value: "m-a" } });
    list = tagged(renderAll(), "data-endpoint-models")[0]!;
    const selectShown = byText(list, "Select the 1 shown")!;
    await (selectShown.props!.onClick as () => Promise<void>)();
    list = tagged(renderAll(), "data-endpoint-models")[0]!;
    // The filtered list renders only the match: header + m-a, both checked
    // now. The two hidden selections are proven by what the save sends.
    expect(countChecked(list)).toBe(2);

    const save = byText(renderAll(), "cust.models.addBtn")!;
    await (save.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() =>
      expect(
        mocks.fetch.mock.calls.some(
          ([url, init]) =>
            url === "/api/v1/model-profiles/batch" && (init as RequestInit)?.method === "POST",
        ),
      ).toBe(true),
    );
    const batch = mocks.fetch.mock.calls.find(
      ([url, init]) =>
        url === "/api/v1/model-profiles/batch" && (init as RequestInit)?.method === "POST",
    )!;
    // Selection order follows the clicks (uncheck, filter, re-select), not
    // the listing; the set is what the batch saves.
    expect(JSON.parse(String((batch[1] as RequestInit).body)).models.sort()).toEqual([
      "m-a",
      "m-b",
      "m-c",
    ]);
  });

  it("says when the filter matches nothing", async () => {
    await openWith({
      ...TAB_READS,
      "/model-profiles/discover": () => response({ models: ["m-a"], count: 1 }),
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
      "/model-profiles/discover": () => response({ models: ["m-a", "m-b"], count: 2 }),
    });
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://relay.example/v1");
    const fetchBtn = byText(renderAll(), "Fetch all models from endpoint")!;
    await (fetchBtn.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));
    // Uncheck everything via the select-all header, then type a model by hand.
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
          ([url, init]) =>
            url === "/api/v1/model-profiles" && (init as RequestInit)?.method === "POST",
        ),
      ).toBe(true),
    );
    const single = mocks.fetch.mock.calls.find(
      ([url, init]) =>
        url === "/api/v1/model-profiles" && (init as RequestInit)?.method === "POST",
    )!;
    expect(JSON.parse(String((single[1] as RequestInit).body)).model).toBe("m-solo");
    expect(
      mocks.fetch.mock.calls.some(([url]) => url === "/api/v1/model-profiles/batch"),
    ).toBe(false);
  });

  it("clears fetched models, filter query, and warnings when opening Add provider or completing a batch save", async () => {
    await openWith({
      ...TAB_READS,
      "/model-profiles/discover": () =>
        response({ models: ["cmd-a", "cmd-b"], count: 2, truncated: true, truncation_reason: "page_budget" }),
      "/model-profiles/batch": () =>
        response({ created: [], created_count: 2, skipped: [], skipped_count: 0 }),
    });
    typeInto(renderAll(), "cust.models.namePlaceholder", "Relay Provider");
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://api.example.test/provider/v1");
    typeInto(renderAll(), "API Key", "sk-cmd-0000000001");
    const fetchBtn = byText(renderAll(), "Fetch all models from endpoint")!;
    await (fetchBtn.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));
    expect(tagged(renderAll(), "data-discovery-truncated")).toHaveLength(1);
    (byPlaceholder(renderAll(), "Filter by model ID…").props!.onInput as (e: unknown) => void)({
      target: { value: "cmd-a" },
    });

    // Opening a brand-new provider form discards the prior provider's fetched list.
    const addBtn = byText(renderAll(), "+ Add provider / models")!;
    (addBtn.props!.onClick as () => void)();
    let nextTree = renderAll();
    expect(tagged(nextTree, "data-endpoint-models")).toHaveLength(0);
    expect(tagged(nextTree, "data-discovery-truncated")).toHaveLength(0);
    expect(byPlaceholder(nextTree, "cust.models.namePlaceholder").props!.value).toBe("");
    expect(byPlaceholder(nextTree, "cust.models.baseUrlPlaceholder").props!.value).toBe("");
    expect(byPlaceholder(nextTree, "API Key").props!.value).toBe("");

    // Re-fetch and save in batch; closing/resetting also leaves the next form clean.
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://api.example.test/provider/v1");
    await (byText(renderAll(), "Fetch all models from endpoint")!.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));
    await (byText(renderAll(), "cust.models.addBtn")!.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-profile-form")[0]!.props!.open).toBe(false));
    nextTree = renderAll();
    expect(tagged(nextTree, "data-endpoint-models")).toHaveLength(0);
  });

  it("clears fetched models and stale sync profile_id when editing Base URL or Protocol", async () => {
    const relayProviderProfiles = () =>
      response({
        profiles: [
          {
            id: "mp-cc-1",
            name: "Relay Provider",
            provider: "chatgpt",
            base_url: "https://api.example.test/provider/v1",
            model: "z-ai/glm-5.3-flash",
            has_api_key: true,
          },
        ],
        active_id: "mp-cc-1",
        protocols: ["chatgpt", "claude"],
      });
    await openWith({
      ...TAB_READS,
      "/model-profiles": relayProviderProfiles,
      "/model-profiles/discover": () => response({ models: ["z-ai/glm-5.3-flash", "claude-sonnet-5-5"], count: 2 }),
    });
    const group = tagged(renderAll(), "data-profile-group")[0]!;
    const syncBtn = findNode(group, (n) => n.type === "button" && content(n).includes("Sync / add models"))!;
    (syncBtn.props!.onClick as () => void)();
    await (byText(renderAll(), "Fetch all models from endpoint")!.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));

    // Editing Base URL immediately clears old models and drops synced profile_id reuse.
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://new-api.example/v1");
    let updated = renderAll();
    expect(tagged(updated, "data-endpoint-models")).toHaveLength(0);
    expect(content(tagged(updated, "data-profile-form")[0]!)).not.toContain("Leave blank when syncing");

    // Re-fetch under the new URL, confirm no stale profile_id was sent, then switch protocol.
    await (byText(renderAll(), "Fetch all models from endpoint")!.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));
    const discoverCalls = mocks.fetch.mock.calls.filter(
      ([url, init]) => url === "/api/v1/model-profiles/discover" && (init as RequestInit)?.method === "POST",
    );
    const secondBody = JSON.parse(String((discoverCalls[1]![1] as RequestInit).body));
    expect(secondBody.base_url).toBe("https://new-api.example/v1");
    expect(secondBody.profile_id).toBeUndefined();

    const protocolSelect = findNode(
      tagged(renderAll(), "data-profile-form")[0]!,
      (n) => n.type === "select" && n.props?.value === "chatgpt",
    )!;
    (protocolSelect.props!.onChange as (e: unknown) => void)({ target: { value: "claude" } });
    updated = renderAll();
    expect(tagged(updated, "data-endpoint-models")).toHaveLength(0);
  });

  it("ignores an in-flight discovery response after resetting or changing Base URL", async () => {
    let resolveSlow!: (value: Response) => void;
    await openWith(TAB_READS);
    mocks.fetch.mockImplementation((url: string, init?: RequestInit) =>
      url === "/api/v1/model-profiles/discover" && init?.method === "POST"
        ? new Promise<Response>((resolve) => (resolveSlow = resolve))
        : Promise.resolve(response({})),
    );
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://slow.example/v1");
    const pending = (byText(renderAll(), "Fetch all models from endpoint")!.props!.onClick as () => Promise<void>)();
    // Change Base URL and render before the old request finishes.
    typeInto(renderAll(), "cust.models.baseUrlPlaceholder", "https://fresh.example/v1");
    renderAll();

    resolveSlow(response({ models: ["stale-model"], count: 1 }));
    await pending;
    const after = renderAll();
    expect(tagged(after, "data-endpoint-models")).toHaveLength(0);
    expect(content(after)).not.toContain("stale-model");
  });
});

describe("configured list groups", () => {
  const profilesPayload = () =>
    response({
      profiles: [
        { id: "mp-1", name: "A", provider: "chatgpt", base_url: "https://relay.example/v1", model: "m-a", has_api_key: true },
        { id: "mp-2", name: "B", provider: "chatgpt", base_url: "https://relay.example/v1", model: "m-b", has_api_key: true },
        { id: "mp-3", name: "C", provider: "chatgpt", base_url: "https://api.vendor.example/v1", model: "m-a", has_api_key: true },
      ],
      active_id: "mp-1",
      protocols: ["chatgpt"],
    });

  it("collapses to the provider name alone; details live inside", async () => {
    await openWith({ ...TAB_READS, "/model-profiles": profilesPayload });
    const groups = tagged(renderAll(), "data-profile-group");
    expect(groups).toHaveLength(2);
    // The collapsed header shows the group's primary name and model count;
    // the full endpoint address and active flag live inside the group.
    const primaryNames = groups.map((group) =>
      content(findNode((group.props!.children as Node[])[0]!, (n) => n.props?.class === "nm")),
    );
    expect(primaryNames[0]).toBe("relay.example");
    expect(primaryNames[1]).toBe("C");
    const counts = groups.map((group) =>
      content(findNode((group.props!.children as Node[])[0]!, (n) => n.props?.class === "prof-group-count")),
    );
    expect(counts[0]).toBe("2 models");
    expect(content((groups[0]!.props!.children as Node[])[0]!)).not.toContain("https://relay.example/v1");
    expect(groups.every((group) => !group.props!.open)).toBe(true);
    // The endpoint address, the count and the active flag are inside the
    // group, shown when it is opened.
    const meta = tagged(groups[0]!, "data-group-meta")[0]!;
    const metaText = content(meta);
    expect(metaText).toContain("https://relay.example/v1");
    expect(metaText).toContain("cust.models.activePill");
    expect(content(tagged(groups[1]!, "data-group-meta")[0]!)).toContain("https://api.vendor.example/v1");
    // A third-party OpenAI-compatible endpoint is named by its host, never by
    // the OpenAI brand.
    expect(primaryNames[1]).not.toMatch(/openai/i);
    expect(content((groups[1]!.props!.children as Node[])[0]!)).not.toMatch(/openai/i);
    // Rows stay mounted inside the collapsed group.
    expect(content(groups[0]!)).toContain("m-a");
  });

  it("names a batch-saved group by the vendor name from the form", async () => {
    const named = () =>
      response({
        profiles: [
          { id: "mp-1", name: "acme-relay · m-a", provider: "chatgpt", base_url: "https://relay.example/v1", model: "m-a", has_api_key: true },
          { id: "mp-2", name: "acme-relay · m-b", provider: "chatgpt", base_url: "https://relay.example/v1", model: "m-b", has_api_key: true },
        ],
        active_id: "",
        protocols: ["chatgpt"],
      });
    await openWith({ ...TAB_READS, "/model-profiles": named });
    const groups = tagged(renderAll(), "data-profile-group");
    const summaryNm = content(
      findNode((groups[0]!.props!.children as Node[])[0]!, (n) => n.props?.class === "nm"),
    );
    expect(summaryNm).toBe("acme-relay");
  });

  it("keeps edit and delete reachable inside a group and wraps row actions in .prof-row-actions", async () => {
    await openWith({ ...TAB_READS, "/model-profiles": profilesPayload });
    const group = tagged(renderAll(), "data-profile-group")[0]!;
    const actionBars = tagged(group, "class").filter((n) => n.props?.class === "prof-row-actions");
    expect(actionBars).toHaveLength(2);
    expect(content(actionBars[0]!)).toContain("common.edit");
    const labels: string[] = [];
    (function walk(n: unknown) {
      if (Array.isArray(n)) return n.forEach(walk);
      if (!n || typeof n !== "object") return;
      const row = n as Node;
      if (row.type === "button") labels.push(content(row));
      walk(row.props?.children);
    })(group);
    expect(labels).toContain("common.edit");
    // First press arms the inline question inside this group's row.
    const trigger = findNode(group, (n) => n.type === "button" && n.props?.class === "icon-ghost")!;
    (trigger.props!.onClick as () => void)();
    const armed = tagged(renderAll(), "data-profile-group")[0]!;
    const confirm = findNode(armed, (n) => n.props?.class === "outline-btn small danger")!;
    await (confirm.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() =>
      expect(
        mocks.fetch.mock.calls.some(
          ([url, init]) =>
            url === "/api/v1/model-profiles/mp-1" &&
            (init as RequestInit)?.method === "DELETE",
        ),
      ).toBe(true),
    );
  });

  it("syncs models for a saved provider group reusing its stored key via profile_id", async () => {
    await openWith({
      ...TAB_READS,
      "/model-profiles": profilesPayload,
      "/model-profiles/discover": () => response({ models: ["m-a", "m-b", "m-d"], count: 3 }),
      "/model-profiles/batch": () =>
        response({ created: [{ id: "mp-4" }], created_count: 1, skipped: [], skipped_count: 2 }),
    });
    const group = tagged(renderAll(), "data-profile-group")[0]!;
    const syncBtn = findNode(group, (n) => n.type === "button" && content(n).includes("Sync / add models"))!;
    await (syncBtn.props!.onClick as () => Promise<void>)();

    const form = tagged(renderAll(), "data-profile-form")[0]!;
    expect(form.props!.open).toBe(true);
    const fetchBtn = byText(renderAll(), "Fetch all models from endpoint")!;
    await (fetchBtn.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() => expect(tagged(renderAll(), "data-endpoint-models")).toHaveLength(1));

    const discoverCall = mocks.fetch.mock.calls.find(
      ([url, init]) => url === "/api/v1/model-profiles/discover" && (init as RequestInit)?.method === "POST",
    )!;
    const discoverBody = JSON.parse(String((discoverCall[1] as RequestInit).body));
    expect(discoverBody.profile_id).toBe("mp-1");
    expect(discoverBody.api_key).toBe("");

    const save = byText(renderAll(), "cust.models.addBtn")!;
    await (save.props!.onClick as () => Promise<void>)();
    await vi.waitFor(() =>
      expect(
        mocks.fetch.mock.calls.some(
          ([url, init]) => url === "/api/v1/model-profiles/batch" && (init as RequestInit)?.method === "POST",
        ),
      ).toBe(true),
    );
    const batchCall = mocks.fetch.mock.calls.find(
      ([url, init]) => url === "/api/v1/model-profiles/batch" && (init as RequestInit)?.method === "POST",
    )!;
    const batchBody = JSON.parse(String((batchCall[1] as RequestInit).body));
    expect(batchBody.profile_id).toBe("mp-1");
    expect(batchBody.api_key).toBeUndefined();
    expect(batchBody.models).toEqual(["m-a", "m-b", "m-d"]);
  });
});

describe("page layout: groups on the page, form in its own disclosure", () => {
  const profilesPayload = () =>
    response({
      profiles: [
        { id: "mp-1", name: "A", provider: "chatgpt", base_url: "https://relay.example/v1", model: "m-a", has_api_key: true },
      ],
      active_id: "",
      protocols: ["chatgpt"],
    });

  it("shows the configured groups directly in Simple mode, with no wrapping disclosure", async () => {
    await openWith({ ...TAB_READS, "/model-profiles": profilesPayload });
    const tree = renderAll(false);
    expect(tagged(tree, "data-profile-group")).toHaveLength(1);
    // The old second disclosure that hid everything is gone.
    expect(content(tree)).not.toContain("自定义 API 与模型配置档");
    // The add/edit form is its own collapsible, collapsed by default.
    const form = tagged(tree, "data-profile-form")[0]!;
    expect(form.props!["data-profile-form"]).toBe("add");
    expect(form.props!.open).toBeFalsy();
    expect(content((form.props!.children as Node[])[0]!)).toBe("cust.models.addHeading");
  });

  it("opens and targets the form when a row's edit is pressed", async () => {
    await openWith({ ...TAB_READS, "/model-profiles": profilesPayload });
    const group = tagged(renderAll(), "data-profile-group")[0]!;
    const editButton = findNode(group, (n) => n.type === "button" && content(n) === "common.edit")!;
    await (editButton.props!.onClick as () => Promise<void>)();
    const form = tagged(renderAll(), "data-profile-form")[0]!;
    expect(form.props!["data-profile-form"]).toBe("edit");
    expect(form.props!.open).toBe(true);
    // The form the edit opened is the one the summary names.
    expect(content((form.props!.children as Node[])[0]!)).toBe("cust.models.editHeading");
    // The fields were filled from the row (credential never read back).
    const keyInput = byPlaceholder(renderAll(), "cust.models.keyPlaceholderSet")!;
    expect(keyInput.props!.value).toBe("");
    // Saving nothing: cancel closes the form again.
    const cancel = byText(renderAll(), "cust.models.cancelEdit")!;
    await (cancel.props!.onClick as () => Promise<void>)();
    expect(tagged(renderAll(), "data-profile-form")[0]!.props!.open).toBe(false);
  });

  it("omits Edit/Delete on catalog-managed ChatGPT Plan rows, refreshes plan catalog, and filters large groups", async () => {
    const many = Array.from({ length: 13 }, (_, idx) => ({
      id: `mp-relay-${idx + 1}`,
      name: `relay · m-${idx + 1}`,
      provider: "chatgpt",
      base_url: "https://relay.example/v1",
      model: idx === 12 ? "special-needle-model" : `m-${idx + 1}`,
      has_api_key: true,
    }));
    const catalogPayload = () =>
      response({
        profiles: [
          {
            id: "chatgpt_plan:gpt-6.2-sol",
            name: "ChatGPT Plan · GPT-6.2 Sol",
            provider: "chatgpt_plan",
            base_url: "https://api.openai.com/v1",
            model: "gpt-6.2-sol",
            managed_by_plan: true,
            credential_source: "chatgpt_plan",
          },
          ...many,
        ],
        active_id: "chatgpt_plan:gpt-6.2-sol",
        protocols: ["chatgpt", "chatgpt_plan"],
      });
    await openWith({
      ...TAB_READS,
      "/model-profiles": catalogPayload,
      "/osd/models/chatgpt-plan": () => response({ ok: true, available: true }),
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
      mocks.fetch.mock.calls.some(([url]) => url === "/api/v1/osd/models/chatgpt-plan"),
    ).toBe(true);

    const relayGroup = groups.find(
      (g) => !String(g.props?.["data-profile-group"] || "").startsWith("chatgpt_plan\n"),
    )!;
    expect(relayGroup).toBeTruthy();

    // Test large-group filtering in its own hook tree so shrinking the list
    // does not shift `EndpointModelPanel`'s mock hook indices below.
    hookState.length = 0;
    hookCursor = 0;
    const manyGroup = {
      key: "chatgpt\nhttps://relay.example/v1",
      provider: "chatgpt",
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
          protocols: [{ value: "chatgpt", label: "OpenAI Compat" }],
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

  it("deletes a whole provider group via two-step confirm calling batch-delete", async () => {
    mocks.fetch.mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/api/v1/osd/models/profiles/batch-delete" && init?.method === "POST") {
        return Promise.resolve(response({ ok: true, deleted_count: 2, cleared_active: false }));
      }
      return Promise.resolve(response({}));
    });
    hookState.length = 0;
    hookCursor = 0;
    const deleted: string[][] = [];
    const group = {
      key: "chatgpt\nhttps://api.commandcode.ai/provider/v1",
      provider: "chatgpt",
      endpoint: "https://api.commandcode.ai/provider/v1",
      host: "api.commandcode.ai",
      label: "CommandCode",
      labelSource: "vendor" as const,
      profiles: [
        { id: "mp-1", name: "CommandCode · m1", provider: "chatgpt", base_url: "https://api.commandcode.ai/provider/v1" },
        { id: "mp-2", name: "CommandCode · m2", provider: "chatgpt", base_url: "https://api.commandcode.ai/provider/v1" },
      ],
    };
    const renderGroup = () => {
      hookCursor = 0;
      return expandTree(
        ProfileGroup({
          group,
          activeId: "",
          protocols: [{ value: "chatgpt", label: "OpenAI Compat" }],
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
    const call = mocks.fetch.mock.calls.find(
      ([url, init]) =>
        url === "/api/v1/osd/models/profiles/batch-delete" && (init as RequestInit)?.method === "POST",
    );
    expect(call).toBeTruthy();
    expect(JSON.parse(String((call![1] as RequestInit).body))).toEqual({
      profile_ids: ["mp-1", "mp-2"],
    });
    expect(deleted).toEqual([["mp-1", "mp-2"]]);
  });

  it("syncs OpenCode Go subscription models with a single API key", async () => {
    mocks.fetch.mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/api/v1/osd/models/opencode/sync" && init?.method === "POST") {
        return Promise.resolve(
          response({ ok: true, plan: "go", created_count: 27, updated_count: 0, skipped_count: 0 }),
        );
      }
      return Promise.resolve(response({}));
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
    (keyInput.props!.onInput as (e: { target: { value: string } }) => void)({
      target: { value: "oc-go-test-key" },
    });
    const syncBtn = findNode(
      renderCard(),
      (n) => n.type === "button" && n.props?.["data-opencode-sync-btn"] === "true",
    )!;
    await (syncBtn.props!.onClick as () => Promise<void>)();
    const call = mocks.fetch.mock.calls.find(
      ([url, init]) =>
        url === "/api/v1/osd/models/opencode/sync" && (init as RequestInit)?.method === "POST",
    );
    expect(call).toBeTruthy();
    expect(JSON.parse(String((call![1] as RequestInit).body))).toEqual({
      plan: "go",
      include_free: false,
      api_key: "oc-go-test-key",
    });
  });
});
