import { DEFAULT_API_TIMEOUT_MS, fetchWithTimeout } from "../lib/http";

export type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

export type HttpMethod = "GET" | "HEAD" | "POST" | "PUT" | "PATCH" | "DELETE";

export interface V2Init {
  method?: HttpMethod | string;
  headers?: HeadersInit;
  /** JSON-serializable body. Ignored if `raw` is supplied. */
  body?: unknown;
  /** Raw `BodyInit` payload (Blob, ArrayBuffer, FormData, string, etc.). */
  raw?: BodyInit;
  /** Strong ETag value (quoted as `"sha"`, or `*`). Weak `W/` tags are rejected. */
  ifMatch?: string;
  /** Optional `Idempotency-Key` request header. */
  idempotencyKey?: string;
  signal?: AbortSignal;
  timeoutMs?: number;
  /** Optional fetch implementation override (primarily for tests). */
  fetchImpl?: FetchLike;
}

export interface V2Result<T> {
  data: T;
  status: number;
  etag: string | null;
  headers: Headers;
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly detail: Record<string, unknown> | undefined;
  readonly body: unknown;

  constructor(
    status: number,
    code: string,
    message: string,
    detail?: Record<string, unknown>,
    body?: unknown,
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.detail = detail;
    this.body = body;
  }
}

const MUTATING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

let unauthorizedHandler: (() => void) | null = null;
let bootCacheInvalidator: ((path: string) => void) | null = null;

/**
 * Register a global 401 handler (called on any 401 except `/v2/auth/session`).
 */
export function setUnauthorizedHandler(fn: (() => void) | null): void {
  unauthorizedHandler = fn;
}

/**
 * Register a hook invoked after any successful mutating `/v2/*` request so
 * one-shot boot hydration caches stay consistent without scattering calls.
 */
export function setBootCacheInvalidator(fn: ((path: string) => void) | null): void {
  bootCacheInvalidator = fn;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/**
 * Format a strong `If-Match` header value (`"sha"` or `*`).
 * Rejects empty values and weak `W/` tags per RFC 9110 §13.1.1.
 */
export function formatIfMatch(value: string): string {
  const trimmed = value.trim();
  if (!trimmed) {
    throw new Error("If-Match value must not be empty");
  }
  if (trimmed === "*") {
    return "*";
  }
  if (/^w\//i.test(trimmed)) {
    throw new Error("Weak ETag cannot be used for strong If-Match");
  }
  if (trimmed.length >= 2 && trimmed.startsWith('"') && trimmed.endsWith('"')) {
    const inner = trimmed.slice(1, -1).trim();
    if (!inner) {
      throw new Error("If-Match ETag must not be empty");
    }
    return `"${inner}"`;
  }
  return `"${trimmed.replace(/"/g, "")}"`;
}

/**
 * Extract a strong `ETag` digest from response headers, returning `null` for
 * absent, empty, malformed, or weak (`W/...`) tags.
 */
export function extractStrongEtag(headers: Headers): string | null {
  const raw = headers.get("etag");
  if (!raw) return null;
  const trimmed = raw.trim();
  if (!trimmed || /^w\//i.test(trimmed)) return null;
  if (trimmed.length >= 2 && trimmed.startsWith('"') && trimmed.endsWith('"')) {
    const inner = trimmed.slice(1, -1).trim();
    return inner || null;
  }
  return null;
}

function parseErrorEnvelope(
  status: number,
  body: unknown,
): { code: string; message: string; detail?: Record<string, unknown> } {
  const fallbackCode = `http_${status}`;
  const fallbackMessage = `HTTP ${status}`;

  if (isRecord(body)) {
    // 1. `/v2` standard envelope: { error: { code, message, detail? } }
    if (isRecord(body.error)) {
      const errObj = body.error;
      const code =
        typeof errObj.code === "string" && errObj.code.trim()
          ? errObj.code
          : fallbackCode;
      const message =
        typeof errObj.message === "string" && errObj.message.trim()
          ? errObj.message
          : fallbackMessage;
      const detail = isRecord(errObj.detail) ? errObj.detail : undefined;
      return { code, message, detail };
    }

    // 2. `/osd` error envelopes:
    //    { error: "...", code?: "..." } and { ok: false, error: "...", code?: "..." }
    if (typeof body.error === "string" && body.error.trim()) {
      const code =
        typeof body.code === "string" && body.code.trim()
          ? body.code
          : fallbackCode;
      const detail = isRecord(body.detail) ? body.detail : undefined;
      return { code, message: body.error, detail };
    }

    if (typeof body.message === "string" && body.message.trim()) {
      const code =
        typeof body.code === "string" && body.code.trim()
          ? body.code
          : fallbackCode;
      const detail = isRecord(body.detail) ? body.detail : undefined;
      return { code, message: body.message, detail };
    }
  }

  if (typeof body === "string" && body.trim()) {
    return { code: fallbackCode, message: body.trim() };
  }

  return { code: fallbackCode, message: fallbackMessage };
}

async function readBody(response: Response): Promise<unknown> {
  if (response.status === 204 || response.status === 304) {
    return undefined;
  }
  const text = await response.text();
  if (!text) return undefined;
  const contentType = (response.headers.get("content-type") ?? "").toLowerCase();
  if (!contentType || contentType.includes("json") || !response.ok) {
    try {
      return JSON.parse(text) as unknown;
    } catch {
      return text;
    }
  }
  return text;
}

function stripQuery(path: string): string {
  const idx = path.indexOf("?");
  return idx >= 0 ? path.slice(0, idx) : path;
}

async function request<T>(path: string, init: V2Init = {}): Promise<V2Result<T>> {
  const method = (init.method ?? "GET").toUpperCase();
  const headers = new Headers(init.headers);

  if (MUTATING_METHODS.has(method)) {
    headers.set("X-OSD", "1");
  }

  if (init.ifMatch !== undefined) {
    headers.set("If-Match", formatIfMatch(init.ifMatch));
  }

  if (init.idempotencyKey !== undefined && init.idempotencyKey !== "") {
    headers.set("Idempotency-Key", init.idempotencyKey);
  }

  let fetchBody: BodyInit | undefined;
  if (init.raw !== undefined) {
    fetchBody = init.raw;
  } else if (init.body !== undefined) {
    fetchBody = JSON.stringify(init.body);
    if (!headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }
  }

  // Never auto-retry any status (especially 412 precondition_failed).
  const response = await fetchWithTimeout(
    path,
    {
      method,
      headers,
      body: fetchBody,
      credentials: "same-origin",
      signal: init.signal,
    },
    init.timeoutMs ?? DEFAULT_API_TIMEOUT_MS,
    init.fetchImpl,
  );

  const parsed = await readBody(response);

  if (!response.ok) {
    const { code, message, detail } = parseErrorEnvelope(response.status, parsed);
    if (response.status === 401 && stripQuery(path) !== "/v2/auth/session") {
      try {
        unauthorizedHandler?.();
      } catch {
        // Never suppress the ApiError if an observer throws.
      }
    }
    throw new ApiError(response.status, code, message, detail, parsed);
  }

  if (MUTATING_METHODS.has(method)) {
    try {
      bootCacheInvalidator?.(stripQuery(path));
    } catch {
      // Never fail a successful mutation on cache-invalidation hooks.
    }
  }

  return {
    data: parsed as T,
    status: response.status,
    etag: extractStrongEtag(response.headers),
    headers: response.headers,
  };
}

/**
 * Issue a same-origin `/v2/*` daemon API request with CSRF header, strong ETag
 * handling, and structured `ApiError` parsing.
 */
export function v2<T = unknown>(
  path: `/v2/${string}`,
  init?: V2Init,
): Promise<V2Result<T>> {
  return request<T>(path, init);
}

/**
 * Issue a same-origin `/osd/*` compatibility API request with CSRF header and
 * `/osd` error-shape parsing.
 */
export function osd<T = unknown>(
  path: `/osd/${string}`,
  init?: V2Init,
): Promise<V2Result<T>> {
  return request<T>(path, init);
}
