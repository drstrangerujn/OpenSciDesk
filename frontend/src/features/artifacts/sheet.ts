import { el, translate } from "./api";
import type { ArtifactLocator } from "./types";
import type { TableMetadata } from "../table/types";

/**
 * app.js:8771-8774. Union of every row's keys — not `rows[0]`, which hides
 * fields that only appear later in a ragged JSON table.
 */
export function sheetShape(rows: Record<string, unknown>[]): {
  rows: number;
  columns: number;
  keys: string[];
} {
  const keys = new Set<string>();
  for (const row of rows) {
    if (!row || typeof row !== "object" || Array.isArray(row)) continue;
    for (const key of Object.keys(row)) keys.add(key);
  }
  return { rows: rows.length, columns: keys.size, keys: Array.from(keys) };
}

export const SHEET_MAX_ROWS = 5000;
export const SHEET_MAX_COLUMNS = 100;

export function sheetCap(rows: Record<string, unknown>[]): {
  safeRows: Record<string, unknown>[];
  columns: string[];
  hiddenRows: number;
  hiddenColumns: number;
  shape: { rows: number; columns: number };
} {
  const shape = sheetShape(rows);
  const safeRows = rows.slice(0, SHEET_MAX_ROWS);
  const columns = shape.keys.slice(0, SHEET_MAX_COLUMNS);
  return {
    safeRows,
    columns,
    hiddenRows: Math.max(0, shape.rows - safeRows.length),
    hiddenColumns: Math.max(0, shape.columns - columns.length),
    shape,
  };
}

/** app.js:8785-8795. Reuses `nb.table.*` sentences on purpose. */
export function appendSheetShape(
  container: HTMLElement,
  rows: Record<string, unknown>[],
  shownRows: number,
  shownColumns: number,
): HTMLElement {
  const shape = sheetShape(rows);
  const note = el(
    "div",
    "renderer-note",
    translate("viewer.table.shape", shape.rows.toLocaleString(), shape.columns.toLocaleString()),
  );
  const hiddenRows = Math.max(0, shape.rows - shownRows);
  const hiddenColumns = Math.max(0, shape.columns - shownColumns);
  let hidden = "";
  if (hiddenRows && hiddenColumns) {
    hidden = translate(
      "nb.table.bothHidden",
      hiddenRows.toLocaleString(),
      hiddenColumns.toLocaleString(),
    );
  } else if (hiddenRows) hidden = translate("nb.table.rowsHidden", hiddenRows.toLocaleString());
  else if (hiddenColumns) hidden = translate("nb.table.colsHidden", hiddenColumns.toLocaleString());
  if (hidden) note.appendChild(document.createTextNode(" " + hidden));
  container.appendChild(note);
  return note;
}

/**
 * app.js:8797-8802. Caps at 5000×100 and states the truncation.
 * Window-exported for `tests/browser_smoke.mjs` (tabular banner).
 */
export function renderSheet(container: HTMLElement, rows: Record<string, unknown>[], locator?: ArtifactLocator): void {
  if (!rows.every((row) => row !== null && typeof row === "object" && !Array.isArray(row))) {
    container.appendChild(el("pre", "renderer-source", JSON.stringify(rows, null, 2)));
    return;
  }
  const cap = sheetCap(rows);
  appendSheetShape(container, rows, cap.safeRows.length, cap.columns.length);
  const table = el("table", "sheet");
  const head = el("tr");
  cap.columns.forEach((key) => head.appendChild(el("th", null, key)));
  table.appendChild(head);
  cap.safeRows.forEach((row, index) => {
    const tr = el("tr");
    cap.columns.forEach((key) => {
      const value = Object.prototype.hasOwnProperty.call(row, key) ? row[key] : "";
      tr.appendChild(el("td", null, String(value ?? "")));
    });
    table.appendChild(tr);
    if (index === (locator?.row ?? (locator?.kind === "csv_cell" ? Number(locator.index) - 1 : locator?.index))) highlightTableLocator(tr, cap.columns, locator?.column);
  });
  container.appendChild(table);
  if (locator) table.querySelector?.("[data-locator-active]")?.scrollIntoView?.({ block: "nearest", inline: "nearest" });
}

/** Render a source row or single cell, with zero-based data row and column indices. */
export function highlightTableLocator(row: HTMLElement, columns: string[], column: string | number | undefined): void {
  const i = typeof column === "number" ? column : columns.indexOf(String(column));
  const active = row.children[i] as HTMLElement | undefined ?? row;
  active.dataset.locatorActive = "true";
  active.style.outline = "2px solid #0072B2";
  active.style.outlineOffset = "-2px";
  active.setAttribute("tabindex", "-1");
  active.scrollIntoView?.({ block: "nearest", inline: "nearest" });
}


export function tableScope(meta: TableMetadata, count: number, total?: number): string {
  if (meta.sample_scope === "sampled") return `Sampled first ${(meta.sample_rows ?? count).toLocaleString()} rows`;
  if (meta.sample_scope === "full") return `Exact full rows · ${(meta.row_count ?? total ?? count).toLocaleString()}`;
  return `当前显示 ${count.toLocaleString()} 行 · 全量范围未知`;
}
