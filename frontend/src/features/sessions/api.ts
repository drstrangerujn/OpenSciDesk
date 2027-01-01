/**
 * Sessions API facade re-exporting `ApiError` from `api/v2Client`.
 *
 * Retained as a compatibility surface while callers migrate directly to
 * `v2()` / `osd()` from `../../api/v2Client`.
 */

import { DEFAULT_API_TIMEOUT_MS, fetchWithTimeout } from "../../lib/http";
import { ApiError, osd, v2 } from "../../api/v2Client";

export { ApiError } from "../../api/v2Client";

/** Base prefix for v2 routes (replaces legacy versioned root). */
export const API = "/v2";

export function apiErrorText(e: unknown): string {
  const err = e as { message?: unknown; requestId?: unknown; code?: unknown } | null;
  const msg = err && err.message != null ? String(err.message) : String(e);
  if (err && err.requestId) return `${msg} [${String(err.requestId)}]`;
  if (err && typeof err.code === "string" && err.code && !err.code.startsWith("http_")) {
    return `${msg} (${err.code})`;
  }
  return msg;
}

const MUTATING = new Set(["POST", "PUT", "PATCH", "DELETE"]);

export async function api(p: string, o: RequestInit = {}, timeoutMs?: number): Promise<unknown> {
  if (typeof p !== "string" || p[0] !== "/" || p[1] === "/") {
    throw new Error("invalid api path");
  }
  const method = (o.method ?? "GET").toUpperCase();
  const headers = new Headers(o.headers);
  if (MUTATING.has(method) && !headers.has("X-OSD")) {
    headers.set("X-OSD", "1");
  }
  let body: unknown;
  let raw: BodyInit | undefined;
  if (o.body !== undefined && o.body !== null) {
    if (typeof o.body === "string") {
      try {
        body = JSON.parse(o.body) as unknown;
      } catch {
        raw = o.body;
      }
    } else {
      raw = o.body;
    }
  }
  if (p.startsWith("/v2/")) {
    const res = await v2(p as `/v2/${string}`, {
      method,
      headers,
      body,
      raw,
      signal: o.signal ?? undefined,
      timeoutMs,
    });
    return res.data;
  }
  if (p.startsWith("/osd/")) {
    const res = await osd(p as `/osd/${string}`, {
      method,
      headers,
      body,
      raw,
      signal: o.signal ?? undefined,
      timeoutMs,
    });
    return res.data;
  }
  if (!headers.has("content-type") && typeof o.body === "string") {
    headers.set("content-type", "application/json");
  }
  const r = await fetchWithTimeout(
    API + p,
    { ...o, method, headers, credentials: "same-origin" },
    timeoutMs ?? DEFAULT_API_TIMEOUT_MS,
  );
  const text = await r.text();
  let j: unknown = null;
  try {
    j = text ? JSON.parse(text) : null;
  } catch {
    j = text;
  }
  if (!r.ok) {
    const rec = j && typeof j === "object" ? (j as Record<string, unknown>) : null;
    const errObj =
      rec && rec.error && typeof rec.error === "object"
        ? (rec.error as Record<string, unknown>)
        : null;
    const code =
      typeof errObj?.code === "string"
        ? errObj.code
        : typeof rec?.code === "string"
          ? rec.code
          : `http_${r.status}`;
    const message =
      typeof errObj?.message === "string"
        ? errObj.message
        : typeof rec?.error === "string"
          ? rec.error
          : typeof rec?.detail === "string"
            ? rec.detail
            : `HTTP ${r.status}`;
    const detail =
      errObj?.detail && typeof errObj.detail === "object"
        ? (errObj.detail as Record<string, unknown>)
        : undefined;
    throw new ApiError(r.status, code, message, detail, j);
  }
  return j;
}
