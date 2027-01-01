import { afterEach, describe, expect, it, vi } from "vitest";
import { activateExistingModelProfile, discoverModelProfile, mergeReadinessRefresh } from "./api";
import { sanitizeOnboardingStatus } from "./status";

function snapshot(overrides: Record<string, unknown> = {}) {
  return sanitizeOnboardingStatus({
    provider: "chatgpt",
    model: "gpt-test",
    base_url: "",
    has_api_key: true,
    complete: false,
    platform: "linux",
    native_runtime_supported: true,
    outbound: 2,
    contacted: true,
    network: { allow_network: true, egress: "proxy", contacted: true },
    profiles: [{ id: "p1", name: "saved" }],
    active_id: "p1",
    protocols: [],
    local_model_catalog: { endpoints: [] },
    environment: {
      enabled: true,
      ready: false,
      state: "needs_setup",
      missing_environments: ["python"],
      missing_packages: {},
      remediation: null,
    },
    ...overrides,
  });
}

describe("existing-profile onboarding", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("activates the selected profile via PATCH /v2/settings before refreshing onboarding status", async () => {
    const calls: Array<{ url: string; method: string }> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
        const url = String(input);
        calls.push({ url, method: String(init?.method || "GET") });
        if (url === "/v2/providers") {
          return new Response(
            JSON.stringify({
              providers: [],
              presets: [],
              default_provider: null,
              default_model: "profile/selected",
              reviewer_model: null,
              chatgpt_plan: { state: "login_required", available: false, account_id: null },
              effort_levels: ["low", "medium", "high"],
              speed_tiers: ["standard", "fast"],
            }),
            { status: 200, headers: { "content-type": "application/json" } },
          );
        }
        return new Response(JSON.stringify({ settings: {} }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }),
    );

    const status = await activateExistingModelProfile("profile/selected");

    expect(calls).toEqual([
      { url: "/v2/settings", method: "PATCH" },
      { url: "/v2/providers", method: "GET" },
      { url: "/v2/settings", method: "GET" },
    ]);
    expect(status.active_id).toBe("profile/selected");
  });
});

describe("endpoint model discovery", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("returns model ids from POST /v2/providers/probe without exposing the submitted key", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) =>
      new Response(
        JSON.stringify({
          ok: true,
          kind: "openai_chat",
          base_url: "https://api.example/v1",
          models: [{ id: "gpt-test" }, { id: "gpt-other" }],
          model_ids: ["gpt-test", "gpt-other"],
          latency_ms: 42,
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(discoverModelProfile({
      provider: "openai_chat",
      base_url: "https://api.example/v1",
      api_key: "secret-not-returned",
    })).resolves.toEqual({ models: ["gpt-test", "gpt-other"], defaultModel: "gpt-test" });
    expect(fetchMock.mock.calls[0]?.[0]).toBe("/v2/providers/probe");
  });

  it("falls back to the first id when probing returns models", async () => {
    vi.stubGlobal("fetch", vi.fn(async () =>
      new Response(
        JSON.stringify({ ok: true, models: [{ id: "a" }, { id: "b" }], model_ids: ["a", "b"] }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    ));
    await expect(discoverModelProfile({ provider: "openai_chat" }))
      .resolves.toEqual({ models: ["a", "b"], defaultModel: "a" });
  });

  it("surfaces a failed discovery as the thrown ApiError", async () => {
    vi.stubGlobal("fetch", vi.fn(async () =>
      new Response(
        JSON.stringify({ error: { code: "probe_failed", message: "could not reach the model endpoint" } }),
        { status: 502, headers: { "content-type": "application/json" } },
      ),
    ));
    await expect(discoverModelProfile({ provider: "openai_chat" }))
      .rejects.toMatchObject({ message: "could not reach the model endpoint", status: 502 });
  });
});

describe("readiness refresh projection", () => {
  it("updates only what the local reread measured, never the wizard-owned identity", () => {
    const current = snapshot();
    const refreshed = snapshot({
      platform: "darwin",
      native_runtime_supported: false,
      network: { allow_network: false, egress: "off", contacted: false },
      environment: {
        enabled: true,
        ready: true,
        state: "ready",
        missing_environments: [],
        missing_packages: {},
        remediation: null,
      },
      // A full GET payload also carries model identity and completion. The
      // wizard's step, chosen path, finished tests and receipt must survive a
      // refresh, so none of these may be adopted from the refreshed snapshot.
      provider: "claude",
      model: "other-model",
      has_api_key: false,
      complete: true,
      outbound: 0,
      profiles: [{ id: "replacement", name: "other" }],
      active_id: "replacement",
    });

    const merged = mergeReadinessRefresh(current, refreshed);

    expect(merged.platform).toBe("darwin");
    expect(merged.native_runtime_supported).toBe(false);
    expect(merged.network).toEqual({ allow_network: false, egress: "off", contacted: false });
    expect(merged.environment?.state).toBe("ready");
    expect(merged.environment?.ready).toBe(true);

    expect(merged.provider).toBe("chatgpt");
    expect(merged.model).toBe("gpt-test");
    expect(merged.has_api_key).toBe(true);
    expect(merged.complete).toBe(false);
    expect(merged.outbound).toBe(2);
    expect(merged.active_id).toBe("p1");
    expect(merged.profiles).toEqual([{ id: "p1", name: "saved" }]);
  });
});
