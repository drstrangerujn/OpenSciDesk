import { activeArtifactLocator } from "../../islands/locator";
import { artifactWorkbench, _kc } from "../../stores/notebook";
import {
  api,
  apiErrorText,
  isApiStatus,
  svgElement,
  el,
  fetchArtifactText,
  isArtifactReadAborted,
  LEGACY_TABLE_PREVIEW_CHARACTERS,
  looksBinary,
  previewReadSignal,
  translate,
} from "../artifacts/api";
import { filesT, readFailureText } from "../artifacts/copy";
import { previewSlice } from "../artifacts/cache";
import { partialNotice, previewDownload } from "../artifacts/partial";
import { parseTable } from "../csv/csv";
import { highlightTableLocator, renderSheet, tableScope } from "../artifacts/sheet";
import { planTableViewer, tableCatalogPosture } from "./catalog";
import { tableT } from "./copy";
import {
  exportHrefFromState,
  resolvedTableVersionId,
  tableProfilePath,
  tableProfileSearch,
} from "./query";
import type {
  ArtifactRow,
  TablePagePayload,
  TableMetadata,
  TableProfile,
  TableRendererOptions,
  TableWorkbenchState,
} from "./types";
import { renderTableZones } from "./zones";

export function readWorkbenchFlag(): boolean {
  if (artifactWorkbench.value) return true;
  const st = _kc.value.st;
  if (st && typeof st === "object" && (st as { artifact_workbench?: unknown }).artifact_workbench) {
    return true;
  }
  return false;
}

/** app.js:8718-8722 filter `col:value` shorthand. */
export function payloadFilters(text: string, a: ArtifactRow): Record<string, string> {
  const value = String(text || "").trim();
  if (!value) return {};
  const named = value.match(/^([^:]+):(.*)$/);
  if (named) return { [(named[1] || "").trim()]: (named[2] || "").trim() };
  return { [((a && a.filename) || "col").replace(/\.[^.]+$/, "")]: value };
}

function renderLegacyFailure(
  container: HTMLElement,
  a: ArtifactRow,
  url: string,
  error?: unknown,
): void {
  container.replaceChildren();
  const card = el("div", "renderer-fallback");
  const text = el(
    "div",
    "renderer-fallback-text",
    error === undefined ? translate("viewer.renderer.error") : readFailureText(error),
  );
  text.setAttribute("role", "alert");
  card.appendChild(text);
  const retry = el("button", "outline-btn small", filesT("viewer.read.retry"));
  retry.onclick = () => {
    container.replaceChildren();
    renderLegacyTable(container, a, url);
  };
  card.appendChild(retry);
  const download = el("a", "outline-btn small", translate("common.download"));
  download.setAttribute("href", url);
  download.setAttribute("download", a.filename || "artifact");
  card.appendChild(download);
  container.appendChild(card);
}

/**
 * The partial-preview notice for the legacy (flag-off) table fallback (F3): the
 * shown prefix is named, the full exact version stays one click away, and a
 * complete source fallback adds nothing to the baseline rendering.
 */
function legacySourceStatus(
  container: HTMLElement,
  a: ArtifactRow,
  url: string,
  shown: number,
): void {
  partialNotice(container, shown);
  previewDownload(container, a, url);
}

/** Flag-off path: client parse + capped sheet. Never hits /table/profile or /export.csv. */
export function renderLegacyTable(container: HTMLElement, a: ArtifactRow, url: string): void {
  fetchArtifactText(url, { signal: previewReadSignal(container) })
    .then((text) => {
      if (!container.isConnected) return;
      if (looksBinary(text)) {
        const card = el("div", "download-artifact");
        card.appendChild(el("strong", null, a.filename || "artifact"));
        const link = el("a", "solid-btn small", translate("common.download"));
        link.setAttribute("href", url);
        link.setAttribute("download", a.filename || "artifact");
        card.appendChild(link);
        container.appendChild(card);
        return;
      }
      const rows = parseTable(text, a);
      if (rows && rows.length) renderSheet(container, rows, activeArtifactLocator(a));
      else {
        const slice = previewSlice(text, LEGACY_TABLE_PREVIEW_CHARACTERS);
        const pre = el("pre", "renderer-source");
        pre.textContent = slice.shown;
        container.appendChild(pre);
        if (slice.truncated) legacySourceStatus(container, a, url, slice.shown.length);
      }
    })
    .catch((error: unknown) => {
      if (isArtifactReadAborted(error) || !container.isConnected) return;
      renderLegacyFailure(container, a, url, error);
    });
}

function serverTableOnly(a: ArtifactRow): boolean {
  return /\.(xlsx?|parquet)$|\.(csv|tsv)\.gz$/i.test(a.filename || "");
}

function previewTablePath(kind: "table" | "table-meta", a: ArtifactRow, query = new URLSearchParams()): string {
  query.set("artifact_id", a.id);
  if (a.version_id || a.latest_version_id) query.set("version_id", String(a.version_id || a.latest_version_id));
  return `/osd/preview/${kind}?${query}`;
}

function pageDiagnostics(host: HTMLElement, columns: string[], rows: unknown[][]): void {
  const cells = rows.flat();
  const nan = cells.filter((cell) => /^[+-]?nan$/i.test(String(cell).trim())).length;
  const inf = cells.filter((cell) => /^[+-]?inf(?:inity)?$/i.test(String(cell).trim())).length;
  const note = el("p", "renderer-note", `显示页 · NaN ${nan} · Inf ${inf}`);
  host.appendChild(note);
  const numeric = columns.map((name, i) => ({
    name, values: rows.flatMap((row) => {
      const raw = row[i];
      if ((typeof raw !== "string" && typeof raw !== "number") || !String(raw).trim()) return [];
      const number = Number(raw);
      return Number.isFinite(number) ? [number] : [];
    }),
  })).filter(({ values }) => values.length && values.length >= rows.length / 2);
  if (!numeric.length) return;
  const label = el("label", "renderer-note", "显示页数值分布 ");
  const select = el("select");
  numeric.forEach(({ name }, i) => {
    const option = el("option", null, name);
    option.value = String(i);
    select.appendChild(option);
  });
  label.appendChild(select);
  host.appendChild(label);
  const chart = el("div");
  host.appendChild(chart);
  const draw = () => {
    chart.replaceChildren();
    const values = numeric[Number(select.value) || 0]?.values ?? [];
    const min = Math.min(...values), max = Math.max(...values);
    const bins = new Array<number>(min === max ? 1 : 12).fill(0);
    const span = max - min;
    if (!Number.isFinite(span)) return;
    values.forEach((value) => {
      const i = Math.min(bins.length - 1, Math.floor((value - min) / (span || 1) * bins.length));
      bins[i] = (bins[i] ?? 0) + 1;
    });
    const ceiling = Math.max(...bins, 1);
    const svg = svgElement("svg", { viewBox: "0 0 175 32", role: "img", "aria-label": "显示页直方图" });
    svg.style.width = "175px";
    bins.forEach((count, i) => {
      const h = 30 * count / ceiling, width = 175 / bins.length;
      const bar = svgElement("rect", { x: i * width, y: 32 - h, width: width - 2, height: h, fill: "#0072B2" });
      const title = svgElement("title");
      title.textContent = String(count);
      bar.appendChild(title);
      svg.appendChild(bar);
    });
    chart.appendChild(svg);
    chart.appendChild(el("span", "renderer-note", ` ${min}–${max} · n=${values.length}`));
  };
  select.onchange = draw;
  draw();
}

export function renderWorkbenchTable(
  container: HTMLElement,
  a: ArtifactRow,
  options: TableRendererOptions = {},
): void {
  const posture = tableCatalogPosture(
    { capabilities: options.capabilities || [] },
    { workbenchOn: true },
  );
  const plan = planTableViewer(posture);
  const lifetime = previewReadSignal(container);
  const enhanced = options.enhanced || serverTableOnly(a);
  const locator = activeArtifactLocator(a);
  const found = locator?.row ?? (locator?.kind === "csv_cell" ? Number(locator.index) - 1 : locator?.index);
  const targetRow = found != null && Number.isSafeInteger(found) && found >= 0 ? found : undefined;
  const state: TableWorkbenchState = {
    sort: "",
    dir: "asc",
    filters: {},
    offset: targetRow == null ? 0 : Math.floor(targetRow / 50) * 50,
    limit: 50,
    sheetId: locator?.sheet_id,
  };
  const chrome = el("div", "wb-table");
  const controls = el("div", "wb-table-controls");
  const filter = el("input", "wb-filter");
  filter.placeholder = translate("wb.table.filter");
  const prev = el("button", "outline-btn small", translate("wb.table.prev"));
  const next = el("button", "outline-btn small", translate("wb.table.next"));
  const meta = el("div", "wb-table-meta");
  controls.appendChild(filter);
  controls.appendChild(prev);
  controls.appendChild(next);
  chrome.appendChild(controls);
  chrome.appendChild(meta);
  const hold = el("div", "wb-table-hold");
  chrome.appendChild(hold);
  const zonesHost = el("div", "wb-table-zones-host");
  chrome.appendChild(zonesHost);
  container.appendChild(chrome);
  const tabs = el("div", "renderer-controls");
  const diagnostics = el("div", "table-diagnostics");
  let metadata: TableMetadata | undefined;
  let usingPreview = options.previewOnly || false;
  let latest: TablePagePayload | undefined;
  let pageRead: AbortController | undefined;
  const summary = (payload: TablePagePayload) =>
    tableScope({ ...(metadata?.sheet_id === state.sheetId ? metadata : undefined), ...payload }, payload.rows?.length ?? 0, payload.total_rows);
  if (enhanced) {
    lifetime?.addEventListener("abort", () => { pageRead?.abort(); }, { once: true });
    chrome.insertBefore(tabs, controls);
    chrome.insertBefore(diagnostics, zonesHost);
  }

  let request = 0;
  // The page on screen. Paging steps from it, never from a request still in
  // flight: a double-clicked "Next" on a 60-row table used to ask for rows
  // 101+ and show an empty table captioned "showing 101–60".
  let shown: { offset: number; rows: number; total: number } | null = null;
  const paging = (busy: boolean): void => {
    prev.disabled = busy || !shown || shown.offset <= 0;
    next.disabled = busy || !shown || shown.offset + shown.rows >= shown.total;
  };
  // The profile depends on the version and the filter only, so paging and
  // sorting reuse it instead of recomputing it server-side on every click.
  let profileRead: { path: string; result: Promise<TableProfile> } | null = null;
  const readProfile = (path: string): Promise<TableProfile> => {
    if (profileRead && profileRead.path === path) return profileRead.result;
    const read = { path, result: api(path, { signal: lifetime }) as Promise<TableProfile> };
    profileRead = read;
    // A failed read is retried by the next load, never replayed from here.
    read.result.catch(() => {
      if (profileRead === read) profileRead = null;
    });
    return read.result;
  };
  const paintSheets = (available?: TableMetadata["sheets"]) => {
    if (!enhanced || !available || available.length < 2) return;
    tabs.replaceChildren();
    available.slice(0, 200).forEach((sheet) => {
      const button = el("button", "outline-btn small", sheet.name);
      button.dataset.sheetId = sheet.sheet_id;
      button.setAttribute("aria-pressed", String(sheet.sheet_id === (state.sheetId ?? available[0]?.sheet_id)));
      button.onclick = () => {
        state.sheetId = sheet.sheet_id;
        state.offset = targetRow != null && sheet.sheet_id === locator?.sheet_id ? Math.floor(targetRow / 50) * 50 : 0;
        state.filters = {};
        filter.value = "";
        state.sort = "";
        state.dir = "asc";
        shown = null;
        latest = undefined;
        hold.replaceChildren();
        diagnostics.replaceChildren();
        zonesHost.replaceChildren();
        paintSheets(available);
        void load();
      };
      tabs.appendChild(button);
    });
  };
  const load = async () => {
    const gen = ++request;
    pageRead?.abort();
    const controller = new AbortController();
    pageRead = controller;
    if (lifetime?.aborted) return;
    const signal = enhanced ? controller.signal : lifetime;
    const stale = () => gen !== request || !!lifetime?.aborted || !container.isConnected;
    const sheetId = state.sheetId;
    paging(true);
    const query = new URLSearchParams({
      sort: state.sort,
      dir: state.dir,
      offset: String(state.offset),
      limit: String(state.limit),
    });
    if (a.version_id || a.latest_version_id) query.set("version_id", String(a.version_id || a.latest_version_id));
    if (sheetId) query.set("sheet_id", sheetId);
    Object.entries(state.filters).forEach(([key, value]) => {
      if (value) query.set("q_" + key, value);
    });
    const readPage = async (): Promise<TablePagePayload> => {
      if (!usingPreview) {
        try { return await api(`/artifacts/${encodeURIComponent(a.id)}/table?${query}`, { signal }) as TablePagePayload; }
        catch (error) {
          if (stale() || !serverTableOnly(a) || ![403, 404, 415].some((status) => isApiStatus(error, status))) throw error;
          usingPreview = true;
        }
      }
      const previewQuery = new URLSearchParams({ offset: query.get("offset")!, limit: query.get("limit")! });
      if (sheetId) previewQuery.set("sheet_id", sheetId);
      return await api(previewTablePath("table", a, previewQuery), { signal }) as TablePagePayload;
    };
    let payload: TablePagePayload;
    try { payload = await readPage(); }
    catch (error) {
      if (!stale()) { hold.textContent = apiErrorText(error); paging(false); }
      return;
    }
    if (stale()) return;
    if (a.version_id && payload.version_id && a.version_id !== payload.version_id ||
        sheetId && payload.sheet_id != null && sheetId !== String(payload.sheet_id)) {
      hold.textContent = "表格响应的版本或工作表与请求不匹配。";
      paging(false);
      return;
    }
    if (enhanced) {
      filter.disabled = usingPreview;
      if (payload.sheet_id != null) state.sheetId = String(payload.sheet_id);
      paintSheets(payload.sheets ?? metadata?.sheets);
    }
    const rows = payload.rows || [];
    const offset = payload.offset || 0;
    const total = payload.total_rows ?? payload.row_count ?? 0;
    shown = { offset, rows: rows.length, total };
    meta.textContent = translate(
      "wb.table.meta",
      total,
      rows.length ? offset + 1 : 0,
      rows.length ? Math.min(offset + rows.length, total) : 0,
    );
    if (enhanced) meta.appendChild(el("span", "renderer-note", " · " + summary(payload)));
    hold.replaceChildren();
    const table = el("table", "sheet");
    const head = el("tr");
    (payload.columns || []).forEach((name) => {
      const th = el("th", payload.sorted_by === name ? "wb-sorted" : "", name);
      if (!usingPreview) th.onclick = () => {
        state.sort = name;
        state.dir = payload.sorted_by === name && state.dir === "asc" ? "desc" : "asc";
        state.offset = 0;
        void load();
      };
      head.appendChild(th);
    });
    table.appendChild(head);
    rows.forEach((row, i) => {
      const tr = el("tr");
      (payload.columns || []).forEach((_, index) =>
        tr.appendChild(el("td", null, String(row[index] ?? ""))),
      );
      table.appendChild(tr);
      if (offset + i === targetRow && !state.sort && !Object.keys(state.filters).length &&
          (!locator?.sheet_id || locator.sheet_id === state.sheetId)) {
        highlightTableLocator(tr, payload.columns || [], locator?.column);
      }
    });
    hold.appendChild(table);
    if (targetRow != null) table.querySelector?.("[data-locator-active]")?.scrollIntoView?.({ block: "nearest", inline: "nearest" });
    if (enhanced) {
      diagnostics.replaceChildren();
      pageDiagnostics(diagnostics, payload.columns || [], rows);
      latest = payload;
    }
    paging(false);

    const versionId = resolvedTableVersionId(a, payload.version_id);
    zonesHost.replaceChildren();
    if (usingPreview || !plan.schema && !plan.distribution && !plan.export) return;

    const exportHref = plan.export && payload.sample_scope !== "sampled" ? exportHrefFromState(a.id, versionId, state) : null;
    const zoneOpts = {
      plan,
      exportHref,
      versionId,
      filename: a.filename,
    };
    if (!versionId && (plan.schema || plan.distribution || plan.export)) {
      renderTableZones(zonesHost, null, posture, zoneOpts, tableT("wb.table.profile.needVersion"));
      return;
    }
    let profile: TableProfile | null = null;
    let profileError: string | null = null;
    if (plan.schema || plan.distribution) {
      try {
        const search = tableProfileSearch({ versionId, filters: state.filters, sheetId: state.sheetId });
        if (!search) {
          profileError = tableT("wb.table.profile.needVersion");
        } else {
          profile = await readProfile(tableProfilePath(a.id, search));
        }
      } catch (error) {
        profileError = apiErrorText(error);
      }
    }
    if (gen !== request || !container.isConnected) return;
    zonesHost.replaceChildren();
    renderTableZones(zonesHost, profile, posture, zoneOpts, profileError);
  };
  filter.onchange = () => {
    state.filters = payloadFilters((filter as HTMLInputElement).value, a);
    state.offset = 0;
    void load();
  };
  prev.onclick = () => {
    if (!shown) return;
    state.offset = Math.max(0, shown.offset - state.limit);
    void load();
  };
  next.onclick = () => {
    if (!shown || shown.offset + shown.rows >= shown.total) return;
    state.offset = shown.offset + state.limit;
    void load();
  };
  if (enhanced) void api(previewTablePath("table-meta", a), { signal: lifetime }).then((value) => {
    if (lifetime?.aborted || !chrome.isConnected) return;
    metadata = value as TableMetadata;
    paintSheets(metadata.sheets);
    if (latest && !latest.sample_scope && metadata.sample_scope && metadata.sheet_id === state.sheetId) {
      const note = meta.querySelector(".renderer-note");
      if (note) note.textContent = " · " + summary(latest);
    }
  }).catch(() => { /* The versioned table response may already include these fields. */ });
  void load();
}

export function renderTableArtifact(
  container: HTMLElement,
  a: ArtifactRow,
  url: string,
  options: TableRendererOptions = {},
): void {
  const workbenchOn = options.workbenchOn ?? readWorkbenchFlag();
  const posture = tableCatalogPosture(
    { capabilities: options.capabilities || [] },
    { workbenchOn },
  );
  const plan = planTableViewer(posture);
  if (plan.mode === "legacy-sheet" && !serverTableOnly(a)) return renderLegacyTable(container, a, url);
  if (plan.mode === "legacy-sheet") return renderWorkbenchTable(container, a, { ...options, previewOnly: true });
  return renderWorkbenchTable(container, a, { ...options, workbenchOn: true });
}
