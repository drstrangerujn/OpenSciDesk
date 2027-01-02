import { afterEach, describe, expect, it, vi } from "vitest";
import {
  consumeBootProjects,
  consumeBootSettings,
  ensureSession,
  fetchChatGPTPlanShared,
  fetchProvidersShared,
  resetSessionState,
} from "./session";
import { v2 } from "./v2Client";

function jsonResp(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

afterEach(() => {
  resetSessionState();
  vi.unstubAllGlobals();
});

describe("boot hydration caches and /v2/providers in-flight dedupe", () => {
  it("hydrates settings for same-tick concurrent boot readers and clears after microtask", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/v2/boot") {
        return jsonResp({
          boot_id: "b1",
          version: "1.0.0",
          schema: 1,
          isolation: "bwrap",
          ready: true,
          recovery: {},
          settings: { "llm.default_model": "m1" },
          projects: [{ id: "p1", name: "Proj", root_path: "/tmp/p1", data_class: "normal", created_at: 1, archived_at: null }],
        });
      }
      return jsonResp({});
    });
    vi.stubGlobal("fetch", fetchMock);

    const res = await ensureSession({ fetchImpl: fetchMock as never });
    expect(res.status).toBe("ready");

    // Two concurrent boot consumers share the same /v2/boot settings snapshot.
    expect(consumeBootSettings()).toEqual({ "llm.default_model": "m1" });
    expect(consumeBootSettings()).toEqual({ "llm.default_model": "m1" });

    await Promise.resolve();
    expect(consumeBootSettings()).toBeNull();
  });

  it("consumes boot projects strictly once and invalidates caches on settings/project mutations", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/v2/boot") {
        return jsonResp({
          boot_id: "b1",
          version: "1.0.0",
          schema: 1,
          isolation: "bwrap",
          ready: true,
          recovery: {},
          settings: { theme: "dark" },
          projects: [{ id: "p1", name: "Proj", root_path: "/tmp/p1", data_class: "normal", created_at: 1, archived_at: null }],
        });
      }
      return jsonResp({ ok: true });
    });
    vi.stubGlobal("fetch", fetchMock);

    await ensureSession({ fetchImpl: fetchMock as never });
    expect(consumeBootProjects()).toHaveLength(1);
    expect(consumeBootProjects()).toBeNull();

    // Mutation on /v2/settings clears boot settings immediately without waiting for microtask.
    await v2("/v2/settings", { method: "PATCH", body: { theme: "light" }, fetchImpl: fetchMock as never });
    expect(consumeBootSettings()).toBeNull();
  });

  it("dedupes /v2/providers only while in-flight and refetches after settle", async () => {
    let calls = 0;
    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/v2/providers") {
        calls += 1;
        await new Promise((r) => setTimeout(r, 5));
        return jsonResp({ providers: [], call: calls });
      }
      return jsonResp({});
    });
    vi.stubGlobal("fetch", fetchMock);

    const [a, b] = await Promise.all([
      fetchProvidersShared<{ call: number }>(),
      fetchProvidersShared<{ call: number }>(),
    ]);
    expect(calls).toBe(1);
    expect(a.data.call).toBe(1);
    expect(b.data.call).toBe(1);

    const c = await fetchProvidersShared<{ call: number }>();
    expect(calls).toBe(2);
    expect(c.data.call).toBe(2);
  });

  it("dedupes non-refresh /v2/auth/chatgpt-plan in-flight and bypasses on refresh=true", async () => {
    let calls = 0;
    const urls: string[] = [];
    const fetchMock = vi.fn(async (url: string) => {
      urls.push(url);
      if (url.startsWith("/v2/auth/chatgpt-plan")) {
        calls += 1;
        await new Promise((r) => setTimeout(r, 5));
        return jsonResp({ state: "connected", call: calls });
      }
      return jsonResp({});
    });
    vi.stubGlobal("fetch", fetchMock);

    const [a, b] = await Promise.all([
      fetchChatGPTPlanShared<{ call: number }>(false),
      fetchChatGPTPlanShared<{ call: number }>(false),
    ]);
    expect(calls).toBe(1);
    expect(a.data.call).toBe(1);
    expect(b.data.call).toBe(1);

    const fresh = await fetchChatGPTPlanShared<{ call: number }>(true);
    expect(calls).toBe(2);
    expect(fresh.data.call).toBe(2);
    expect(urls).toEqual(["/v2/auth/chatgpt-plan", "/v2/auth/chatgpt-plan?refresh=1"]);
  });
});
