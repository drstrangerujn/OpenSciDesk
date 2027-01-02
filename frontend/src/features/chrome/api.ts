/**
 * Same-origin JSON helper. Port of app.js:84-119.
 * Lives in this lane so upload / notes / palette do not wait on a shared client.
 */

import { fetchWithTimeout } from "../../lib/http";

export const API = "/v2";

const MUTATING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

function resolveChromeUrl(p: string): string {
  if (p.startsWith("/v2/") || p === "/v2" || p.startsWith("/osd/") || p === "/osd") {
    return p;
  }
  return API + p;
}

export class ApiError extends Error {
  code: string;
  status: number;
  requestId: string;
  body: unknown;

  constructor(body: Record<string, unknown> | null, httpStatus: number) {
    const nested =
      body && body.error && typeof body.error === "object" && !Array.isArray(body.error)
        ? (body.error as Record<string, unknown>)
        : null;
    const errorText =
      (nested && typeof nested.message === "string" && nested.message) ||
      (body && typeof body.error === "string" && body.error) ||
      (body && typeof body.detail === "string" && body.detail) ||
      (body && typeof body.message === "string" && body.message) ||
      "HTTP " + httpStatus;
    super(String(errorText));
    this.name = "ApiError";
    this.code =
      nested && nested.code != null
        ? String(nested.code)
        : String((body && body.code) || "");
    this.status = Number((body && body.status) || httpStatus);
    this.requestId = String((body && body.request_id) || "");
    this.body = body;
  }
}

export function apiErrorText(e: unknown): string {
  const err = e as { message?: string; requestId?: string };
  const msg = err && err.message ? String(err.message) : String(e);
  return err && err.requestId ? `${msg} [${err.requestId}]` : msg;
}

export async function api(path: string, opts: RequestInit = {}, timeoutMs?: number): Promise<unknown> {
  if (typeof path !== "string" || path[0] !== "/" || path[1] === "/") {
    throw new Error("invalid api path");
  }
  const method = String(opts.method || "GET").toUpperCase();
  const headers: Record<string, string> = {
    "content-type": "application/json",
    ...(MUTATING_METHODS.has(method) ? { "X-OSD": "1" } : {}),
    ...(opts.headers && !(opts.headers instanceof Headers) && !Array.isArray(opts.headers)
      ? (opts.headers as Record<string, string>)
      : {}),
  };
  const r = await fetchWithTimeout(resolveChromeUrl(path), {
    credentials: "same-origin",
    ...opts,
    headers,
  }, timeoutMs);
  const text = await r.text();
  let parsed: unknown = null;
  try {
    parsed = text ? JSON.parse(text) : null;
  } catch {
    parsed = text;
  }
  if (!r.ok) {
    const body =
      parsed && typeof parsed === "object"
        ? (parsed as Record<string, unknown>)
        : { error: parsed };
    throw new ApiError(body, r.status);
  }
  return parsed;
}
