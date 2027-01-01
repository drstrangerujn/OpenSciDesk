import { ApiError, v2, type FetchLike } from "./v2Client";
import type { BootPayload } from "./v2Types";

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
