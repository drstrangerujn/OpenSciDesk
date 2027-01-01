import { extractStrongEtag, formatIfMatch } from "../../api/v2Client";
import { isReady } from "../../compat/stub";
import { t } from "../../i18n/runtime";
import {
  FILES_MAX_PAGE_SIZE,
  FILES_PAGE_SIZE,
  type ArtifactIndexPage,
  type ArtifactRow,
  type ArtifactVersionRow,
} from "./types";

export const API = "/v2";

const MUTATING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

export type FetchFn = (input: string, init?: RequestInit) => Promise<Response>;

let fetchImpl: FetchFn | null = null;

export function setArtifactsFetch(fn: FetchFn | null): void {
  fetchImpl = fn;
}

export function artifactsFetch(input: string, init?: RequestInit): Promise<Response> {
  const impl = fetchImpl ?? (globalThis as { fetch?: FetchFn }).fetch;
  if (!impl) return Promise.reject(new Error("fetch is not available"));
  return impl(input, init);
}

/** Structured HTTP error supporting `/v2` `{error:{code,message,detail}}` and `/osd` `{error,code}`. */
export class ApiError extends Error {
  code: string;
  status: number;
  requestId: string;
  detail: Record<string, unknown> | undefined;
  body: unknown;
  constructor(body: unknown, httpStatus: number) {
    const rec = body && typeof body === "object" && !Array.isArray(body) ? (body as Record<string, unknown>) : null;
    const nested =
      rec && rec.error && typeof rec.error === "object" && !Array.isArray(rec.error)
        ? (rec.error as Record<string, unknown>)
        : null;
    const message =
      (nested && typeof nested.message === "string" && nested.message) ||
      (rec && typeof rec.error === "string" && rec.error) ||
      (rec && typeof rec.detail === "string" && rec.detail) ||
      (rec && typeof rec.message === "string" && rec.message) ||
      "HTTP " + httpStatus;
    super(String(message));
    this.name = "ApiError";
    this.code =
      nested && nested.code != null
        ? String(nested.code)
        : rec && rec.code != null
          ? String(rec.code)
          : "";
    this.status = rec && typeof rec.status === "number" ? Number(rec.status) : httpStatus;
    this.requestId = rec && rec.request_id != null ? String(rec.request_id) : "";
    this.detail =
      nested && nested.detail && typeof nested.detail === "object" && !Array.isArray(nested.detail)
        ? (nested.detail as Record<string, unknown>)
        : undefined;
    this.body = body;
  }
}

/** app.js:107-109 */
export function apiErrorText(e: unknown): string {
  const err = e as { message?: unknown; requestId?: unknown } | null;
  const msg = err && err.message != null ? String(err.message) : String(e);
  return err && err.requestId ? `${msg} [${err.requestId}]` : msg;
}

export const API_TIMEOUT_MS = 20_000;

/**
 * app.js:111-118. `p` must be an internal same-origin API path.
 * A caller-provided signal owns cancellation; otherwise requests get a default
 * 20 s timeout so a stalled daemon cannot leave the UI waiting forever.
 */
function resolveApiUrl(p: string): string {
  if (p.startsWith("/v2/") || p === "/v2" || p.startsWith("/osd/") || p === "/osd") {
    return p;
  }
  return API + p;
}

export async function api(p: string, o: RequestInit = {}): Promise<unknown> {
  if (typeof p !== "string" || p[0] !== "/" || p[1] === "/") {
    throw new Error("invalid api path");
  }
  let signal = o.signal;
  let timer: ReturnType<typeof setTimeout> | null = null;
  if (!signal) {
    if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
      try {
        signal = AbortSignal.timeout(API_TIMEOUT_MS);
      } catch {
        signal = undefined;
      }
    }
    if (!signal) {
      const controller = new AbortController();
      timer = setTimeout(() => controller.abort(), API_TIMEOUT_MS);
      signal = controller.signal;
    }
  }
  const method = String(o.method || "GET").toUpperCase();
  const headers = new Headers(o.headers);
  if (!headers.has("content-type") && o.body !== undefined) {
    headers.set("content-type", "application/json");
  }
  if (MUTATING_METHODS.has(method)) {
    headers.set("X-OSD", "1");
  }
  try {
    const r = await artifactsFetch(resolveApiUrl(p), {
      credentials: "same-origin",
      ...o,
      headers,
      ...(signal ? { signal } : {}),
    });
    const text = await r.text();
    let j: unknown = null;
    try {
      j = text ? JSON.parse(text) : null;
    } catch {
      j = text;
    }
    if (!r.ok) throw new ApiError(j, r.status);
    return j;
  } finally {
    if (timer != null) clearTimeout(timer);
  }
}

export function normalizeArtifactRow(rec: Record<string, unknown>): ArtifactRow | null {
  const id = rec.id || rec.artifact_id;
  if (id == null || id === "") return null;
  const verObj =
    rec.version && typeof rec.version === "object" && !Array.isArray(rec.version)
      ? (rec.version as Record<string, unknown>)
      : null;
  const filename =
    (typeof rec.filename === "string" && rec.filename) ||
    (typeof rec.path === "string" && rec.path) ||
    (typeof rec.title === "string" && rec.title) ||
    null;
  const versionId =
    (typeof rec.version_id === "string" && rec.version_id) ||
    (typeof rec.latest_version_id === "string" && rec.latest_version_id) ||
    (verObj && typeof verObj.id === "string" ? verObj.id : null);
  const checksum =
    (typeof rec.checksum === "string" && rec.checksum) ||
    (typeof rec.latest_sha256 === "string" && rec.latest_sha256) ||
    (verObj && typeof verObj.sha256 === "string" ? verObj.sha256 : null);
  const contentType =
    (typeof rec.content_type === "string" && rec.content_type) ||
    (typeof rec.latest_mime === "string" && rec.latest_mime) ||
    (verObj && typeof verObj.mime === "string" ? verObj.mime : null);
  const producingCellId =
    (typeof rec.producing_cell_id === "string" && rec.producing_cell_id) ||
    (typeof rec.latest_run_id === "string" && rec.latest_run_id) ||
    (verObj && typeof verObj.run_id === "string" ? verObj.run_id : null);
  return {
    ...rec,
    id: String(id),
    ...(filename != null ? { filename } : {}),
    ...(versionId != null ? { version_id: versionId, latest_version_id: (rec.latest_version_id as string | undefined) ?? versionId } : {}),
    ...(checksum != null ? { checksum } : {}),
    ...(contentType != null ? { content_type: contentType } : {}),
    ...(producingCellId != null ? { producing_cell_id: producingCellId } : {}),
  } as ArtifactRow;
}

export function asArtifactList(value: unknown): ArtifactRow[] {
  const source = Array.isArray(value)
    ? value
    : value && typeof value === "object" && Array.isArray((value as { items?: unknown }).items)
      ? ((value as { items: unknown[] }).items)
      : value && typeof value === "object" && Array.isArray((value as { artifacts?: unknown }).artifacts)
        ? ((value as { artifacts: unknown[] }).artifacts)
        : [];
  const rows: ArtifactRow[] = [];
  for (const item of source) {
    if (!item || typeof item !== "object") continue;
    const normalized = normalizeArtifactRow(item as Record<string, unknown>);
    if (normalized) rows.push(normalized);
  }
  return rows;
}

export type ArtifactIndexQuery = {
  q?: string;
  contentType?: string;
  origin?: string;
  cursor?: string | null;
  limit?: number;
  signal?: AbortSignal;
};

export function clampIndexLimit(limit: number | undefined): number {
  if (limit == null || !Number.isFinite(limit) || limit < 1) return FILES_PAGE_SIZE;
  return Math.min(Math.max(1, Math.floor(limit)), FILES_MAX_PAGE_SIZE);
}

/**
 * Fetch project artifacts via `GET /v2/projects/{pid}/artifacts` and apply
 * optional search/type/origin filtering + cursor slicing.
 */
export async function fetchArtifactIndexPage(
  pid: string,
  query: ArtifactIndexQuery = {},
): Promise<ArtifactIndexPage> {
  const limit = clampIndexLimit(query.limit);
  const params = new URLSearchParams();
  if (query.q) params.set("q", query.q);
  if (query.contentType) params.set("content_type", query.contentType);
  if (query.origin) params.set("origin", query.origin);
  if (query.cursor) params.set("cursor", query.cursor);
  params.set("limit", String(limit));
  const init: RequestInit = {};
  if (query.signal) init.signal = query.signal;
  const body = await api(`/v2/projects/${encodeURIComponent(pid)}/artifacts?${params.toString()}`, init);
  if (!body || typeof body !== "object") {
    return { artifacts: [], next_cursor: null, has_more: false };
  }
  const rec = body as Record<string, unknown>;
  const hasServerPagination =
    rec.next_cursor !== undefined ||
    rec.has_more !== undefined ||
    (rec.next !== undefined && rec.next !== null);
  let rows = asArtifactList(rec);
  if (!hasServerPagination) {
    const q = (query.q || "").trim().toLowerCase();
    const ct = (query.contentType || "").trim().toLowerCase();
    if (q || ct || query.origin) {
      rows = rows.filter((row) => {
        if (q && !String(row.filename || row.id).toLowerCase().includes(q)) return false;
        if (ct && !String(row.content_type || "").toLowerCase().includes(ct)) return false;
        if (query.origin === "uploaded" && !row.is_user_upload) return false;
        if (query.origin === "generated" && row.is_user_upload) return false;
        return true;
      });
    }
    const offset = query.cursor ? Math.max(0, Number.parseInt(query.cursor, 10) || 0) : 0;
    const slice = rows.slice(offset, offset + limit);
    const hasMore = offset + slice.length < rows.length;
    return {
      artifacts: slice,
      next_cursor: hasMore ? String(offset + slice.length) : null,
      has_more: hasMore,
    };
  }
  const serverNext = rec.next_cursor ?? rec.next ?? null;
  return {
    artifacts: rows,
    next_cursor: serverNext == null ? null : String(serverNext),
    has_more: typeof rec.has_more === "boolean" ? rec.has_more : serverNext != null,
  };
}

export function asVersionList(value: unknown): ArtifactVersionRow[] {
  if (!value || typeof value !== "object") return [];
  const recObj = value as { items?: unknown; versions?: unknown };
  const raw = Array.isArray(recObj.items)
    ? recObj.items
    : Array.isArray(recObj.versions)
      ? recObj.versions
      : null;
  if (!raw) return [];
  const rows: ArtifactVersionRow[] = [];
  let maxVersionNo = -1;
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const rec = item as Record<string, unknown>;
    const vid =
      typeof rec.version_id === "string" && rec.version_id
        ? rec.version_id
        : typeof rec.id === "string" && rec.id
          ? rec.id
          : "";
    if (!vid) continue;
    const ordinal =
      typeof rec.ordinal === "number"
        ? rec.ordinal
        : typeof rec.version_no === "number"
          ? rec.version_no
          : undefined;
    if (ordinal != null && ordinal > maxVersionNo) maxVersionNo = ordinal;
    const row: ArtifactVersionRow = { version_id: vid };
    if (typeof rec.filename === "string") row.filename = rec.filename;
    else if (rec.filename === null) row.filename = null;
    if (ordinal != null) row.ordinal = ordinal;
    if (typeof rec.is_latest === "boolean") row.is_latest = rec.is_latest;
    if (typeof rec.size_bytes === "number") row.size_bytes = rec.size_bytes;
    else if (rec.size_bytes === null) row.size_bytes = null;
    if (typeof rec.content_type === "string") row.content_type = rec.content_type;
    else if (typeof rec.mime === "string") row.content_type = rec.mime;
    if (typeof rec.checksum === "string") row.checksum = rec.checksum;
    else if (typeof rec.sha256 === "string") row.checksum = rec.sha256;
    if (typeof rec.producing_cell_id === "string") row.producing_cell_id = rec.producing_cell_id;
    else if (typeof rec.run_id === "string") row.producing_cell_id = rec.run_id;
    if (rec.created_at != null) row.created_at = String(rec.created_at);
    rows.push(row);
  }
  if (rows.length && rows.every((r) => r.is_latest === undefined)) {
    const latestIdx =
      maxVersionNo >= 0
        ? rows.findIndex((r) => r.ordinal === maxVersionNo)
        : rows.length - 1;
    if (latestIdx >= 0) {
      rows.forEach((r, idx) => {
        r.is_latest = idx === latestIdx;
      });
    }
  }
  return rows;
}

export async function restoreArtifactVersion(aid: string, versionNo: number): Promise<ArtifactVersionRow> {
  const res = await api(`/v2/artifacts/${encodeURIComponent(aid)}/restore`, {
    method: "POST",
    body: JSON.stringify({ version_no: versionNo }),
  });
  const list = asVersionList({ items: [res] });
  if (!list[0]) throw new Error("invalid restored artifact version");
  return list[0];
}

export async function readProjectFile(
  pid: string,
  path: string,
  signal?: AbortSignal,
): Promise<{ text: string; etag: string | null }> {
  const response = await artifactsFetch(
    `/v2/projects/${encodeURIComponent(pid)}/file?path=${encodeURIComponent(path)}`,
    { credentials: "same-origin", signal },
  );
  const text = await response.text();
  if (!response.ok) {
    let parsed: unknown = text;
    try {
      parsed = text ? JSON.parse(text) : null;
    } catch {
      /* keep raw text */
    }
    throw new ApiError(parsed, response.status);
  }
  const etag = extractStrongEtag(response.headers) || response.headers.get("x-file-sha256") || null;
  return { text, etag };
}

/**
 * Write a workspace file via `PUT /v2/projects/{pid}/file?path=...` with strong
 * `If-Match`. NEVER auto-retries 412 precondition_failed.
 */
export async function writeProjectFile(
  pid: string,
  path: string,
  content: string,
  ifMatch?: string,
): Promise<{ path: string; size: number; sha256: string; etag: string | null }> {
  const headers = new Headers({ "X-OSD": "1", "Content-Type": "text/plain; charset=utf-8" });
  if (ifMatch !== undefined) {
    headers.set("If-Match", formatIfMatch(ifMatch));
  }
  const response = await artifactsFetch(
    `/v2/projects/${encodeURIComponent(pid)}/file?path=${encodeURIComponent(path)}`,
    {
      method: "PUT",
      credentials: "same-origin",
      headers,
      body: content,
    },
  );
  const text = await response.text();
  let parsed: unknown = null;
  try {
    parsed = text ? JSON.parse(text) : null;
  } catch {
    parsed = text;
  }
  if (!response.ok) {
    throw new ApiError(parsed, response.status);
  }
  const rec = parsed && typeof parsed === "object" ? (parsed as Record<string, unknown>) : {};
  const etag = extractStrongEtag(response.headers) || (typeof rec.sha256 === "string" ? rec.sha256 : null);
  return {
    path: typeof rec.path === "string" ? rec.path : path,
    size: typeof rec.size === "number" ? rec.size : new TextEncoder().encode(content).byteLength,
    sha256: typeof rec.sha256 === "string" ? rec.sha256 : etag || "",
    etag,
  };
}

/** app.js:12919 */
export function bytes(b: number | null | undefined): string {
  b = b || 0;
  if (b < 1024) return b + " B";
  if (b < 1048576) return (b / 1024).toFixed(1) + " KB";
  return (b / 1048576).toFixed(1) + " MB";
}

/** Characters `controlDense` samples. */
const CONTROL_SAMPLE = 4096;
/** Shortest unbroken `[A-Za-z0-9+/=]` run that can be an encoded blob. */
const BLOB_RUN = 1200;
/** Consecutive `\xNN` escapes that make an escape dump. */
const ESCAPE_RUN = 400;
/**
 * Characters examined for blobs and escape dumps. A kernel stream is capped at
 * 1,000,000 characters plus a truncation marker (MAX_OUTPUT_CHARS in
 * `openai4s/kernel/protocol.py`), so every cell output is judged whole; a
 * longer file is judged by its first MiB, well past the 300,000 characters
 * its text preview shows before "Show complete text".
 */
export const BINARY_SCAN_LIMIT = 1 << 20;

function isHexDigit(c: number): boolean {
  return (c >= 48 && c <= 57) || (c >= 65 && c <= 70) || (c >= 97 && c <= 102);
}

/**
 * One pass over the scan window for an encoded blob or an escape dump.
 *
 * This was `/[A-Za-z0-9+/=]{1200,}/` and `/(?:\\x[0-9a-fA-F]{2}){400,}/` over
 * the whole string, on every call -- once per streamed Notebook chunk. A run
 * shorter than the minimum made the engine retry from every start inside it,
 * so line-wrapped sequence output cost about a second per MiB.
 *
 * Length alone is not evidence of a blob: a protein or DNA sequence written
 * on one line is exactly such a run (a 1273-residue spike FASTA record).
 * Base64 of real bytes mixes both letter cases with digits, `+` and `/` --
 * 2.7-26% of its characters across random, float, integer and text payloads
 * -- while a sequence is letters, carrying at most a name's serial number or
 * a trailing length. A run counts only with both cases and that punctuation
 * at 1% or more of its length; a dump of zero bytes ("AAAA...") stays text,
 * as a poly-A tract must.
 */
type SpanScan = {
  /** Characters consumed so far. */
  at: number;
  run: number;
  upper: boolean;
  lower: boolean;
  marks: number;
  escapes: number;
  escapeEnd: number;
};

function newSpanScan(): SpanScan {
  return { at: 0, run: 0, upper: false, lower: false, marks: 0, escapes: 0, escapeEnd: -1 };
}

/** Advance `scan` to `to`, or return true at the first blob or escape dump. */
function scanSpan(s: string, scan: SpanScan, to: number): boolean {
  let { run, upper, lower, marks, escapes, escapeEnd } = scan;
  for (let i = scan.at; i < to; i++) {
    const c = s.charCodeAt(i);
    if (c >= 97 && c <= 122) lower = true;
    else if (c >= 65 && c <= 90) upper = true;
    else if ((c >= 48 && c <= 57) || c === 43 || c === 47) marks++;
    else if (c !== 61) {
      if (isBlobRun(run, upper, lower, marks)) return true;
      run = 0;
      upper = lower = false;
      marks = 0;
      if (c === 92 && s.charCodeAt(i + 1) === 120 && isHexDigit(s.charCodeAt(i + 2)) && isHexDigit(s.charCodeAt(i + 3))) {
        escapes = i === escapeEnd ? escapes + 1 : 1;
        if (escapes >= ESCAPE_RUN) return true;
        escapeEnd = i + 4;
      }
      continue;
    }
    run++;
  }
  scan.at = Math.max(scan.at, to);
  scan.run = run;
  scan.upper = upper;
  scan.lower = lower;
  scan.marks = marks;
  scan.escapes = escapes;
  scan.escapeEnd = escapeEnd;
  return false;
}

function isBlobRun(run: number, upper: boolean, lower: boolean, marks: number): boolean {
  return run >= BLOB_RUN && upper && lower && marks * 100 >= run;
}

/** Whether `s` holds such a span, given the part `scan` already consumed. */
function encodedSpan(s: string, scan: SpanScan = newSpanScan()): boolean {
  if (scanSpan(s, scan, Math.min(s.length, BINARY_SCAN_LIMIT))) return true;
  // The end of the window closes the run that reaches it.
  return isBlobRun(scan.run, scan.upper, scan.lower, scan.marks);
}

/**
 * Raw bytes decoded as text: control characters (other than tab, newline and
 * carriage return), DEL and U+FFFD over 12% of the first 4 KiB. This is the
 * whole test for JSON, whose long string values look like encoded blobs.
 */
export function controlDense(text: string): boolean {
  const sample = text.slice(0, CONTROL_SAMPLE);
  let ctrl = 0;
  for (let i = 0; i < sample.length; i++) {
    const c = sample.charCodeAt(i);
    if (c === 9 || c === 10 || c === 13) continue;
    if (c < 32 || c === 127 || c === 0xfffd) ctrl++;
  }
  return sample.length > 0 && ctrl / sample.length > 0.12;
}

/**
 * app.js:6055-6066. Heuristic: raw binary, a giant base64 blob, or a long
 * `\xNN` escape dump.
 */
export function looksBinary(s: string | null | undefined): boolean {
  if (!s) return false;
  return controlDense(s) || encodedSpan(s);
}

/**
 * `looksBinary` for one output that only grows: same answer, but each call
 * examines the added characters instead of the whole output, which a printing
 * cell repaints after every chunk. A shorter text starts over.
 */
export function growingOutputJudge(): (s: string) => boolean {
  let scan = newSpanScan();
  let found = false;
  let head: boolean | null = null;
  let length = 0;
  return (s) => {
    if (s.length < length) {
      scan = newSpanScan();
      found = false;
      head = null;
    }
    length = s.length;
    if (!s) return false;
    // `controlDense` reads the first 4 KiB, which later output cannot change.
    const dense = head ?? controlDense(s);
    if (s.length >= CONTROL_SAMPLE) head = dense;
    if (!found) {
      // An escape is four characters, so the last three are not settled yet:
      // consume up to them, then judge the rest on a copy.
      const settled = Math.min(s.length - 3, BINARY_SCAN_LIMIT);
      found = settled > scan.at && scanSpan(s, scan, settled);
    }
    return dense || found || encodedSpan(s, { ...scan });
  };
}

/** The element helper for this lane and islands/dom.ts. */
export function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  className?: string | null,
  text?: string | number | null,
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = String(text);
  return node;
}

export function svgElement(name: string, attrs?: Record<string, string | number>): SVGElement {
  const node = document.createElementNS("http://www.w3.org/2000/svg", name);
  if (attrs) {
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
  }
  return node;
}

const ICONS: Record<string, string> = {
  file: '<path d="M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2z"/><polyline points="14 2 14 8 20 8"/>',
  clock: '<circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/>',
  files:
    '<path d="M20 7h-3a2 2 0 0 1-2-2V2"/><path d="M9 18a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h7l4 4v10a2 2 0 0 1-2 2Z"/><path d="M3 7.6v12.8A1.6 1.6 0 0 0 4.6 22h9.8"/>',
  notebook:
    '<path d="M2 6h4"/><path d="M2 10h4"/><path d="M2 14h4"/><path d="M2 18h4"/><rect width="16" height="20" x="4" y="2" rx="2"/><path d="M16 2v20"/>',
  x: '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
  "file-text":
    '<path d="M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2z"/><polyline points="14 2 14 8 20 8"/><line x1="16" x2="8" y1="13" y2="13"/><line x1="16" x2="8" y1="17" y2="17"/><line x1="10" x2="8" y1="9" y2="9"/>',
  table:
    '<path d="M9 3H5a2 2 0 0 0-2 2v4m6-6h10a2 2 0 0 1 2 2v4M9 3v18m0 0h10a2 2 0 0 0 2-2V9M9 21H5a2 2 0 0 1-2-2V9m0 0h18"/>',
  type: '<polyline points="4 7 4 4 20 4 20 7"/><line x1="9" x2="15" y1="20" y2="20"/><line x1="12" x2="12" y1="4" y2="20"/>',
  atom: '<circle cx="12" cy="12" r="1"/><path d="M20.2 20.2c2.04-2.03.02-7.36-4.5-11.9-4.54-4.52-9.87-6.54-11.9-4.5-2.04 2.03-.02 7.36 4.5 11.9 4.54 4.52 9.87 6.54 11.9 4.5Z"/><path d="M15.7 15.7c4.52-4.54 6.54-9.87 4.5-11.9-2.03-2.04-7.36-.02-11.9 4.5-4.52 4.54-6.54 9.87-4.5 11.9 2.03 2.04 7.36.02 11.9-4.5Z"/>',
  package:
    '<path d="M16.5 9.4 7.55 4.24"/><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/>',
  "alert-triangle":
    '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
  loader:
    '<path d="M12 2v4"/><path d="m16.2 7.8 2.9-2.9"/><path d="M18 12h4"/><path d="m16.2 16.2 2.9 2.9"/><path d="M12 18v4"/><path d="m4.9 19.1 2.9-2.9"/><path d="M2 12h4"/><path d="m4.9 4.9 2.9 2.9"/>',
};

export function icon(name: string, size = 16): string {
  const path = ICONS[name] || ICONS.file || "";
  return `<svg class="ic-svg" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${path}</svg>`;
}

export function iconEl(name: string, size = 16, extraClass?: string): HTMLElement {
  const span = el("span", extraClass ? "ic " + extraClass : "ic");
  span.innerHTML = icon(name, size);
  return span;
}

type HostWindow = Record<string, unknown> & {
  t?: (key: string, ...args: unknown[]) => string;
};

export function hostWindow(): HostWindow {
  return globalThis as unknown as HostWindow;
}

/** Call a later-lane window export. Stubs are functions; `isReady` is the only gate. */
export function callWindow(name: string, ...args: unknown[]): unknown {
  const fn = hostWindow()[name];
  if (!isReady(fn)) return undefined;
  return (fn as (...a: unknown[]) => unknown)(...args);
}

export function translate(key: string, ...args: unknown[]): string {
  const fromWindow = hostWindow().t;
  if (isReady(fromWindow)) return fromWindow(key, ...args);
  return t(key, ...args);
}

/** F1: frozen preview read numbers. */
export const PREVIEW_READ_MAX_BYTES = 8 * 1024 * 1024;
export const THUMB_READ_MAX_BYTES = 256 * 1024;
export const THUMB_READ_CONCURRENCY = 4;
export const PREVIEW_READ_TIMEOUT_MS = 15_000;

/** Display limits stay frozen; A3 owns their truncation semantics. */
export const MARKDOWN_PREVIEW_CHARACTERS = 1_000_000;
export const CHEMISTRY_SOURCE_PREVIEW_CHARACTERS = 300_000;
export const LATEX_SOURCE_PREVIEW_CHARACTERS = 500_000;
export const MOLECULE_FALLBACK_PREVIEW_CHARACTERS = 8_000;
export const LEGACY_TABLE_PREVIEW_CHARACTERS = 300_000;
export const TEXT_SOURCE_PREVIEW_CHARACTERS = 300_000;

/** Why a bounded read stopped. HTTP and network failures are not read-budget failures. */
export type ArtifactReadKind = "too_large" | "timeout" | "aborted";

/** A read that the preview budget, its deadline, or its owner stopped. */
export class ArtifactReadError extends Error {
  kind: ArtifactReadKind;
  /** Byte budget the read was enforcing. */
  maxBytes: number;
  /** Bytes actually read from the response body before stopping. */
  bytes: number;
  constructor(
    kind: ArtifactReadKind,
    message: string,
    context: { maxBytes: number; bytes?: number },
  ) {
    super(message);
    this.name = "ArtifactReadError";
    this.kind = kind;
    this.maxBytes = context.maxBytes;
    this.bytes = context.bytes || 0;
  }
}

export type ArtifactReadOptions = {
  /** Byte budget; defaults to the main preview budget. */
  maxBytes?: number;
  /** Time from actually starting the request; defaults to PREVIEW_READ_TIMEOUT_MS. */
  timeoutMs?: number;
  /** Cancels the read when its view goes away or is replaced. */
  signal?: AbortSignal | null;
};

export type ArtifactPrefixRead = { text: string; truncated: boolean };

function isAbortError(error: unknown): boolean {
  const e = error as { name?: unknown } | null;
  if (e && e.name === "AbortError") return true;
  return error instanceof DOMException && error.name === "AbortError";
}

function parseContentLength(response: Response): number | null {
  const raw = response.headers.get("content-length");
  if (raw == null || raw === "") return null;
  const value = Number(raw.trim());
  return Number.isFinite(value) && value >= 0 ? Math.floor(value) : null;
}

function identityEncoding(response: Response): boolean {
  const encoding = (response.headers.get("content-encoding") || "").trim().toLowerCase();
  return encoding === "" || encoding === "identity";
}

async function cancelReader(
  reader: ReadableStreamDefaultReader<Uint8Array> | null,
): Promise<void> {
  if (!reader) return;
  try {
    await reader.cancel();
  } catch {
    /* already closed */
  }
}

/**
 * One streaming reader behind the text and byte entry points. The budget is
 * enforced on the bytes that actually arrive (after HTTP content decoding,
 * before UTF-8 decoding), so a missing, wrong or compressed Content-Length
 * cannot bypass it.
 *
 * Strict text (`prefix: false`, `binary: false`) returns only a complete file:
 * a parse result can never be a half document. Prefix mode stops at `maxBytes`,
 * cancels the transport and returns the prefix; an incomplete trailing UTF-8
 * sequence is dropped instead of decoded into U+FFFD. Strict bytes is the same
 * complete-or-reject rule for image and PDF previews, which cannot be decoded
 * from a cut-off prefix and must not be loaded through an unbounded element URL.
 */
function concatBytes(parts: Uint8Array[], total: number): Uint8Array {
  const out = new Uint8Array(total);
  let offset = 0;
  for (const part of parts) {
    out.set(part, offset);
    offset += part.byteLength;
  }
  return out;
}

async function readArtifactText(
  url: string,
  options: ArtifactReadOptions,
  prefix: boolean,
  binary = false,
  blobType: string | null = null,
): Promise<{ text: string; bytes: number; truncated: boolean; raw?: Uint8Array; parts?: Uint8Array[] }> {
  const requestedMax = options.maxBytes;
  const maxBytes =
    requestedMax != null && Number.isFinite(requestedMax) && requestedMax > 0
      ? Math.floor(requestedMax)
      : PREVIEW_READ_MAX_BYTES;
  const timeoutMs =
    options.timeoutMs != null && Number.isFinite(options.timeoutMs) && options.timeoutMs > 0
      ? Math.floor(options.timeoutMs)
      : PREVIEW_READ_TIMEOUT_MS;
  const external = options.signal || null;
  const controller = new AbortController();
  let timedOut = false;
  const onAbort = (): void => controller.abort();
  if (external) {
    if (external.aborted) controller.abort();
    else external.addEventListener("abort", onAbort, { once: true });
  }
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);
  const finish = (): void => {
    clearTimeout(timer);
    if (external) external.removeEventListener("abort", onAbort);
  };
  const stopReason = (): ArtifactReadError =>
    timedOut
      ? new ArtifactReadError("timeout", `artifact read timed out after ${timeoutMs} ms`, {
          maxBytes,
        })
      : new ArtifactReadError("aborted", "artifact read was aborted", { maxBytes });
  try {
    let response: Response;
    try {
      response = await artifactsFetch(url, { signal: controller.signal });
    } catch (error) {
      if (timedOut || controller.signal.aborted || isAbortError(error)) throw stopReason();
      // A transport failure is not a budget decision: let the caller report it
      // as a failed read with whatever detail it has.
      throw error;
    }
    // The HTTP status is checked before any body byte is interpreted.
    if (!response.ok) {
      try {
        await response.body?.cancel();
      } catch {
        /* already closed */
      }
      throw new ApiError(null, response.status);
    }
    const declared = parseContentLength(response);
    if (!prefix && declared !== null && declared > maxBytes) {
      // Trusted headers may only reject early; the streamed count below still
      // decides when they lie or are missing.
      try {
        await response.body?.cancel();
      } catch {
        /* already closed */
      }
      throw new ArtifactReadError(
        "too_large",
        `artifact is ${declared} bytes, over the ${maxBytes}-byte preview limit`,
        { maxBytes, bytes: 0 },
      );
    }
    const body = response.body;
    if (!body || typeof body.getReader !== "function") {
      // No readable stream: only a response whose size can be proven bounded
      // may fall back to Response.text(); otherwise automatic preview is refused.
      if (!prefix && identityEncoding(response) && declared !== null && declared <= maxBytes) {
        if (binary) {
          const raw = new Uint8Array(await response.arrayBuffer());
          if (raw.byteLength > maxBytes) {
            throw new ArtifactReadError(
              "too_large",
              `artifact exceeds the ${maxBytes}-byte preview limit`,
              { maxBytes, bytes: raw.byteLength },
            );
          }
          if (blobType != null) {
            return { text: "", bytes: raw.byteLength, truncated: false, parts: [raw] };
          }
          return { text: "", bytes: raw.byteLength, truncated: false, raw };
        }
        const text = await response.text();
        return { text, bytes: declared, truncated: false };
      }
      throw new ArtifactReadError(
        "too_large",
        "response size cannot be proven bounded; automatic preview refused",
        { maxBytes },
      );
    }
    const reader = body.getReader();
    const decoder = new TextDecoder();
    const parts: Uint8Array[] = [];
    let bytes = 0;
    let text = "";
    // A body read may stay pending forever on a stalled transport; racing the
    // abort signal turns the deadline/cancellation into a real stop even for a
    // stream that is not wired to the fetch's own abort handling.
    const stop = new Promise<"aborted">((resolve) => {
      if (controller.signal.aborted) resolve("aborted");
      else controller.signal.addEventListener("abort", () => resolve("aborted"), { once: true });
    });
    try {
      for (;;) {
        const pending = reader.read();
        pending.catch(() => {
          /* an aborted stream may reject after this read was abandoned */
        });
        const step = await Promise.race([pending, stop]);
        if (step === "aborted") {
          await cancelReader(reader);
          throw stopReason();
        }
        const { done, value } = step;
        if (done) {
          if (binary) {
            return blobType != null
              ? { text: "", bytes, truncated: false, parts }
              : { text: "", bytes, truncated: false, raw: concatBytes(parts, bytes) };
          }
          break;
        }
        if (!value || !value.byteLength) continue;
        if (binary) {
          const remaining = maxBytes - bytes;
          if (value.byteLength > remaining) {
            await cancelReader(reader);
            throw new ArtifactReadError(
              "too_large",
              `artifact exceeds the ${maxBytes}-byte preview limit`,
              { maxBytes, bytes: maxBytes },
            );
          }
          // Copy: the stream may reuse this buffer on the next pull.
          parts.push(value.slice());
          bytes += value.byteLength;
          continue;
        }
        const remaining = maxBytes - bytes;
        if (value.byteLength > remaining) {
          if (prefix) {
            if (remaining > 0) {
              text += decoder.decode(value.subarray(0, remaining), { stream: true });
              bytes += remaining;
            }
            // No final flush: an incomplete UTF-8 sequence at the cut is
            // dropped instead of becoming U+FFFD.
            await cancelReader(reader);
            return { text, bytes, truncated: true };
          }
          await cancelReader(reader);
          throw new ArtifactReadError(
            "too_large",
            `artifact exceeds the ${maxBytes}-byte preview limit`,
            { maxBytes, bytes: maxBytes },
          );
        }
        bytes += value.byteLength;
        text += decoder.decode(value, { stream: true });
        if (prefix && bytes >= maxBytes) {
          // Read exactly to the budget: stop and cancel without waiting for the
          // next chunk (which might be the rest of the file or a stall). An
          // identity body whose declared length is exactly what arrived is the
          // whole file, not a prefix of it.
          await cancelReader(reader);
          const whole = declared !== null && identityEncoding(response) && declared === bytes;
          return whole
            ? { text: text + decoder.decode(), bytes, truncated: false }
            : { text, bytes, truncated: true };
        }
      }
      text += decoder.decode();
      return { text, bytes, truncated: false };
    } catch (error) {
      if (error instanceof ArtifactReadError) throw error;
      await cancelReader(reader);
      if (timedOut || controller.signal.aborted || isAbortError(error)) throw stopReason();
      throw error;
    }
  } finally {
    finish();
  }
}

/**
 * Strict mode: the complete file inside the preview budget, or a rejection.
 * Structure parsers, Notebooks and result lists must use this so they can never
 * claim a half document is complete.
 */
export function fetchArtifactText(url: string, options: ArtifactReadOptions = {}): Promise<string> {
  return readArtifactText(url, options, false).then((read) => read.text);
}

/**
 * Strict bytes: the complete file inside the preview budget, or a rejection.
 * Image and PDF previews use this. A cut-off image is not a preview, and an
 * element `src` pointed at the artifact URL would download the whole file
 * with no budget and no cancel.
 */
export function readArtifactBytes(
  url: string,
  options: ArtifactReadOptions = {},
): Promise<Uint8Array> {
  return readArtifactText(url, options, false, true).then((read) => read.raw ?? new Uint8Array());
}

/**
 * Strict blob: same budget and streaming rules as readArtifactBytes, but the
 * chunk list becomes a Blob directly with no intermediate concatenated copy.
 */
export function readArtifactBlob(
  url: string,
  type: string,
  options: ArtifactReadOptions = {},
): Promise<Blob> {
  return readArtifactText(url, options, false, true, type).then((read) => {
    const parts = read.parts ?? (read.raw ? [read.raw] : []);
    return new Blob(parts as BlobPart[], { type });
  });
}

const previewObjectUrls = new Map<Element, Set<string>>();

function dropPreviewUrl(url: string): void {
  try {
    URL.revokeObjectURL(url);
  } catch {
    /* already revoked or unsupported */
  }
}

/** Forget every blob URL registered to `owner`. */
function revokePreviewOwner(owner: Element): void {
  const urls = previewObjectUrls.get(owner);
  if (!urls) return;
  for (const url of urls) dropPreviewUrl(url);
  previewObjectUrls.delete(owner);
}

/**
 * A repaint of `root` replaces the bytes it was showing. Blob URLs that belong
 * to another still-mounted preview (the dock while the modal opens, or the
 * reverse) stay valid.
 */
function revokePreviewUrlsWithin(root: Element): void {
  for (const owner of [...previewObjectUrls.keys()]) {
    if (owner === root || (typeof root.contains === "function" && root.contains(owner))) {
      revokePreviewOwner(owner);
    }
  }
}

/** A view that has left the document no longer needs the bytes it decoded. */
function revokeDetachedPreviewUrls(): void {
  for (const owner of [...previewObjectUrls.keys()]) {
    if (owner.isConnected === false) revokePreviewOwner(owner);
  }
}

/**
 * A blob URL for bytes this preview already bounded. `owner` is the element
 * that displays them; revoking is scoped to that element, not to every preview
 * on the page.
 */
export function previewObjectUrl(bytes: Uint8Array, type: string, owner: Element): string {
  const blob = new Blob([bytes], { type });
  const url = URL.createObjectURL(blob);
  const urls = previewObjectUrls.get(owner) ?? new Set<string>();
  urls.add(url);
  previewObjectUrls.set(owner, urls);
  return url;
}

/** image/* or application/pdf from the row, else a filename guess, else fallback. */
export function artifactMediaType(
  filename: string | null | undefined,
  contentType: string | null | undefined,
  fallback: string,
): string {
  const declared = String(contentType || "").split(";", 1)[0]?.trim().toLowerCase() || "";
  if (declared.startsWith("image/") || declared === "application/pdf") return declared;
  const name = String(filename || "").toLowerCase();
  if (name.endsWith(".svg")) return "image/svg+xml";
  if (name.endsWith(".png")) return "image/png";
  if (name.endsWith(".jpg") || name.endsWith(".jpeg")) return "image/jpeg";
  if (name.endsWith(".gif")) return "image/gif";
  if (name.endsWith(".webp")) return "image/webp";
  if (name.endsWith(".pdf")) return "application/pdf";
  return fallback;
}

/**
 * Prefix mode: the first `maxBytes` bytes (UTF-8 boundary respected) plus the
 * fact that the file continues. Only thumbnail previews may use this.
 */
export function readArtifactPrefix(
  url: string,
  options: { maxBytes: number; timeoutMs?: number; signal?: AbortSignal | null },
): Promise<ArtifactPrefixRead> {
  return readArtifactText(url, options, true).then(({ text, truncated }) => ({ text, truncated }));
}

/** True when a read stopped only because its view went away. */
export function isArtifactReadAborted(error: unknown): boolean {
  return error instanceof ArtifactReadError && error.kind === "aborted";
}

// The dock and fullscreen modal may both be mounted and loading. A controller
// belongs to one render root, never to whichever preview happened to open last.
const previewReads = new Map<Element, AbortController>();

/** Replace this container's read while keeping other mounted previews alive. */
export function beginPreviewRead(container: Element): AbortSignal {
  abortPreviewReads(container);
  abortDetachedPreviews();
  const controller = new AbortController();
  previewReads.set(container, controller);
  return controller.signal;
}

/** The signal of the render containing this renderer or island. */
export function previewReadSignal(container: Element): AbortSignal | undefined {
  for (const [root, controller] of previewReads) {
    if (root === container || root.contains?.(container)) return controller.signal;
  }
  return undefined;
}

/** Abort the read whose container has left the document (viewer closed/replaced). */
export function abortDetachedPreviews(): void {
  for (const [container, controller] of previewReads) {
    if (container.isConnected !== false) continue;
    controller.abort();
    previewReads.delete(container);
  }
  revokeDetachedPreviewUrls();
}

/** Close one view's reads/URLs. Omitting the root cleans up every preview. */
export function abortPreviewReads(root?: Element | null): void {
  if (root === null) return;
  for (const [container, controller] of previewReads) {
    if (root && root !== container && !root.contains?.(container)) continue;
    controller.abort();
    previewReads.delete(container);
  }
  if (root) revokePreviewUrlsWithin(root);
  else for (const owner of [...previewObjectUrls.keys()]) revokePreviewOwner(owner);
  revokeDetachedPreviewUrls();
}

export function isApiStatus(e: unknown, status: number, code?: string): boolean {
  if (!(e instanceof ApiError)) return false;
  if (e.status !== status) return false;
  if (code && e.code !== code) return false;
  return true;
}
