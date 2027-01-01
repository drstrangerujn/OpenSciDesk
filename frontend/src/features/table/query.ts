import type { ArtifactRow, TableWorkbenchState } from "./types";

export const PROFILE_FORBIDDEN = ["sort", "dir", "offset", "limit"] as const;
export const EXPORT_FORBIDDEN = ["offset", "limit"] as const;

export type ProfileQueryInput = {
  versionId: string;
  sheetId?: string;
  filters: Record<string, string>;
};

export type ExportQueryInput = {
  versionId: string;
  sheetId?: string;
  sort?: string;
  dir?: string;
  filters: Record<string, string>;
  spreadsheetSafe?: boolean;
};

/**
 * Concrete version to send. A present `latest_version_id` is that snapshot's
 * id, not an omitted param (B-07: profile/export never silently use latest).
 */
export function resolvedTableVersionId(
  a: ArtifactRow,
  pageVersion?: string | null,
): string {
  return String(a._exactVersion ? a.version_id || "" : pageVersion || a.version_id || a.latest_version_id || "").trim();
}

function setFilters(search: URLSearchParams, filters: Record<string, string>): void {
  for (const [key, value] of Object.entries(filters || {})) {
    if (value) search.set("q_" + key, value);
  }
}

function assertForbidden(search: URLSearchParams, names: readonly string[], label: string): void {
  const hit = names.filter((name) => search.has(name));
  if (hit.length) {
    throw new Error(`${label} does not accept ${hit.join(", ")}`);
  }
}

/** `null` when version_id is missing — callers must not hit the profile route. */
export function tableProfileSearch(input: ProfileQueryInput): URLSearchParams | null {
  const versionId = String(input.versionId || "").trim();
  if (!versionId) return null;
  const search = new URLSearchParams();
  search.set("version_id", versionId);
  if (input.sheetId != null && input.sheetId !== "") search.set("sheet_id", input.sheetId);
  setFilters(search, input.filters);
  return search;
}

export function tableExportSearch(input: ExportQueryInput): URLSearchParams | null {
  const versionId = String(input.versionId || "").trim();
  if (!versionId) return null;
  const search = new URLSearchParams();
  search.set("version_id", versionId);
  if (input.sheetId != null && input.sheetId !== "") search.set("sheet_id", input.sheetId);
  if (input.sort) search.set("sort", input.sort);
  if (input.dir) search.set("dir", input.dir);
  if (input.spreadsheetSafe !== false) search.set("spreadsheet_safe", "1");
  setFilters(search, input.filters);
  return search;
}

export function tableProfilePath(artifactId: string, search: URLSearchParams): string {
  if (!search.get("version_id")) throw new Error("version_id is required");
  assertForbidden(search, PROFILE_FORBIDDEN, "profile");
  const next = new URLSearchParams(search);
  next.set("artifact_id", artifactId);
  return `/osd/preview/table-profile?${next}`;
}

export function tableExportPath(artifactId: string, search: URLSearchParams): string {
  if (!search.get("version_id")) throw new Error("version_id is required");
  assertForbidden(search, EXPORT_FORBIDDEN, "export");
  const next = new URLSearchParams(search);
  next.set("artifact_id", artifactId);
  return `/osd/preview/table-export.csv?${next}`;
}

/**
 * Same-origin download URL. The browser streams the CSV; JS must not
 * `fetch().text()` / `blob()` the body (that would materialize the file).
 */
export function tableExportHref(artifactId: string, search: URLSearchParams): string {
  return tableExportPath(artifactId, search);
}

export function exportHrefFromState(
  artifactId: string,
  versionId: string,
  state: Pick<TableWorkbenchState, "sort" | "dir" | "filters" | "sheetId">,
): string | null {
  const search = tableExportSearch({
    versionId,
    sheetId: state.sheetId,
    sort: state.sort,
    dir: state.dir,
    filters: state.filters,
  });
  if (!search) return null;
  return tableExportHref(artifactId, search);
}
