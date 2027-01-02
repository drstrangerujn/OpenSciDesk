import { ApiError, setBootCacheInvalidator, v2, type FetchLike, type V2Result } from "./v2Client";
import type { BootPayload, ProjectRow } from "./v2Types";

export type SessionResult =
  | { status: "ready"; boot: BootPayload }
  | { status: "signed_out" };

export interface EnsureSessionOptions {
  fetchImpl?: FetchLike;
  timeoutMs?: number;
}

const LAUNCH_TOKEN_RE = /(?:^#|&)token=([A-Za-z0-9_-]{16,})(?:&|$)/;

let inFlight: Promise<SessionResult> | null = null;
let cachedBoot: BootPayload | null = null;
let bootSettings: Record<string, unknown> | null = null;
let bootSettingsClearScheduled = false;
let bootProjects: ProjectRow[] | null = null;
let providersInFlight: Promise<V2Result<unknown>> | null = null;
let providersInFlightFetch: unknown = null;
let chatgptPlanInFlight: Promise<V2Result<unknown>> | null = null;
let chatgptPlanInFlightFetch: unknown = null;

/**
 * Clear one-shot boot hydration caches (all, or selectively by mutated path).
 */
export function invalidateBootCaches(path?: string): void {
  if (!path) {
    bootSettings = null;
    bootSettingsClearScheduled = false;
    bootProjects = null;
    providersInFlight = null;
    providersInFlightFetch = null;
    chatgptPlanInFlight = null;
    chatgptPlanInFlightFetch = null;
    return;
  }
  if (path === "/v2/settings" || path.startsWith("/v2/credentials") || path.startsWith("/v2/auth/chatgpt-plan")) {
    bootSettings = null;
    bootSettingsClearScheduled = false;
    providersInFlight = null;
    providersInFlightFetch = null;
    chatgptPlanInFlight = null;
    chatgptPlanInFlightFetch = null;
  }
  if (path === "/v2/providers" || path.startsWith("/v2/providers/")) {
    providersInFlight = null;
    providersInFlightFetch = null;
  }
  if (path === "/v2/projects" || path.startsWith("/v2/projects/")) {
    bootProjects = null;
  }
}

setBootCacheInvalidator(invalidateBootCaches);

/**
 * Read `/v2/boot` settings for concurrent same-tick boot consumers (`loadModels`,
 * `fetchOnboarding`), clearing via microtask so every later call fetches fresh.
 */
export function consumeBootSettings(): Record<string, unknown> | null {
  if (bootSettings === null) return null;
  const snapshot = bootSettings;
  if (!bootSettingsClearScheduled) {
    bootSettingsClearScheduled = true;
    queueMicrotask(() => {
      bootSettings = null;
      bootSettingsClearScheduled = false;
    });
  }
  return snapshot;
}

/**
 * Strictly one-shot read of `/v2/boot` unarchived projects for initial unfiltered
 * `loadProjects()` calls.
 */
export function consumeBootProjects(): ProjectRow[] | null {
  if (bootProjects === null) return null;
  const snapshot = bootProjects;
  bootProjects = null;
  return snapshot;
}

/**
 * In-flight-only deduplication for `GET /v2/providers` so concurrent boot
 * consumers share a single network round-trip; cleared immediately on settle.
 */
export function fetchProvidersShared<T = unknown>(): Promise<V2Result<T>> {
  const currentFetch = typeof globalThis.fetch === "function" ? globalThis.fetch : null;
  if (providersInFlight !== null && providersInFlightFetch === currentFetch) {
    return providersInFlight as Promise<V2Result<T>>;
  }
  const p = v2<T>("/v2/providers").finally(() => {
    if (providersInFlight === p) {
      providersInFlight = null;
      providersInFlightFetch = null;
    }
  });
  providersInFlight = p as Promise<V2Result<unknown>>;
  providersInFlightFetch = currentFetch;
  return p;
}

/**
 * In-flight-only deduplication for non-refresh `GET /v2/auth/chatgpt-plan`.
 * `refresh=true` bypasses dedupe and clears any stale non-refresh entry.
 */
export function fetchChatGPTPlanShared<T = unknown>(refresh = false): Promise<V2Result<T>> {
  if (refresh) {
    chatgptPlanInFlight = null;
    chatgptPlanInFlightFetch = null;
    return v2<T>("/v2/auth/chatgpt-plan?refresh=1");
  }
  const currentFetch = typeof globalThis.fetch === "function" ? globalThis.fetch : null;
  if (chatgptPlanInFlight !== null && chatgptPlanInFlightFetch === currentFetch) {
    return chatgptPlanInFlight as Promise<V2Result<T>>;
  }
  const p = v2<T>("/v2/auth/chatgpt-plan").finally(() => {
    if (chatgptPlanInFlight === p) {
      chatgptPlanInFlight = null;
      chatgptPlanInFlightFetch = null;
    }
  });
  chatgptPlanInFlight = p as Promise<V2Result<unknown>>;
  chatgptPlanInFlightFetch = currentFetch;
  return p;
}

/**
 * Extract `#token=...` from `window.location.hash` and scrub it immediately
 * via `history.replaceState` BEFORE any `await` or network call.
 */
export function takeLaunchToken(): string | null {
  if (typeof window === "undefined" || !window.location) {
    return null;
  }
  const hash = window.location.hash ?? "";
  if (!hash) return null;

  const match = LAUNCH_TOKEN_RE.exec(hash);
  const token = match?.[1];
  if (!token) return null;

  const cleanUrl = `${window.location.pathname ?? ""}${window.location.search ?? ""}`;
  try {
    window.history?.replaceState?.(null, "", cleanUrl);
  } catch {
    // Non-browser or restricted history environment; still return extracted token.
  }
  return token;
}

/**
 * Reset cached session state and any in-flight single-flight promise.
 * Call after sign-out / 401 before invoking `ensureSession()` again.
 */
export function resetSessionState(): void {
  inFlight = null;
  cachedBoot = null;
  invalidateBootCaches();
}

async function runEnsureSession(
  token: string | null,
  opts: EnsureSessionOptions,
): Promise<SessionResult> {
  if (token) {
    try {
      await v2<{ authenticated: boolean }>("/v2/auth/session", {
        method: "POST",
        body: { token },
        fetchImpl: opts.fetchImpl,
        timeoutMs: opts.timeoutMs,
      });
    } catch {
      // Swallow exchange errors (e.g. reused/expired launch token) so an
      // already-valid session cookie can still succeed on GET /v2/boot.
    }
  }

  try {
    const res = await v2<BootPayload>("/v2/boot", {
      fetchImpl: opts.fetchImpl,
      timeoutMs: opts.timeoutMs,
    });
    cachedBoot = res.data;
    bootSettings =
      res.data && typeof res.data.settings === "object" && res.data.settings !== null && !Array.isArray(res.data.settings)
        ? res.data.settings
        : null;
    bootSettingsClearScheduled = false;
    bootProjects = Array.isArray(res.data?.projects) ? res.data.projects : null;
    return { status: "ready", boot: res.data };
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) {
      return { status: "signed_out" };
    }
    throw err;
  }
}

/**
 * Single-flight session bootstrap:
 * 1. Synchronously extracts & scrubs any `#token=...` from `location.hash`.
 * 2. Exchanges it via `POST /v2/auth/session` (ignoring exchange failure).
 * 3. Fetches `GET /v2/boot` and returns `{ status: "ready", boot }` or `{ status: "signed_out" }`.
 */
export function ensureSession(
  opts: EnsureSessionOptions = {},
): Promise<SessionResult> {
  if (cachedBoot !== null) {
    return Promise.resolve({ status: "ready", boot: cachedBoot });
  }
  if (inFlight !== null) {
    return inFlight;
  }
  // Scrub launch token synchronously before yielding to any microtask/await.
  const token = takeLaunchToken();
  const promise = runEnsureSession(token, opts).finally(() => {
    if (inFlight === promise) {
      inFlight = null;
    }
  });
  inFlight = promise;
  return promise;
}
