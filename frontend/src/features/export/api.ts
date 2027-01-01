import { ApiError, v2, type FetchLike } from "../../api/v2Client";
import type {
  BundleExportBody,
  ExportCreate,
  ExportRow,
  ExportSpec,
  HtmlExportBody,
  PagedList,
  ReproExportBody,
} from "../../api/v2Types";
import { DEFAULT_API_TIMEOUT_MS, fetchWithTimeout } from "../../lib/http";
import { exportT } from "./copy";

export type {
  BundleExportBody,
  ExportCreate,
  ExportRow,
  ExportSpec,
  HtmlExportBody,
  PagedList,
  ReproExportBody,
};

export interface ExportApiOptions {
  signal?: AbortSignal;
  fetchImpl?: FetchLike;
  timeoutMs?: number;
}

export interface PreflightHit {
  file: string;
  offset: number;
  length: number;
  rule: string;
  action: "block" | "redact" | "warn" | (string & {});
  preview: string;
  value_sha256: string;
}

export interface PreflightOpenFinding {
  id: string;
  rule: string;
  severity: string;
  problem: string;
}

export interface PreflightResult {
  preflight_sha256: string;
  hits: PreflightHit[];
  counts: Record<string, number>;
  not_scanned: string[];
  open_findings: PreflightOpenFinding[];
}

export interface ExportCreateResult {
  id: string;
  format: ExportRow["format"];
  file_sha256: string;
  size: number;
}

export interface ExportFileResponse {
  blob: Blob;
  filename: string | null;
  exportId: string | null;
  fileSha256: string | null;
  preflightSha256: string | null;
  contentType: string;
}

export type ExportErrorKind =
  | "preflight_stale"
  | "export_blocked"
  | "not_found"
  | "unknown";

export interface ExportErrorState {
  status: number;
  code: string;
  kind: ExportErrorKind;
  message: string;
  expectedSha?: string;
  blockCount?: number;
}

function encode(value: string): string {
  return encodeURIComponent(value);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function parseFilename(header: string | null): string | null {
  if (!header) return null;
  const star = /filename\*=UTF-8''([^;]+)/i.exec(header);
  if (star && star[1]) {
    try {
      return decodeURIComponent(star[1].trim());
    } catch {
      return star[1].trim();
    }
  }
  const plain = /filename="?([^";]+)"?/i.exec(header);
  return plain && plain[1] ? plain[1].trim() : null;
}

async function fetchBinary(
  path: `/v2/${string}`,
  init: {
    method: "GET" | "POST";
    body?: unknown;
  } & ExportApiOptions,
): Promise<ExportFileResponse> {
  const headers = new Headers();
  if (init.method === "POST") {
    headers.set("X-OSD", "1");
    if (init.body !== undefined) {
      headers.set("Content-Type", "application/json");
    }
  }
  const response = await fetchWithTimeout(
    path,
    {
      method: init.method,
      headers,
      body: init.body !== undefined ? JSON.stringify(init.body) : undefined,
      credentials: "same-origin",
      signal: init.signal,
    },
    init.timeoutMs ?? DEFAULT_API_TIMEOUT_MS,
    init.fetchImpl,
  );

  if (!response.ok) {
    let parsed: unknown;
    try {
      const text = await response.text();
      parsed = text ? (JSON.parse(text) as unknown) : undefined;
    } catch {
      parsed = undefined;
    }
    let code = `http_${response.status}`;
    let message = `HTTP ${response.status}`;
    let detail: Record<string, unknown> | undefined;
    if (isRecord(parsed) && isRecord(parsed.error)) {
      if (typeof parsed.error.code === "string" && parsed.error.code.trim()) {
        code = parsed.error.code;
      }
      if (
        typeof parsed.error.message === "string" &&
        parsed.error.message.trim()
      ) {
        message = parsed.error.message;
      }
      if (isRecord(parsed.error.detail)) {
        detail = parsed.error.detail;
      }
    }
    throw new ApiError(response.status, code, message, detail, parsed);
  }

  const blob = await response.blob();
  return {
    blob,
    filename: parseFilename(response.headers.get("content-disposition")),
    exportId: response.headers.get("x-export-id"),
    fileSha256: response.headers.get("x-export-sha256"),
    preflightSha256: response.headers.get("x-preflight-sha256"),
    contentType:
      response.headers.get("content-type") ?? "application/octet-stream",
  };
}

export function classifyExportError(error: unknown): ExportErrorState {
  if (error instanceof ApiError) {
    let kind: ExportErrorKind = "unknown";
    if (error.status === 409 && error.code === "preflight_stale") {
      kind = "preflight_stale";
    } else if (error.status === 409 && error.code === "export_blocked") {
      kind = "export_blocked";
    } else if (error.status === 404) {
      kind = "not_found";
    }
    const expectedSha =
      error.detail && typeof error.detail.expected === "string"
        ? error.detail.expected
        : undefined;
    const blockCount =
      error.detail && typeof error.detail.block_count === "number"
        ? error.detail.block_count
        : undefined;
    return {
      status: error.status,
      code: error.code,
      kind,
      message: error.message,
      expectedSha,
      blockCount,
    };
  }
  const message = error instanceof Error ? error.message : String(error);
  return {
    status: 0,
    code: "network_error",
    kind: "unknown",
    message,
  };
}

export function formatExportErrorMessage(err: ExportErrorState): string {
  switch (err.kind) {
    case "preflight_stale":
      return exportT("export.error.preflight_stale");
    case "export_blocked":
      return exportT("export.error.export_blocked");
    case "not_found":
      return exportT("export.error.not_found");
    case "unknown":
      return exportT("export.error.unknown", err.message || err.code);
  }
}

/** POST /v2/exports/preflight */
export async function runExportPreflight(
  spec: ExportSpec,
  opts: ExportApiOptions = {},
): Promise<PreflightResult> {
  const res = await v2<PreflightResult>("/v2/exports/preflight", {
    method: "POST",
    body: spec,
    ...opts,
  });
  return res.data;
}

/** POST /v2/sessions/{sid}/export/repro */
export function exportRepro(
  sid: string,
  body: ReproExportBody = {},
  opts: ExportApiOptions = {},
): Promise<ExportFileResponse> {
  return fetchBinary(`/v2/sessions/${encode(sid)}/export/repro`, {
    method: "POST",
    body,
    ...opts,
  });
}

/** POST /v2/sessions/{sid}/export/html */
export function exportHtml(
  sid: string,
  body: HtmlExportBody = {},
  opts: ExportApiOptions = {},
): Promise<ExportFileResponse> {
  return fetchBinary(`/v2/sessions/${encode(sid)}/export/html`, {
    method: "POST",
    body,
    ...opts,
  });
}

/** POST /v2/sessions/{sid}/export/bundle */
export function exportBundle(
  sid: string,
  body: BundleExportBody = {},
  opts: ExportApiOptions = {},
): Promise<ExportFileResponse> {
  return fetchBinary(`/v2/sessions/${encode(sid)}/export/bundle`, {
    method: "POST",
    body,
    ...opts,
  });
}

/** POST /v2/exports */
export async function createExport(
  body: ExportCreate,
  opts: ExportApiOptions = {},
): Promise<ExportCreateResult> {
  const res = await v2<ExportCreateResult>("/v2/exports", {
    method: "POST",
    body,
    ...opts,
  });
  return res.data;
}

/** GET /v2/exports/{eid}/file */
export function getExportFile(
  eid: string,
  opts: ExportApiOptions = {},
): Promise<ExportFileResponse> {
  return fetchBinary(`/v2/exports/${encode(eid)}/file`, {
    method: "GET",
    ...opts,
  });
}

/** GET /v2/projects/{pid}/exports */
export async function listProjectExports(
  pid: string,
  opts: ExportApiOptions = {},
): Promise<PagedList<ExportRow>> {
  const res = await v2<PagedList<ExportRow>>(
    `/v2/projects/${encode(pid)}/exports`,
    opts,
  );
  return res.data;
}
