import { el, svgElement, translate } from "./api";
import type { ArtifactLocator } from "./types";
import type { PlateQuickLook, TableMetadata } from "../table/types";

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

function tableNumber(value: unknown): number | null {
  if (value == null || typeof value === "string" && !value.trim()) return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

/** Infer simple plate and dose-response layouts from the rows actually present. */
export function localPlate(columns: string[], rows: unknown[][]): PlateQuickLook | null {
  const labels = columns.map((c) => c.trim().toLowerCase().replace(/[ _-]+/g, ""));
  const find = (choices: string[]) => labels.findIndex((name) => choices.includes(name));
  const well = find(["well", "wellid", "wellposition", "孔位", "孔号"]);
  const concentration = find(["conc", "concentration", "dose", "浓度"]);
  const signal = find(["od", "od450", "absorbance", "signal", "读数", "吸光度"]);
  const sample = find(["sample", "sampleid", "samplename", "样本"]);
  const role = find(["type", "sampletype", "welltype", "类型"]);
  const wells: Record<string, number | null> = {};
  const doses = new Map<number, number[]>();
  const repeated = new Map<string, { concentration: number | null; readings: number[] }>();
  const grid = labels.slice(1, 13).join(",") === "1,2,3,4,5,6,7,8,9,10,11,12";
  for (const row of rows) {
    const letter = String(row[0] ?? "").trim().toUpperCase();
    if (grid && /^[A-H]$/.test(letter)) {
      for (let i = 1; i <= 12; i++) wells[letter + i] = tableNumber(row[i]);
    }
    const raw = String(row[well] ?? "").trim().toUpperCase();
    const match = /^([A-H])0?(1[0-2]|[1-9])$/.exec(raw);
    const y = tableNumber(row[signal]);
    if (match) wells[match[1]! + match[2]!] = y;
    const x = tableNumber(row[concentration]);
    if (y == null) continue;
    const label = String(row[sample] ?? "").trim();
    if (x != null || label) {
      const key = [label, x].filter((value) => value != null && value !== "").join(" · ");
      const group = repeated.get(key) ?? { concentration: x, readings: [] };
      group.readings.push(y);
      repeated.set(key, group);
    }
    if (x != null && (role === -1 || /^(standard|std|calibrator|标准|标准品)$/i.test(String(row[role] ?? "").trim()))) {
      const values = doses.get(x) ?? [];
      values.push(y);
      doses.set(x, values);
    }
  }
  if (!Object.keys(wells).length && !doses.size) return null;
  const mean = (values: number[]) => values.reduce((a, b) => a + b, 0) / values.length;
  return {
    plate_size: Object.keys(wells).length ? 96 : null,
    wells,
    replicates: Array.from(repeated, ([group, { concentration, readings }]) => {
      const n = readings.length, avg = mean(readings);
      const stdev = n > 1 ? Math.sqrt(readings.reduce((acc, value) => acc + (value - avg) ** 2, 0) / (n - 1)) : 0;
      return { group, concentration, n, mean: avg, cv_percent: n > 1 && avg ? 100 * stdev / Math.abs(avg) : null };
    }).filter((row) => row.n > 1),
    standard_curve: { points: Array.from(doses, ([concentration, values]) => ({
      concentration, mean: mean(values), n: values.length,
    })).sort((a, b) => a.concentration - b.concentration), source: role === -1 ? "all observed doses" : "standard rows" },
  };
}

export function renderPlateQuickLook(container: HTMLElement, plate: PlateQuickLook | null): void {
  if (!plate) {
    container.appendChild(el("p", "renderer-note", "未发现孔位与吸光度列，或浓度与读数列。"));
    return;
  }
  const { wells, standard_curve: curve } = plate;
  if (plate.plate_size && wells) {
    const columns = plate.plate_size === 384 ? 24 : 12;
    const rows = plate.plate_size / columns;
    const width = 32 * columns + 38, height = 30 * rows + 38;
    const svg = svgElement("svg", { viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": `${plate.plate_size} 孔板读数热图` });
    svg.style.width = "100%";
    svg.style.maxWidth = width + "px";
    const finite = Object.values(wells).filter((v): v is number => typeof v === "number" && Number.isFinite(v));
    const low = Math.min(...finite), high = Math.max(...finite);
    for (let y = 0; y < rows; y++) {
      const letter = String.fromCharCode(65 + y);
      const text = svgElement("text", { x: 5, y: 46 + y * 30, fill: "currentColor", "font-size": 12 });
      text.textContent = letter;
      svg.appendChild(text);
      for (let x = 0; x < columns; x++) {
        if (!y) {
          const label = svgElement("text", { x: 35 + x * 32, y: 20, fill: "currentColor", "font-size": 11, "text-anchor": "middle" });
          label.textContent = String(x + 1);
          svg.appendChild(label);
        }
        const key = letter + (x + 1), v = wells[key];
        const style = v == null ? "#7775" : `hsl(${220 - 180 * (v - low) / (high - low || 1)} 68% 48%)`;
        const cell = svgElement("circle", { cx: 35 + x * 32, cy: 42 + y * 30, r: 12, fill: style });
        const title = svgElement("title");
        title.textContent = `${key} · ${v ?? "无读数"}`;
        cell.appendChild(title);
        svg.appendChild(cell);
      }
    }
    container.appendChild(svg);
    if (finite.length) container.appendChild(el("p", "renderer-note", `读数 ${low}–${high} · ${finite.length} / ${plate.plate_size} 孔`));
  }
  if (curve?.points.length) {
    const points = curve.points;
    const xLow = Math.min(...points.map((p) => p.concentration)), xHigh = Math.max(...points.map((p) => p.concentration));
    const yLow = Math.min(...points.map((p) => p.mean)), yHigh = Math.max(...points.map((p) => p.mean));
    const x = (v: number) => xHigh === xLow ? 300 : 55 + 520 * (v - xLow) / (xHigh - xLow);
    const y = (v: number) => yHigh === yLow ? 130 : 230 - 195 * (v - yLow) / (yHigh - yLow);
    const svg = svgElement("svg", { viewBox: "0 0 650 275", role: "img", "aria-label": "浓度与平均读数" });
    svg.style.width = "100%";
    svg.appendChild(svgElement("path", { d: "M50 30 V235 H600", stroke: "currentColor", fill: "none" }));
    svg.appendChild(svgElement("polyline", { points: points.map((p) => `${x(p.concentration)},${y(p.mean)}`).join(" "), stroke: "#0072B2", fill: "none" }));
    points.forEach((p) => {
      const dot = svgElement("circle", { cx: x(p.concentration), cy: y(p.mean), r: 4, fill: "#0072B2" });
      const title = svgElement("title");
      title.textContent = `浓度 ${p.concentration} · 均值 ${p.mean.toPrecision(5)} · n=${p.n}`;
      dot.appendChild(title);
      svg.appendChild(dot);
    });
    for (const [x, y, label] of [[52, 252, xLow], [555, 252, xHigh], [5, 33, yHigh], [5, 232, yLow]] as const) {
      const text = svgElement("text", { x, y, fill: "currentColor", "font-size": 11 });
      text.textContent = Number(label.toPrecision(4)).toString();
      svg.appendChild(text);
    }
    container.appendChild(svg);
    container.appendChild(el("p", "renderer-note", `浓度 → 实测均值 · ${curve.source === "standard rows" ? "标准品" : "所有观测浓度"} · 点间连线，无拟合`));
  }
  if (plate.replicates?.length) {
    const table = el("table", "sheet");
    const header = el("tr");
    for (const key of ["重复组", "浓度", "n", "CV%"]) header.appendChild(el("th", null, key));
    table.appendChild(header);
    plate.replicates.slice(0, 96).forEach((group) => {
      const tr = el("tr");
      const cv = group.cv_percent;
      for (const v of [group.group, group.concentration ?? "—", group.n, cv == null ? "—" : cv.toFixed(1) + (cv > 20 ? "% · 超过 20%" : "%")]) {
        tr.appendChild(el("td", null, String(v)));
      }
      table.appendChild(tr);
    });
    container.appendChild(table);
  }
}
