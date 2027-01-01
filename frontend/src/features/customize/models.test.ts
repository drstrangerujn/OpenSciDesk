import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { defaultModel, defaultModelName, models } from "../../stores/customize";
import { resetStoreFields } from "../../stores/signal-field";
import { loadModels } from "./host";
import { currentId } from "../../stores/session";
import {
  chooseComposerModel,
  composerEffortForSend,
  composerSpeedForSend,
  composerThinkingForSend,
  readCapabilityReceipt,
  readEffectiveCapabilities,
  resetSessionModelState,
  sessionModelPin,
  setComposerEffort,
  setComposerSpeed,
  setComposerThinking,
  watchSessionModelPin,
} from "./models";
import { bootCustomize } from "./index";

const fetchMock = vi.fn();
const response = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

const V2_PROVIDERS = {
  providers: [
    {
      name: "openai",
      kind: "openai_responses",
      base_url: "https://api.openai.com",
      models: ["research-model"],
      has_credential: true,
      credential_name: "openai_api_key",
      is_local: false,
    },
    {
      name: "anthropic",
      kind: "anthropic",
      base_url: "https://api.anthropic.com",
      models: ["claude-sonnet-4-5"],
      has_credential: true,
      credential_name: "anthropic_api_key",
      is_local: false,
    },
  ],
  presets: [],
  default_provider: "openai",
  default_model: "openai/research-model",
  reviewer_model: "anthropic/claude-sonnet-4-5",
  chatgpt_plan: { state: "login_required", available: false, account_id: null },
  effort_levels: ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
  speed_tiers: ["standard", "fast", "priority", "flex"],
};

function calls(): Array<[string, string]> {
  return fetchMock.mock.calls.map(([url, init]) => [
    String(url),
    String((init as RequestInit | undefined)?.method || "GET"),
  ]);
}

beforeEach(() => {
  resetStoreFields();
  resetSessionModelState();
  fetchMock.mockReset().mockImplementation((url: string) => {
    if (url === "/v2/providers") return Promise.resolve(response(V2_PROVIDERS));
    if (url === "/v2/settings") return Promise.resolve(response({ settings: {} }));
    return Promise.resolve(response({}, 404));
  });
  vi.stubGlobal("fetch", fetchMock);
  vi.stubGlobal("window", globalThis);
});
afterEach(() => {
  vi.unstubAllGlobals();
  resetStoreFields();
});

describe("composer model loading (v2)", () => {
  it("loadModels fetches /v2/providers and /v2/settings and fills the selector stores", async () => {
    await loadModels();
    expect(calls()).toContainEqual(["/v2/providers", "GET"]);
    expect(calls()).toContainEqual(["/v2/settings", "GET"]);
    expect((models.value as Array<{ id: string }>).map((m) => m.id)).toEqual([
      "openai/research-model",
      "anthropic/claude-sonnet-4-5",
    ]);
    expect(defaultModel.value).toBe("openai/research-model");
    expect(defaultModelName.value).toBe("research-model");
  });

  it("reads ChatGPT-plan catalog models with per-model reasoning levels and service tiers", async () => {
    fetchMock.mockImplementation((url: string) => {
      if (url === "/v2/providers") {
        return Promise.resolve(
          response({
            ...V2_PROVIDERS,
            chatgpt_plan: { state: "connected", available: true, account_id: "acct-1" },
          }),
        );
      }
      if (url === "/v2/auth/chatgpt-plan") {
        return Promise.resolve(
          response({
            state: "connected",
            available: true,
            account_id: "acct-1",
            models: [
              {
                slug: "gpt-5.4",
                display_name: "GPT-5.4",
                default_reasoning_level: "high",
                supported_reasoning_levels: ["low", "medium", "high", "xhigh"],
                service_tiers: ["default", "priority"],
              },
            ],
          }),
        );
      }
      if (url === "/v2/settings") {
        return Promise.resolve(
          response({
            settings: {
              "llm.default_model": "chatgpt_plan/gpt-5.4",
              "llm.effort": "high",
              "llm.thinking": true,
              "llm.speed": "priority",
            },
          }),
        );
      }
      return Promise.resolve(response({}, 404));
    });
    await loadModels();
    expect(defaultModel.value).toBe("chatgpt_plan/gpt-5.4");
    expect(defaultModelName.value).toBe("gpt-5.4");
    expect(composerEffortForSend()).toBe("high");
    expect(composerThinkingForSend()).toBe(true);
    expect(composerSpeedForSend()).toBe("priority");
  });

  it("keeps model ids verbatim, including ones shaped like a credential prefix", async () => {
    fetchMock.mockImplementation((url: string) => {
      if (url === "/v2/providers") {
        return Promise.resolve(
          response({
            ...V2_PROVIDERS,
            providers: [
              {
                name: "ark",
                kind: "openai_chat",
                base_url: "https://ark.example/v1",
                models: ["ark-code-latest"],
                has_credential: true,
                credential_name: "ark_api_key",
                is_local: false,
              },
            ],
            default_provider: "ark",
            default_model: "ark/ark-code-latest",
          }),
        );
      }
      if (url === "/v2/settings") return Promise.resolve(response({ settings: {} }));
      return Promise.resolve(response({}, 404));
    });
    await loadModels();
    expect(defaultModel.value).toBe("ark/ark-code-latest");
    expect(defaultModelName.value).toBe("ark-code-latest");
  });

  it("persists model, effort, thinking, and speed changes via PATCH /v2/settings", async () => {
    await loadModels();
    const patches: Record<string, unknown>[] = [];
    fetchMock.mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/v2/settings" && init?.method === "PATCH") {
        patches.push(JSON.parse(String(init.body)));
        return Promise.resolve(response({ settings: patches[patches.length - 1] }));
      }
      if (url === "/v2/providers") return Promise.resolve(response(V2_PROVIDERS));
      if (url === "/v2/settings") return Promise.resolve(response({ settings: {} }));
      return Promise.resolve(response({}, 404));
    });
    await chooseComposerModel("anthropic/claude-sonnet-4-5");
    await setComposerEffort("xhigh");
    await setComposerThinking(true);
    await setComposerSpeed("fast");
    expect(patches).toEqual([
      { "llm.default_model": "anthropic/claude-sonnet-4-5", default_model: "anthropic/claude-sonnet-4-5" },
      { "llm.effort": "xhigh" },
      { "llm.thinking": true },
      { "llm.speed": "fast" },
    ]);
  });

  it("an unreadable /v2/providers leaves an empty list instead of throwing", async () => {
    fetchMock.mockImplementation(() => Promise.resolve(response({ error: "down" }, 503)));
    await expect(loadModels()).resolves.toBeUndefined();
    expect(models.value).toEqual([]);
  });

  it("is wired at boot", async () => {
    bootCustomize({});
    await vi.waitFor(() => expect(calls()).toContainEqual(["/v2/providers", "GET"]));
    await vi.waitFor(() => expect((models.value as unknown[]).length).toBe(2));
  });
});

describe("the open session's model preferences", () => {
  let stop: (() => void) | null = null;
  afterEach(() => {
    stop?.();
    stop = null;
  });

  it("reads /v2/settings when a session opens and clears pin when closed", async () => {
    fetchMock.mockImplementation((url: string) => {
      if (url === "/v2/settings") {
        return Promise.resolve(
          response({ settings: { "llm.default_model": "anthropic/claude-sonnet-4-5" } }),
        );
      }
      if (url === "/v2/providers") return Promise.resolve(response(V2_PROVIDERS));
      return Promise.resolve(response({}, 404));
    });
    stop = watchSessionModelPin();
    currentId.value = "sess_1";
    await vi.waitFor(() =>
      expect(sessionModelPin.value).toEqual({
        frameId: "sess_1",
        profileId: "anthropic/claude-sonnet-4-5",
        revision: 0,
      }),
    );
    currentId.value = null;
    await vi.waitFor(() => expect(sessionModelPin.value).toBeNull());
  });

  it("is one watch however many times boot runs", async () => {
    stop = watchSessionModelPin();
    expect(watchSessionModelPin()).toBe(stop);
  });
});

describe("effective capability projection", () => {
  it("reads exactly the two B.3 fields with their provenance", () => {
    const effective = readEffectiveCapabilities({
      effective_capabilities: {
        tool_calling: { value: true, source: "probe" },
        streaming: { value: false, source: "catalog" },
      },
    });
    expect(effective).toEqual({
      tool_calling: { value: true, source: "probe" },
      streaming: { value: false, source: "catalog" },
    });
  });

  it("ignores the projection when an extra capability field appears", () => {
    expect(
      readEffectiveCapabilities({
        effective_capabilities: {
          tool_calling: { value: true, source: "probe" },
          streaming: { value: true, source: "probe" },
          vision: { value: true, source: "catalog" },
        },
      }),
    ).toBeNull();
  });

  it("ignores malformed or non-B.3 projections", () => {
    expect(readEffectiveCapabilities(null)).toBeNull();
    expect(readEffectiveCapabilities({})).toBeNull();
    expect(readEffectiveCapabilities({ effective_capabilities: null })).toBeNull();
    const streaming = { value: false, source: "catalog" };
    for (const effective_capabilities of [
      { tool_calling: { value: true, source: "probe", extra: 1 }, streaming },
      { tool_calling: { value: "true", source: "probe" }, streaming },
      { tool_calling: { value: true, source: "guessed" }, streaming },
      { tool_calling: { value: true, source: "probe" } },
    ]) {
      expect(readEffectiveCapabilities({ effective_capabilities })).toBeNull();
    }
  });

  it("keeps the probe observation time on the receipt", () => {
    const receipt = readCapabilityReceipt({
      native_tool_call: "true",
      streaming: "unknown",
      observed_at: 1761177600000,
    });
    expect(receipt?.observed_at).toBe(1761177600000);
  });
});
