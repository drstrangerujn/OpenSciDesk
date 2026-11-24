import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { defaultModel, defaultModelName, models } from "../../stores/customize";
import { resetStoreFields } from "../../stores/signal-field";
import {
  chooseComposerModel,
  composerEffortForSend,
  composerEffortValue,
  composerSpeedCapability,
  composerSpeedForSend,
  composerSpeedValue,
  draftEffort,
  draftSpeed,
  formatEffortLabel,
  loadModels,
  loadSessionModelPin,
  modelT,
  composerChoiceMark,
  noteAdmittedModelBinding,
  noteAdmittedSpeed,
  resetSessionModelState,
  sessionEffort,
  sessionModelPin,
  sessionSpeed,
  setComposerEffort,
  setComposerSpeed,
} from "../../features/customize/models";
import { currentId } from "../../stores/session";
import { running } from "../../stores/stream";
import { t } from "../../i18n";
import {
  EffortSelect,
  ModelSelect,
  resetModelOptionsState,
  resetModelPickerState,
} from "./ModelSelect";

type Node = {
  type?: unknown;
  props?: Record<string, unknown> & { children?: unknown };
};

const fetchMock = vi.fn();
const response = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

function kids(value: unknown): unknown[] {
  return Array.isArray(value) ? value : value == null ? [] : [value];
}

function all(tree: Node | unknown, out: Node[] = []): Node[] {
  if (Array.isArray(tree)) {
    tree.forEach((child) => all(child, out));
    return out;
  }
  if (!tree || typeof tree !== "object") return out;
  const node = tree as Node;
  if (node.props) out.push(node);
  kids(node.props?.children).forEach((child) => all(child, out));
  return out;
}

function text(value: unknown): string {
  if (typeof value === "string" || typeof value === "number") return String(value);
  if (Array.isArray(value)) return value.map(text).join("");
  if (value && typeof value === "object") {
    return text((value as Node).props?.children);
  }
  return "";
}

function find(tree: Node | unknown, predicate: (node: Node) => boolean): Node | undefined {
  return all(tree).find(predicate);
}

function trigger(tree: Node = ModelSelect() as Node): Node {
  const node = find(tree, (candidate) => candidate.props?.id === "model-select");
  if (!node) throw new Error("no model picker trigger");
  return node;
}

function roleOptions(tree: Node): Node[] {
  return all(tree).filter(
    (node) => node.props?.role === "option" && node.props?.["data-model-id"] != null,
  );
}

/** Open the popover through its real trigger, as a user would. */
function openPicker(): Node {
  const root = ModelSelect() as Node;
  if (trigger(root).props?.["aria-expanded"] !== true) {
    (trigger(root).props?.onClick as () => void)();
  }
  return ModelSelect() as Node;
}

function choose(value: string): void {
  const tree = openPicker();
  const row = roleOptions(tree).find(
    (node) => node.props?.["data-model-id"] === value,
  );
  if (!row) throw new Error(`no picker row for ${value}`);
  (row.props?.onClick as () => void)();
}

function displayed(): string {
  return text(trigger().props?.children).trim();
}

beforeEach(() => {
  resetStoreFields();
  resetSessionModelState();
  resetModelPickerState();
  resetModelOptionsState();
  let savedDefault = "research-model";
  fetchMock.mockReset().mockImplementation((url: string, init?: RequestInit) => {
    if (url === "/api/v1/models") {
      return Promise.resolve(
        response({
          models: {
            default: [
              { id: "research-model", name: "research-model" },
              { id: "mp-claude", name: "Claude", model: "claude-sonnet-4-5" },
            ],
          },
          default_model_id: savedDefault,
        }),
      );
    }
    if (url === "/api/v1/models/default" && init?.method === "PUT") {
      savedDefault = String(JSON.parse(String(init.body)).model_id);
      return Promise.resolve(response({ default_model_id: savedDefault }));
    }
    return Promise.resolve(response({}, 404));
  });
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  vi.unstubAllGlobals();
  resetStoreFields();
  resetModelPickerState();
});

describe("#model-select picker", () => {
  it("renders the current model in a compact trigger, not a bare select", async () => {
    await loadModels();
    const root = ModelSelect() as Node;
    expect(root.type).toBe("div");
    expect(trigger(root).type).toBe("button");
    expect(trigger(root).props?.["aria-haspopup"]).toBe("listbox");
    expect(displayed()).toBe("research-model");
  });

  it("opens one searchable row per configured model", async () => {
    await loadModels();
    const tree = openPicker();
    expect(roleOptions(tree).map((node) => node.props?.["data-model-id"])).toEqual([
      "research-model",
      "mp-claude",
    ]);
    expect(find(tree, (node) => node.props?.role === "dialog")).toBeTruthy();
  });

  it("filters by name, model, provider or endpoint", async () => {
    fetchMock.mockImplementation((url: string) =>
      Promise.resolve(
        url === "/api/v1/models"
          ? response({
              models: {
                default: [
                  { id: "a", name: "Alpha", model: "gpt-5.1", provider: "chatgpt", base_url: "https://one.example/v1" },
                  { id: "b", name: "Beta", model: "claude-sonnet-4-5", provider: "claude", base_url: "https://two.example" },
                ],
              },
              default_model_id: "a",
            })
          : response({}, 404),
      ),
    );
    await loadModels();
    const tree = openPicker();
    const search = find(tree, (node) =>
      String(node.props?.class || "").includes("model-picker-search"),
    )!;
    (search.props?.onInput as (event: unknown) => void)({
      currentTarget: { value: "two.example" },
    });
    const refined = openPicker();
    expect(roleOptions(refined).map((node) => node.props?.["data-model-id"])).toEqual(["b"]);
  });

  it("says when no entry matches", async () => {
    await loadModels();
    const search = find(openPicker(), (node) =>
      String(node.props?.class || "").includes("model-picker-search"),
    )!;
    (search.props?.onInput as (event: unknown) => void)({
      currentTarget: { value: "no-such-model" },
    });
    const refined = openPicker();
    expect(roleOptions(refined)).toHaveLength(0);
    expect(
      find(refined, (node) => String(node.props?.class || "").includes("model-picker-empty")),
    ).toBeTruthy();
  });

  it("a single unavailable option before anything is configured", () => {
    expect(displayed()).toBe(t("models.none"));
    const tree = ModelSelect() as Node;
    expect(trigger(tree).props?.disabled).toBeFalsy();
    // Nothing to open: the trigger is inert rather than showing an empty popover.
    (trigger(tree).props?.onClick as () => void)();
    expect(trigger(ModelSelect() as Node).props?.["aria-expanded"]).toBe(false);
  });

  it("choosing an entry sets it as the server default and names it by model", async () => {
    await loadModels();
    choose("mp-claude");
    await vi.waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/v1/models/default",
        expect.objectContaining({ method: "PUT", body: JSON.stringify({ model_id: "mp-claude" }) }),
      ),
    );
    expect(defaultModel.value).toBe("mp-claude");
    expect(defaultModelName.value).toBe("claude-sonnet-4-5");
    expect(displayed()).toBe("Claude");
  });

  it("a refused choice puts the previous selection back", async () => {
    await loadModels();
    fetchMock.mockImplementation(() => Promise.resolve(response({ error: "no" }, 409)));
    choose("mp-claude");
    await vi.waitFor(() => expect(defaultModel.value).toBe("research-model"));
    expect(defaultModelName.value).toBe("research-model");
    expect((models.value as unknown[]).length).toBe(2);
  });
});

describe("#model-select with a session open", () => {
  const hint = vi.fn();
  const openCust = vi.fn();
  const sent = () =>
    fetchMock.mock.calls
      .filter(([, init]) => (init as RequestInit | undefined)?.method && (init as RequestInit).method !== "GET")
      .map(([url, init]) => [String(url), (init as RequestInit).method, (init as RequestInit).body]);
  let serverDefault = "research-model";
  const route = (
    binding: () => Response,
    setDefault: () => Response = () => response({ default_model_id: "mp-claude" }),
  ) =>
    fetchMock.mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/api/v1/models") {
        return Promise.resolve(
          response({
            models: {
              default: [
                { id: "research-model", name: "research-model" },
                { id: "mp-claude", name: "Claude", model: "claude-sonnet-4-5", revision: 4 },
              ],
            },
            default_model_id: serverDefault,
          }),
        );
      }
      if (url === "/api/v1/frames/frame_1/model-binding" && init?.method === "POST")
        return Promise.resolve(binding());
      if (url === "/api/v1/models/default" && init?.method === "PUT") {
        const answer = setDefault();
        if (answer.ok) serverDefault = String(JSON.parse(String(init.body)).model_id);
        return Promise.resolve(answer);
      }
      return Promise.resolve(response({}, 404));
    });

  beforeEach(async () => {
    serverDefault = "research-model";
    hint.mockReset();
    openCust.mockReset();
    vi.stubGlobal("window", { hint, openCust });
    await loadModels();
    currentId.value = "frame_1";
    sessionModelPin.value = { frameId: "frame_1", profileId: "research-model", revision: 1 };
  });

  it("shows the session's own pin, not the server default", () => {
    sessionModelPin.value = { frameId: "frame_1", profileId: "mp-claude", revision: 4 };
    expect(defaultModel.value).toBe("research-model");
    expect(displayed()).toBe("Claude");
  });

  it("shows the default for a session that is not pinned yet, or a pin for another session", () => {
    sessionModelPin.value = { frameId: "frame_1", profileId: "", revision: 0 };
    expect(displayed()).toBe("research-model");
    sessionModelPin.value = { frameId: "frame_other", profileId: "mp-claude", revision: 4 };
    expect(displayed()).toBe("research-model");
  });

  it("marks a pin the list no longer offers instead of naming a different model", () => {
    sessionModelPin.value = { frameId: "frame_1", profileId: "mp-deleted", revision: 2 };
    expect(displayed()).toBe(modelT("model.session.unavailable"));
    const tree = openPicker();
    const placeholder = find(tree, (node) =>
      String(node.props?.class || "").includes("is-placeholder"),
    );
    expect(String(placeholder?.props?.["aria-disabled"])).toBe("true");
    expect(roleOptions(tree).map((node) => node.props?.["data-model-id"])).toEqual([
      "research-model",
      "mp-claude",
    ]);
  });

  it("re-pins the open session first, then makes the choice the default", async () => {
    route(() => response({ ok: true, binding: { model_profile_id: "mp-claude", model_profile_revision: 4, bound: true } }));
    choose("mp-claude");
    await vi.waitFor(() => expect(defaultModel.value).toBe("mp-claude"));

    expect(sent()).toEqual([
      ["/api/v1/frames/frame_1/model-binding", "POST", JSON.stringify({ model_id: "mp-claude" })],
      ["/api/v1/models/default", "PUT", JSON.stringify({ model_id: "mp-claude" })],
    ]);
    expect(sessionModelPin.value).toEqual({ frameId: "frame_1", profileId: "mp-claude", revision: 4 });
    expect(displayed()).toBe("Claude");
    expect(hint).toHaveBeenCalledWith(expect.stringContaining("Claude"), false);
    const reads = fetchMock.mock.calls.map(([url, init]) => [String(url), (init as RequestInit | undefined)?.method || "GET"]);
    const put = reads.findIndex(([url]) => url === "/api/v1/models/default");
    expect(reads.slice(put + 1)).toContainEqual(["/api/v1/models", "GET"]);
  });

  it("says the switch applies from the next turn while one is running", async () => {
    route(() => response({ ok: true, binding: { model_profile_id: "mp-claude", model_profile_revision: 4, bound: true } }));
    running.value = true;
    choose("mp-claude");
    await vi.waitFor(() => expect(hint).toHaveBeenCalled());
    expect(hint.mock.calls[0]?.[0]).toBe(modelT("model.session.switchedNextTurn", "Claude"));

    running.value = false;
    hint.mockReset();
    sessionModelPin.value = { frameId: "frame_1", profileId: "research-model", revision: 1 };
    choose("mp-claude");
    await vi.waitFor(() => expect(hint).toHaveBeenCalled());
    expect(hint.mock.calls[0]?.[0]).toBe(modelT("model.session.switched", "Claude"));
  });

  it("a refused re-pin changes nothing -- not the session, not the default", async () => {
    route(() =>
      response(
        { error: "model profile 'Claude' has no API key", code: "model_profile_needs_key" },
        409,
      ),
    );
    choose("mp-claude");
    await vi.waitFor(() => expect(hint).toHaveBeenCalledWith(expect.stringContaining("no API key"), true));

    expect(sent().map(([url]) => url)).toEqual(["/api/v1/frames/frame_1/model-binding"]);
    await vi.waitFor(() =>
      expect(fetchMock.mock.calls.map(([url]) => String(url))).toContain("/api/v1/frames/frame_1"),
    );
    expect(sessionModelPin.value).toEqual({ frameId: "frame_1", profileId: "research-model", revision: 1 });
    expect(defaultModel.value).toBe("research-model");
    expect(displayed()).toBe("research-model");
    expect(openCust).toHaveBeenCalledWith("models");
  });

  it("a refused default (team mode: admin only) keeps the session's switch", async () => {
    route(
      () => response({ ok: true, binding: { model_profile_id: "mp-claude", model_profile_revision: 4, bound: true } }),
      () => response({ error: "admin only", code: "admin_only" }, 403),
    );
    choose("mp-claude");
    await vi.waitFor(() => expect(sent()).toHaveLength(2));
    await vi.waitFor(() => expect(defaultModel.value).toBe("research-model"));

    expect(sessionModelPin.value?.profileId).toBe("mp-claude");
    expect(displayed()).toBe("Claude");
    expect(hint).not.toHaveBeenCalledWith(expect.anything(), true);
  });

  it("an answer for a session the user has left does not land on the one now open", async () => {
    let answer: (value: Response) => void = () => {};
    route(() => response({}));
    fetchMock.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          answer = resolve;
        }),
    );
    choose("mp-claude");
    await vi.waitFor(() => expect(sent().map(([url]) => url)).toContain("/api/v1/frames/frame_1/model-binding"));
    currentId.value = "frame_2";
    sessionModelPin.value = { frameId: "frame_2", profileId: "research-model", revision: 1 };
    answer(response({ ok: true, binding: { model_profile_id: "mp-claude", model_profile_revision: 4, bound: true } }));
    await vi.waitFor(() => expect(sent().map(([url]) => url)).toContain("/api/v1/models/default"));

    expect(sessionModelPin.value).toEqual({ frameId: "frame_2", profileId: "research-model", revision: 1 });
    expect(hint).not.toHaveBeenCalled();
  });

  it("with no session open, it only sets the default", async () => {
    currentId.value = null;
    route(() => response({}, 500));
    choose("mp-claude");
    await vi.waitFor(() => expect(defaultModel.value).toBe("mp-claude"));
    expect(sent().map(([url]) => url)).toEqual(["/api/v1/models/default"]);
  });

  it("a session pinned to an earlier revision of a listed profile says so, so choosing it re-pins", async () => {
    route(() => response({ ok: true, binding: { model_profile_id: "mp-claude", model_profile_revision: 7, bound: true } }));
    models.value = (models.value as Array<Record<string, unknown>>).map((entry) =>
      entry.id === "mp-claude" ? { ...entry, revision: 7 } : entry,
    );
    sessionModelPin.value = { frameId: "frame_1", profileId: "mp-claude", revision: 6 };
    expect(displayed()).toContain("Claude");
    expect(displayed()).toContain("earlier");
    choose("mp-claude");
    await vi.waitFor(() => expect(sessionModelPin.value?.revision).toBe(7));
    expect(displayed()).toBe("Claude");
  });

  it("two quick choices go out in order, and only the latest finishes", async () => {
    const answers: Array<(value: Response) => void> = [];
    route(() => response({}));
    const routed = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation((url: string, init?: RequestInit) =>
      String(url).endsWith("/model-binding")
        ? new Promise<Response>((resolve) => answers.push(resolve))
        : routed(url, init),
    );
    void chooseComposerModel("mp-claude");
    void chooseComposerModel("research-model");
    await vi.waitFor(() => expect(answers).toHaveLength(1));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(answers).toHaveLength(1);
    answers[0]!(response({ ok: true, binding: { model_profile_id: "mp-claude", model_profile_revision: 4, bound: true } }));
    await vi.waitFor(() => expect(answers).toHaveLength(2));
    answers[1]!(response({ ok: true, binding: { model_profile_id: "", model_profile_revision: 0, bound: false } }));
    await vi.waitFor(() =>
      expect(sent().filter(([url]) => url === "/api/v1/models/default")).toHaveLength(1),
    );
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(sent().map(([url, , body]) => [url, body])).toEqual([
      ["/api/v1/frames/frame_1/model-binding", JSON.stringify({ model_id: "mp-claude" })],
      ["/api/v1/frames/frame_1/model-binding", JSON.stringify({ model_id: "research-model" })],
      ["/api/v1/models/default", JSON.stringify({ model_id: "research-model" })],
    ]);
    expect(sessionModelPin.value).toEqual({ frameId: "frame_1", profileId: "", revision: 0 });
  });
});

describe("#model-select keeps up with the session and the list", () => {
  beforeEach(async () => {
    vi.stubGlobal("window", { hint: vi.fn() });
    await loadModels();
    currentId.value = "frame_1";
  });

  it("a send's admitted pair is taken unless a model was chosen after the send started", async () => {
    const mark = composerChoiceMark();
    noteAdmittedModelBinding("frame_1", { model_profile_id: "mp-claude", model_profile_revision: 4 }, mark);
    expect(sessionModelPin.value).toEqual({ frameId: "frame_1", profileId: "mp-claude", revision: 4 });
    const later = composerChoiceMark();
    fetchMock.mockImplementation(() =>
      Promise.resolve(response({ ok: true, binding: { model_profile_id: "", model_profile_revision: 0, bound: false } })),
    );
    await chooseComposerModel("research-model");
    noteAdmittedModelBinding("frame_1", { model_profile_id: "mp-claude", model_profile_revision: 4 }, later);
    expect(sessionModelPin.value).toEqual({ frameId: "frame_1", profileId: "", revision: 0 });
  });

  it("a slow read of the session's pin does not undo the user's switch", async () => {
    let late: (value: Response) => void = () => {};
    fetchMock.mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/api/v1/frames/frame_1") return new Promise<Response>((resolve) => (late = resolve));
      if (url === "/api/v1/frames/frame_1/model-binding" && init?.method === "POST")
        return Promise.resolve(response({ ok: true, binding: { model_profile_id: "mp-claude", model_profile_revision: 4, bound: true } }));
      return Promise.resolve(url === "/api/v1/models" ? response({
        models: { default: [{ id: "research-model" }, { id: "mp-claude", name: "Claude", model: "claude-sonnet-4-5", revision: 4 }] },
        default_model_id: "research-model",
      }) : response({}, 404));
    });
    const reading = loadSessionModelPin("frame_1");
    await chooseComposerModel("mp-claude");
    late(response({ id: "frame_1", model_profile_id: "research-model", model_profile_revision: 1 }));
    await reading;
    expect(sessionModelPin.value).toEqual({ frameId: "frame_1", profileId: "mp-claude", revision: 4 });
  });
});

/** A catalogue mixing OpenAI-API (3 effort levels), ChatGPT Plan (up to
 *  `max` / `ultra`, plus a service tier) and no-effort entries. */
const effortPayload = {
  models: {
    default: [
      {
        id: "mp-gpt",
        name: "GPT",
        model: "gpt-5.1",
        provider: "chatgpt",
        base_url: "https://api.openai.com/v1",
        revision: 2,
        effort: {
          supported: true,
          levels: ["low", "medium", "high"],
          default: "medium",
          vendor_effort: { low: "low", medium: "medium", high: "high" },
        },
      },
      {
        id: "chatgpt_plan:gpt-6.2-sol",
        name: "GPT-6.2 Sol",
        model: "gpt-6.2-sol",
        provider: "chatgpt_plan",
        base_url: "https://api.openai.com/v1",
        revision: 3,
        effort: {
          supported: true,
          levels: ["low", "medium", "high", "xhigh", "max", "ultra"],
          default: "low",
          vendor_effort: {
            low: "low",
            medium: "medium",
            high: "high",
            xhigh: "xhigh",
            max: "max",
            ultra: "ultra",
          },
          descriptions: {
            low: "Quick responses",
            ultra: "Deepest reasoning",
          },
        },
        speed: {
          supported: true,
          levels: ["standard", "fast"],
          default: "standard",
          vendor_tier: { fast: "priority" },
          tier_name: "Fast",
          tier_description: "2x speed, increased usage",
        },
      },
      {
        id: "chatgpt_plan:gpt-6-luna",
        name: "GPT-6 Luna",
        model: "gpt-6-luna",
        provider: "chatgpt_plan",
        base_url: "https://api.openai.com/v1",
        revision: 3,
        effort: {
          supported: true,
          levels: ["low", "medium", "high", "xhigh", "max"],
          default: "medium",
          vendor_effort: {
            low: "low",
            medium: "medium",
            high: "high",
            xhigh: "xhigh",
            max: "max",
          },
        },
        speed: {
          supported: true,
          levels: ["standard", "fast"],
          default: "standard",
          vendor_tier: { fast: "priority" },
          tier_name: "Fast",
          tier_description: "2x speed, increased usage",
        },
      },
      {
        id: "mp-claude",
        name: "Claude",
        model: "claude-sonnet-4-5",
        provider: "claude",
        effort: { supported: false, levels: [], default: null, vendor_effort: {} },
      },
    ],
  },
  default_model_id: "mp-gpt",
};

function optionsTrigger(tree: Node = EffortSelect() as Node): Node | undefined {
  return find(tree, (node) => node.props?.id === "model-options-btn");
}

function openOptions(): Node {
  const tree = EffortSelect() as Node;
  const btn = optionsTrigger(tree);
  if (!btn) throw new Error("no #model-options-btn");
  if (btn.props?.["aria-expanded"] !== true) {
    (btn.props?.onClick as () => void)();
  }
  return EffortSelect() as Node;
}

describe("unified model options popover (effort + speed)", () => {
  beforeEach(async () => {
    resetModelOptionsState();
    vi.stubGlobal("window", { hint: vi.fn() });
    fetchMock.mockImplementation((url: string, init?: RequestInit) =>
      Promise.resolve(
        url === "/api/v1/models"
          ? response(effortPayload)
          : url === "/api/v1/frames/frame_1/reasoning-effort" && init?.method === "POST"
            ? response({
                ok: true,
                reasoning_effort: JSON.parse(String(init.body)).level ?? "medium",
                service_tier: JSON.parse(String(init.body)).service_tier ?? null,
                supported: true,
                levels: ["low", "medium", "high"],
                default: "medium",
                vendor_effort: { low: "low", medium: "medium", high: "high" },
              })
            : url === "/api/v1/frames/frame_1"
              ? response({ id: "frame_1", model_profile_id: "chatgpt_plan:gpt-6.2-sol", service_tier: "fast" })
              : response({}, 404),
      ),
    );
    await loadModels();
    currentId.value = null;
    sessionModelPin.value = null;
    sessionEffort.value = null;
    draftEffort.value = null;
    sessionSpeed.value = null;
    draftSpeed.value = null;
  });

  it("renders a single #model-options-btn trigger with official labels inside the menu", () => {
    const collapsed = EffortSelect() as Node;
    const btn = optionsTrigger(collapsed)!;
    expect(btn.type).toBe("button");
    expect(btn.props?.["aria-haspopup"]).toBe("menu");
    expect(btn.props?.["aria-expanded"]).toBe(false);
    expect(text(btn.props?.children)).toBe("Medium");

    const openTree = openOptions();
    const rows = all(openTree).filter((node) => node.props?.role === "menuitemradio");
    expect(rows.map((node) => node.props?.["data-effort"])).toEqual(["low", "medium", "high"]);
    expect(rows.map((node) => node.props?.["aria-checked"])).toEqual([false, true, false]);
    expect(find(openTree, (node) => node.props?.["data-speed-toggle"] === "true")).toBeUndefined();
    expect(formatEffortLabel("xhigh")).toBe("XHigh");
    expect(formatEffortLabel("max")).toBe("Max");
    expect(formatEffortLabel("ultra")).toBe("Ultra");
  });

  it("exposes all official ChatGPT Plan levels through ultra plus Fast in one menu", () => {
    defaultModel.value = "chatgpt_plan:gpt-6.2-sol";
    const openTree = openOptions();
    const rows = all(openTree).filter((node) => node.props?.role === "menuitemradio");
    expect(rows.map((node) => node.props?.["data-effort"])).toEqual([
      "low",
      "medium",
      "high",
      "xhigh",
      "max",
      "ultra",
    ]);
    expect(rows.map((node) => text(find(node, (n) => n.props?.class === "model-options-row-title")))).toEqual([
      "Low",
      "Medium",
      "High",
      "XHigh",
      "Max",
      "Ultra",
    ]);
    expect(text(rows[0]!)).toContain(modelT("model.effort.default"));
    expect(text(rows[5]!)).toContain("Deepest reasoning");
    const speedBtn = find(openTree, (node) => node.props?.["data-speed-toggle"] === "true")!;
    expect(speedBtn.props?.role).toBe("switch");
    expect(speedBtn.props?.["aria-checked"]).toBe(false);
    expect(text(speedBtn)).toContain("Fast");
    expect(text(speedBtn)).toContain("2x speed, increased usage");
  });

  it("selecting ultra persists it on the session and closes the popover", async () => {
    currentId.value = "frame_1";
    sessionModelPin.value = { frameId: "frame_1", profileId: "chatgpt_plan:gpt-6.2-sol", revision: 3 };
    const ultra = all(openOptions()).find(
      (node) => node.props?.["data-effort"] === "ultra",
    )!;
    (ultra.props?.onClick as () => void)();
    await vi.waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/v1/frames/frame_1/reasoning-effort",
        expect.objectContaining({ method: "POST", body: JSON.stringify({ level: "ultra" }) }),
      ),
    );
    await vi.waitFor(() => expect(sessionEffort.value).toBe("ultra"));
    expect(composerEffortValue()).toBe("ultra");
    expect(composerEffortForSend()).toBe("ultra");
    expect(optionsTrigger()?.props?.["aria-expanded"]).toBe(false);
    expect(text(optionsTrigger())).toContain("Ultra");
  });

  it("syncs and clears unsupported ultra when switching to a model capped at max", () => {
    defaultModel.value = "chatgpt_plan:gpt-6.2-sol";
    draftEffort.value = "ultra";
    expect(composerEffortForSend()).toBe("ultra");

    // Luna omits `ultra`: switching drops draftEffort instead of sending it.
    defaultModel.value = "chatgpt_plan:gpt-6-luna";
    expect(composerEffortForSend()).toBeNull();
    const lunaRows = all(openOptions()).filter((node) => node.props?.role === "menuitemradio");
    expect(lunaRows.map((node) => node.props?.["data-effort"])).toEqual([
      "low",
      "medium",
      "high",
      "xhigh",
      "max",
    ]);
  });

  it("is absent when the selected model supports neither effort nor speed", () => {
    draftEffort.value = null;
    sessionModelPin.value = null;
    defaultModel.value = "mp-claude";
    expect(EffortSelect()).toBeNull();
    expect(composerEffortForSend()).toBeNull();
    expect(composerSpeedCapability().supported).toBe(false);
    expect(composerSpeedForSend()).toBeNull();
  });

  it("persists an explicit low/high effort selection and rolls back refused saves", async () => {
    currentId.value = "frame_1";
    sessionModelPin.value = { frameId: "frame_1", profileId: "mp-gpt", revision: 2 };
    const high = all(openOptions()).find((node) => node.props?.["data-effort"] === "high")!;
    (high.props?.onClick as () => void)();
    await vi.waitFor(() => expect(sessionEffort.value).toBe("high"));
    expect(composerEffortForSend()).toBe("high");

    sessionEffort.value = "medium";
    fetchMock.mockImplementation(() => Promise.resolve(response({ error: "no" }, 409)));
    await expect(setComposerEffort("high")).resolves.toBe(false);
    expect(sessionEffort.value).toBe("medium");
  });

  it("toggles Fast inside the unified menu and reflects ⚡ Fast on the trigger", async () => {
    currentId.value = "frame_1";
    sessionModelPin.value = { frameId: "frame_1", profileId: "chatgpt_plan:gpt-6.2-sol", revision: 3 };
    let tree = openOptions();
    let toggle = find(tree, (node) => node.props?.["data-speed-toggle"] === "true")!;
    expect(toggle.props?.["aria-checked"]).toBe(false);
    (toggle.props?.onClick as () => void)();
    await vi.waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/v1/frames/frame_1/reasoning-effort",
        expect.objectContaining({ method: "POST", body: JSON.stringify({ service_tier: "fast" }) }),
      ),
    );
    await vi.waitFor(() => expect(sessionSpeed.value).toBe("fast"));
    tree = EffortSelect() as Node;
    expect(String(optionsTrigger(tree)?.props?.class)).toContain("is-fast");
    expect(text(optionsTrigger(tree))).toContain("Fast");
    toggle = find(tree, (node) => node.props?.["data-speed-toggle"] === "true")!;
    expect(toggle.props?.["aria-checked"]).toBe(true);
    expect(composerSpeedValue()).toBe("fast");
    expect(composerSpeedForSend()).toBe("fast");

    (toggle.props?.onClick as () => void)();
    await vi.waitFor(() => expect(sessionSpeed.value).toBe("standard"));
    expect(composerSpeedForSend()).toBe("standard");
  });

  it("keeps pre-session draft speed and adopts admitted speed + frame state", async () => {
    defaultModel.value = "chatgpt_plan:gpt-6.2-sol";
    await expect(setComposerSpeed("fast")).resolves.toBe(true);
    expect(draftSpeed.value).toBe("fast");
    expect(composerSpeedForSend()).toBe("fast");
    expect(
      fetchMock.mock.calls.filter(([url, init]) =>
        String(url).endsWith("/reasoning-effort") && init?.method === "POST",
      ),
    ).toHaveLength(0);

    currentId.value = "frame_1";
    sessionModelPin.value = { frameId: "frame_1", profileId: "chatgpt_plan:gpt-6.2-sol", revision: 3 };
    noteAdmittedSpeed("frame_1", "fast");
    expect(sessionSpeed.value).toBe("fast");
    sessionSpeed.value = null;
    await loadSessionModelPin("frame_1");
    expect(sessionSpeed.value).toBe("fast");
  });
});
