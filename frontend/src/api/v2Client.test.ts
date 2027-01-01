import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ensureSession, resetSessionState, takeLaunchToken } from "./session";
import {
  ApiError,
  extractStrongEtag,
  formatIfMatch,
  osd,
  setUnauthorizedHandler,
  v2,
  type FetchLike,
} from "./v2Client";
import type { BootPayload } from "./v2Types";

function jsonResponse(
  body: unknown,
  init: { status?: number; headers?: Record<string, string> } = {},
): Response {
  const headers = new Headers(init.headers);
  if (!headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  return new Response(JSON.stringify(body), {
    status: init.status ?? 200,
    headers,
  });
}

function makeBoot(bootId = "boot-1"): BootPayload {
  return {
    boot_id: bootId,
    version: "1.0.0",
    schema: 1,
    isolation: "enforced",
    ready: true,
    recovery: {},
    settings: {},
    projects: [],
  };
}

describe("v2Client", () => {
  afterEach(() => {
    setUnauthorizedHandler(null);
    resetSessionState();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("attaches X-OSD: 1 on mutating methods and omits it on GET/HEAD", async () => {
    const calls: Array<{ url: string; method: string; osdHeader: string | null; cred?: RequestCredentials }> = [];
    const fetchMock: FetchLike = vi.fn(async (url, init) => {
      const headers = new Headers(init?.headers);
      calls.push({
        url,
        method: init?.method ?? "GET",
        osdHeader: headers.get("X-OSD"),
        cred: init?.credentials,
      });
      return jsonResponse({ ok: true });
    });

    await v2("/v2/health", { fetchImpl: fetchMock });
    await v2("/v2/health", { method: "HEAD", fetchImpl: fetchMock });
    await v2("/v2/projects", { method: "POST", body: { name: "P", root_path: "/tmp/p" }, fetchImpl: fetchMock });
    await v2("/v2/projects/p1/file?path=a.txt", { method: "PUT", raw: "hi", fetchImpl: fetchMock });
    await v2("/v2/projects/p1", { method: "PATCH", body: { name: "P2" }, fetchImpl: fetchMock });
    await v2("/v2/projects/p1", { method: "DELETE", fetchImpl: fetchMock });

    expect(calls).toEqual([
      { url: "/v2/health", method: "GET", osdHeader: null, cred: "same-origin" },
      { url: "/v2/health", method: "HEAD", osdHeader: null, cred: "same-origin" },
      { url: "/v2/projects", method: "POST", osdHeader: "1", cred: "same-origin" },
      { url: "/v2/projects/p1/file?path=a.txt", method: "PUT", osdHeader: "1", cred: "same-origin" },
      { url: "/v2/projects/p1", method: "PATCH", osdHeader: "1", cred: "same-origin" },
      { url: "/v2/projects/p1", method: "DELETE", osdHeader: "1", cred: "same-origin" },
    ]);
  });

  it("formats If-Match with strong quoting or wildcard and rejects weak/empty tags", async () => {
    expect(formatIfMatch("abc123")).toBe('"abc123"');
    expect(formatIfMatch('"abc123"')).toBe('"abc123"');
    expect(formatIfMatch("*")).toBe("*");
    expect(() => formatIfMatch("")).toThrow(/empty/i);
    expect(() => formatIfMatch('W/"abc123"')).toThrow(/weak/i);
    expect(() => formatIfMatch('w/"abc123"')).toThrow(/weak/i);

    const seenIfMatch: Array<string | null> = [];
    const seenIdem: Array<string | null> = [];
    const fetchMock: FetchLike = vi.fn(async (_url, init) => {
      const headers = new Headers(init?.headers);
      seenIfMatch.push(headers.get("If-Match"));
      seenIdem.push(headers.get("Idempotency-Key"));
      return jsonResponse({ ok: true });
    });

    await v2("/v2/projects/p1/file?path=a.txt", {
      method: "PUT",
      raw: "v2",
      ifMatch: "deadbeef",
      fetchImpl: fetchMock,
    });
    await v2("/v2/projects/p1/file?path=a.txt", {
      method: "PUT",
      raw: "v3",
      ifMatch: '"cafebabe"',
      fetchImpl: fetchMock,
    });
    await v2("/v2/sessions/s1/turns", {
      method: "POST",
      body: { text: "hello" },
      ifMatch: "*",
      idempotencyKey: "idem-001",
      fetchImpl: fetchMock,
    });

    expect(seenIfMatch).toEqual(['"deadbeef"', '"cafebabe"', "*"]);
    expect(seenIdem).toEqual([null, null, "idem-001"]);
  });

  it("extracts strong ETag only and ignores weak W/ ETags", async () => {
    expect(extractStrongEtag(new Headers({ ETag: '"sha256hex"' }))).toBe("sha256hex");
    expect(extractStrongEtag(new Headers({ ETag: 'W/"sha256hex"' }))).toBeNull();
    expect(extractStrongEtag(new Headers({ ETag: 'w/"sha256hex"' }))).toBeNull();
    expect(extractStrongEtag(new Headers({ ETag: '""' }))).toBeNull();
    expect(extractStrongEtag(new Headers())).toBeNull();

    const fetchStrong: FetchLike = vi.fn(async () =>
      jsonResponse({ path: "a.txt" }, { headers: { ETag: '"0123abcd"' } }),
    );
    const strongRes = await v2<{ path: string }>("/v2/projects/p1/file?path=a.txt", {
      fetchImpl: fetchStrong,
    });
    expect(strongRes.etag).toBe("0123abcd");

    const fetchWeak: FetchLike = vi.fn(async () =>
      jsonResponse({ path: "a.txt" }, { headers: { ETag: 'W/"0123abcd"' } }),
    );
    const weakRes = await v2<{ path: string }>("/v2/projects/p1/file?path=a.txt", {
      fetchImpl: fetchWeak,
    });
    expect(weakRes.etag).toBeNull();

    // Preserves plain-text response verbatim even when content looks numeric
    const fetchPlain: FetchLike = vi.fn(async () =>
      new Response("42", {
        status: 200,
        headers: { "Content-Type": "text/plain; charset=utf-8", ETag: '"plain42"' },
      }),
    );
    const plainRes = await v2<string>("/v2/projects/p1/file?path=num.txt", {
      fetchImpl: fetchPlain,
    });
    expect(plainRes.data).toBe("42");
    expect(plainRes.etag).toBe("plain42");
  });

  it("parses /v2 structured error envelope and /osd error shapes", async () => {
    // /v2 envelope
    const fetchV2Err: FetchLike = vi.fn(async () =>
      jsonResponse(
        {
          error: {
            code: "turn_active",
            message: "A turn is already active.",
            detail: { active_turn_id: "t_1" },
          },
        },
        { status: 409 },
      ),
    );
    await expect(
      v2("/v2/sessions/s1/turns", { method: "POST", body: { text: "hi" }, fetchImpl: fetchV2Err }),
    ).rejects.toSatisfy((err: unknown) => {
      expect(err).toBeInstanceOf(ApiError);
      const apiErr = err as ApiError;
      expect(apiErr.status).toBe(409);
      expect(apiErr.code).toBe("turn_active");
      expect(apiErr.message).toBe("A turn is already active.");
      expect(apiErr.detail).toEqual({ active_turn_id: "t_1" });
      expect(apiErr.body).toEqual({
        error: {
          code: "turn_active",
          message: "A turn is already active.",
          detail: { active_turn_id: "t_1" },
        },
      });
      return true;
    });

    // /osd shape 1: { error, code }
    const fetchOsd1: FetchLike = vi.fn(async () =>
      jsonResponse({ error: "admin only", code: "admin_only" }, { status: 403 }),
    );
    await expect(
      osd("/osd/models/slots", { method: "PUT", body: {}, fetchImpl: fetchOsd1 }),
    ).rejects.toSatisfy((err: unknown) => {
      expect(err).toBeInstanceOf(ApiError);
      const apiErr = err as ApiError;
      expect(apiErr.status).toBe(403);
      expect(apiErr.code).toBe("admin_only");
      expect(apiErr.message).toBe("admin only");
      return true;
    });

    // /osd shape 2: { ok: false, error }
    const fetchOsd2: FetchLike = vi.fn(async () =>
      jsonResponse({ ok: false, error: "ref is required" }, { status: 400 }),
    );
    await expect(
      osd("/osd/artifacts/promote", { method: "POST", body: {}, fetchImpl: fetchOsd2 }),
    ).rejects.toSatisfy((err: unknown) => {
      expect(err).toBeInstanceOf(ApiError);
      const apiErr = err as ApiError;
      expect(apiErr.status).toBe(400);
      expect(apiErr.code).toBe("http_400");
      expect(apiErr.message).toBe("ref is required");
      return true;
    });
  });

  it("invokes onUnauthorized on 401 except for /v2/auth/session", async () => {
    const onUnauthorized = vi.fn();
    setUnauthorizedHandler(onUnauthorized);

    const fetch401: FetchLike = vi.fn(async () =>
      jsonResponse(
        { error: { code: "unauthorized", message: "Auth required." } },
        { status: 401 },
      ),
    );

    // /v2/auth/session MUST NOT trigger onUnauthorized
    await expect(
      v2("/v2/auth/session", { method: "POST", body: { token: "bad" }, fetchImpl: fetch401 }),
    ).rejects.toBeInstanceOf(ApiError);
    expect(onUnauthorized).not.toHaveBeenCalled();

    // /v2/auth/session with query string also MUST NOT trigger onUnauthorized
    await expect(
      v2("/v2/auth/session?x=1", { method: "POST", body: { token: "bad" }, fetchImpl: fetch401 }),
    ).rejects.toBeInstanceOf(ApiError);
    expect(onUnauthorized).not.toHaveBeenCalled();

    // Any other endpoint DOES trigger onUnauthorized
    await expect(
      v2("/v2/boot", { fetchImpl: fetch401 }),
    ).rejects.toBeInstanceOf(ApiError);
    expect(onUnauthorized).toHaveBeenCalledTimes(1);

    await expect(
      osd("/osd/health", { fetchImpl: fetch401 }),
    ).rejects.toBeInstanceOf(ApiError);
    expect(onUnauthorized).toHaveBeenCalledTimes(2);
  });

  it("NEVER auto-retries 412 precondition_failed", async () => {
    const fetch412 = vi.fn<FetchLike>(async () =>
      jsonResponse(
        {
          error: {
            code: "precondition_failed",
            message: "Resource changed; If-Match digest does not match.",
            detail: { current_sha256: "newsha" },
          },
        },
        { status: 412 },
      ),
    );

    await expect(
      v2("/v2/projects/p1/file?path=a.txt", {
        method: "PUT",
        raw: "updated",
        ifMatch: "oldsha",
        fetchImpl: fetch412,
      }),
    ).rejects.toMatchObject({
      status: 412,
      code: "precondition_failed",
      detail: { current_sha256: "newsha" },
    });
    expect(fetch412).toHaveBeenCalledTimes(1);
  });
});

describe("session launch-token auth", () => {
  let mockHash = "";
  let mockPathname = "/";
  let mockSearch = "";
  let replaceStateCalls: Array<[unknown, string, string]> = [];

  beforeEach(() => {
    resetSessionState();
    setUnauthorizedHandler(null);
    mockHash = "";
    mockPathname = "/projects/p1";
    mockSearch = "?tab=chat";
    replaceStateCalls = [];

    const mockWindow = {
      location: {
        get hash() {
          return mockHash;
        },
        get pathname() {
          return mockPathname;
        },
        get search() {
          return mockSearch;
        },
      },
      history: {
        replaceState(data: unknown, unused: string, url?: string | URL | null) {
          replaceStateCalls.push([data, unused, String(url ?? "")]);
          mockHash = "";
        },
      },
    };
    vi.stubGlobal("window", mockWindow);
  });

  afterEach(() => {
    resetSessionState();
    setUnauthorizedHandler(null);
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("takeLaunchToken scrubs #token=... synchronously and rejects short/invalid tokens", () => {
    mockHash = "#token=short123";
    expect(takeLaunchToken()).toBeNull();
    expect(replaceStateCalls).toHaveLength(0);

    mockHash = "#token=invalid!token_with_bangs_1234";
    expect(takeLaunchToken()).toBeNull();
    expect(replaceStateCalls).toHaveLength(0);

    const validTok = "LaunchToken_0123456789-abc";
    mockHash = `#token=${validTok}`;
    const extracted = takeLaunchToken();
    expect(extracted).toBe(validTok);
    expect(mockHash).toBe("");
    expect(replaceStateCalls).toEqual([[null, "", "/projects/p1?tab=chat"]]);

    // Second call returns null because hash was scrubbed
    expect(takeLaunchToken()).toBeNull();
  });

  it("scrubs hash BEFORE any await and shares single-flight across concurrent callers", async () => {
    const validTok = "SingleFlightToken_9876543210";
    mockHash = `#token=${validTok}`;

    let resolveExchange!: (resp: Response) => void;
    const exchangeGate = new Promise<Response>((r) => {
      resolveExchange = r;
    });

    const boot = makeBoot("boot-sf");
    const fetchMock = vi.fn<FetchLike>(async (url) => {
      if (url === "/v2/auth/session") {
        // Hash MUST already be scrubbed before the fetch even starts!
        expect(mockHash).toBe("");
        return exchangeGate;
      }
      if (url === "/v2/boot") {
        return jsonResponse(boot);
      }
      throw new Error(`unexpected url: ${url}`);
    });

    const p1 = ensureSession({ fetchImpl: fetchMock });
    // Synchronously scrubbed immediately after calling ensureSession(), before awaiting!
    expect(mockHash).toBe("");
    expect(replaceStateCalls).toHaveLength(1);

    const p2 = ensureSession({ fetchImpl: fetchMock });
    expect(p2).toBe(p1);

    resolveExchange(jsonResponse({ authenticated: true }));
    const [r1, r2] = await Promise.all([p1, p2]);

    expect(r1).toEqual({ status: "ready", boot });
    expect(r2).toEqual({ status: "ready", boot });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls.map((c) => c[0])).toEqual([
      "/v2/auth/session",
      "/v2/boot",
    ]);

    // Subsequent call uses cached boot until resetSessionState()
    const r3 = await ensureSession({ fetchImpl: fetchMock });
    expect(r3).toEqual({ status: "ready", boot });
    expect(fetchMock).toHaveBeenCalledTimes(2);

    resetSessionState();
    const r4 = await ensureSession({ fetchImpl: fetchMock });
    expect(r4).toEqual({ status: "ready", boot });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("swallows launch-token exchange error so an already-valid cookie succeeds on /v2/boot", async () => {
    mockHash = "#token=ReusedLaunchToken_1234567890";
    const onUnauthorized = vi.fn();
    setUnauthorizedHandler(onUnauthorized);

    const boot = makeBoot("boot-cookie");
    const fetchMock = vi.fn<FetchLike>(async (url) => {
      if (url === "/v2/auth/session") {
        return jsonResponse(
          { error: { code: "invalid_launch_token", message: "Already used." } },
          { status: 401 },
        );
      }
      if (url === "/v2/boot") {
        return jsonResponse(boot);
      }
      throw new Error(`unexpected url: ${url}`);
    });

    const result = await ensureSession({ fetchImpl: fetchMock });
    expect(result).toEqual({ status: "ready", boot });
    expect(onUnauthorized).not.toHaveBeenCalled();
  });

  it("returns signed_out when /v2/boot responds 401", async () => {
    const fetchMock = vi.fn<FetchLike>(async () =>
      jsonResponse(
        { error: { code: "unauthorized", message: "Sign in required." } },
        { status: 401 },
      ),
    );

    const result = await ensureSession({ fetchImpl: fetchMock });
    expect(result).toEqual({ status: "signed_out" });
  });
});
