import { h, render, type ComponentType } from "preact";
import { useEffect, useState } from "preact/hooks";
import { currentId } from "../../stores/session";
import { activeArtifactLocator, openArtifactAside, renderLocatorComments } from "../../islands/locator";
import { DocxViewerEditor } from "../osd/DocxViewerEditor";
import { PdfPageViewer } from "../osd/PdfPageViewer";
import { FigurePreflight } from "./FigurePreflight";
import { MatrixPreview } from "./MatrixPreview";
import { ChartPreview } from "./ChartPreview";
import { ReferenceLedger } from "./ReferenceLedger";
import { MoleculeGrid } from "./MoleculeGrid";
import { TreePreview } from "./TreePreview";
import { SequencePreview } from "./SequencePreview";
import { GenomePreview } from "./GenomePreview";
import { isReady } from "../../compat/stub";
import { parseTable } from "../csv/csv";
import { attachReadingNav } from "../md/reading-nav";
import { renderMd } from "../md/render";
import { attachImageReveal } from "./image-reveal";
import { publicText } from "../scrub/scrub";
import { readWorkbenchFlag, renderTableArtifact as renderTableArtifactM04 } from "../table";
import { applyArtifactIframeSandbox } from "../../islands/frames";
import { molTeardown } from "../../islands/mol";
import {
  api,
  apiErrorText,
  artifactMediaType,
  beginPreviewRead,
  callWindow,
  CHEMISTRY_SOURCE_PREVIEW_CHARACTERS,
  controlDense,
  el,
  fetchArtifactText,
  hostWindow,
  iconEl,
  isArtifactReadAborted,
  LATEX_SOURCE_PREVIEW_CHARACTERS,
  looksBinary,
  MARKDOWN_PREVIEW_CHARACTERS,
  MOLECULE_FALLBACK_PREVIEW_CHARACTERS,
  previewObjectUrl,
  previewReadSignal,
  readArtifactBytes,
  svgElement,
  translate,
  TEXT_SOURCE_PREVIEW_CHARACTERS,
} from "./api";
import { filesT, readFailureText } from "./copy";
import { artifactMetadataTarget, artUrl, previewSlice } from "./cache";
import {
  artifactRendererDescriptor,
  compatibilityRendererDescriptor,
  localRendererId,
  scientificRenderers,
  type GenomeFeature,
  type LatexBlock,
  type MolfileModel,
} from "./catalog";
import { renderSheet } from "./sheet";
import { renderHtmlPreview } from "./preview";
import { renderNotebookArtifact } from "./notebook";
import { partialNotice, previewDownload } from "./partial";
import { readScienceSearchEnvelope, renderScienceResults } from "./science-results";
import type { ArtifactLocator, ArtifactRow } from "./types";
import { TEXT_EXT } from "./types";

export function previewEndpoint(kind: string, artifact: ArtifactRow, extra: Record<string, string> = {}): string {
  const target = artifactMetadataTarget(artifact);
  const query = new URLSearchParams({ ...extra, artifact_id: target.id });
  if (target.version_id) query.set("version_id", target.version_id);
  if (target.root_frame_id) query.set("session_id", target.root_frame_id);
  return `/osd/preview/${kind}?${query}`;
}

type InspectorRead<T> = { data?: T; error?: string };

function usePreviewRead<T>(path: string | null, signal: AbortSignal | undefined,
  read: (path: string, signal: AbortSignal) => Promise<T>): InspectorRead<T> {
  const [state, setState] = useState<InspectorRead<T> & { path: string }>();
  useEffect(() => {
    if (!path || signal?.aborted) return;
    const controller = new AbortController();
    const cancel = () => controller.abort();
    signal?.addEventListener("abort", cancel, { once: true });
    void read(path, controller.signal).then((data) => {
      if (!controller.signal.aborted) setState({ path, data });
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setState({ path, error: apiErrorText(error) });
    });
    return () => {
      cancel();
      signal?.removeEventListener("abort", cancel);
    };
  }, [path, signal, read]);
  return path && state?.path === path ? state : {};
}

const readInspector = (path: string, signal: AbortSignal): Promise<unknown> => api(path, { signal });
const readTextPreview = (path: string, signal: AbortSignal): Promise<string> => fetchArtifactText(path, { signal });

export function useInspectorRead<T>(path: string, signal?: AbortSignal): InspectorRead<T> {
  return usePreviewRead(path, signal, readInspector) as InspectorRead<T>;
}

export function usePreviewText(path: string | null, signal?: AbortSignal): InspectorRead<string> {
  return usePreviewRead(path, signal, readTextPreview);
}

export function mountArtifactPreview<P extends object>(node: HTMLElement, Component: ComponentType<P>, props: P): () => void {
  const signal = previewReadSignal(node) ?? beginPreviewRead(node);
  const unmount = () => {
    signal.removeEventListener("abort", unmount);
    render(null, node);
  };
  signal.addEventListener("abort", unmount, { once: true });
  if (!signal.aborted) render(h(Component, { ...props, signal }), node);
  return unmount;
}

export function referenceInComposer(a: ArtifactRow, citation: string): void {
  const composer = document.querySelector<HTMLTextAreaElement>("#composer");
  if (!composer) return;
  const target = artifactMetadataTarget(a);
  const version = target.version_id ? ` · ${target.version_id}` : "";
  const line = `${citation} [${target.filename || target.id}${version}]`;
  composer.value += (composer.value ? "\n" : "") + line;
  composer.dispatchEvent(new Event("input", { bubbles: true }));
  composer.focus();
}

export function downloadPreview(blob: Blob, filename: string): void {
  const href = URL.createObjectURL(blob);
  const link = el("a");
  link.href = href;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(href), 1000);
}

function documentInput(a: ArtifactRow) {
  return { path: a.filename || "", session_id: a.root_frame_id || currentId.value || undefined,
    project_id: a.project_id || undefined, artifact_id: a.id, version_id: a.version_id || undefined };
}

function targetIndex(locator: ArtifactLocator | undefined, key: "line" | "page" | "index"): number | undefined {
  const value = Number(locator?.[key] ?? locator?.index);
  return Number.isSafeInteger(value) && value >= (key === "index" ? 0 : 1) ? value : undefined;
}

/** Partial notice plus the full-file entry, for previews with one display limit. */
function partialPreview(container: HTMLElement, a: ArtifactRow, url: string, shown: number): void {
  partialNotice(container, shown);
  previewDownload(container, a, url);
}

/**
 * A preview that could not be shown: why it failed, an optional manual retry,
 * and the exact-version original download. A failed read is never rendered as
 * a blank success.
 */
export function rendererFailure(
  container: HTMLElement,
  a: ArtifactRow,
  url: string,
  error?: unknown,
  retry?: () => void,
): void {
  container.replaceChildren();
  const card = el("div", "renderer-fallback");
  card.appendChild(iconEl("alert-triangle", 18));
  const text = el(
    "div",
    "renderer-fallback-text",
    error === undefined ? translate("viewer.renderer.error") : readFailureText(error),
  );
  text.setAttribute("role", "alert");
  card.appendChild(text);
  if (retry) {
    const again = el("button", "outline-btn small", filesT("viewer.read.retry"));
    again.onclick = () => {
      container.replaceChildren();
      retry();
    };
    card.appendChild(again);
  }
  const download = el("a", "outline-btn small", translate("common.download"));
  download.href = url;
  download.setAttribute("download", a.filename || "artifact");
  card.appendChild(download);
  container.appendChild(card);
}

/** Catch handler shared by the text-backed previews: silent on cancel, honest otherwise. */
function readFailure(
  container: HTMLElement,
  a: ArtifactRow,
  url: string,
  retry: () => void,
): (error: unknown) => void {
  return (error: unknown) => {
    if (isArtifactReadAborted(error)) return;
    if (!container.isConnected) return;
    rendererFailure(container, a, url, error, retry);
  };
}

function appendResidues(
  container: HTMLElement,
  sequence: string,
  alphabet: string,
  limit: number,
): number {
  const runtime = scientificRenderers();
  const fragment = document.createDocumentFragment();
  const shown = String(sequence || "").slice(0, Math.max(0, limit));
  for (const residue of shown) {
    const cls = runtime ? runtime.residueClass(residue, alphabet) : "other";
    const span = el("span", "bio-residue " + cls, residue);
    fragment.appendChild(span);
  }
  container.appendChild(fragment);
  return shown.length;
}

export function renderMarkdownArtifact(container: HTMLElement, a: ArtifactRow, url: string): void {
  fetchArtifactText(url, { signal: previewReadSignal(container) })
    .then((text) => {
      if (!container.isConnected) return;
      const slice = previewSlice(text, MARKDOWN_PREVIEW_CHARACTERS);
      // Markdown keeps both notices outside the rendered body: the top one is
      // visible before the reader starts, the bottom one right after the cut,
      // so a reader who reaches the end of the shown text cannot mistake it for
      // the end of the report.
      if (slice.truncated) partialNotice(container, slice.shown.length);
      const markdown = el("div", "md renderer-markdown");
      const locator = activeArtifactLocator(a);
      const line = /^(?:markdown(?:_line)?|line|md)$/i.test(locator?.kind || "") ? targetIndex(locator, "line") : undefined;
      if (line == null) markdown.innerHTML = renderMd(slice.shown);
      else {
        const lines = slice.shown.split("\n");
        const from = Math.max(0, line - 4), to = Math.min(lines.length, line + 2);
        if (line <= lines.length) {
          if (from) {
            const before = el("div");
            before.innerHTML = renderMd(lines.slice(0, from).join("\n"));
            markdown.appendChild(before);
          }
          const source = el("pre", "renderer-source");
          for (let i = from; i < to; i++) {
            const row = el(i + 1 === line ? "mark" : "span", null, `${i + 1}  ${lines[i]}`);
            row.style.display = "block";
            if (i + 1 === line) row.dataset.markdownLine = String(line);
            source.appendChild(row);
          }
          markdown.appendChild(source);
          if (to < lines.length) {
            const after = el("div");
            after.innerHTML = renderMd(lines.slice(to).join("\n"));
            markdown.appendChild(after);
          }
        } else {
          markdown.innerHTML = renderMd(slice.shown);
          markdown.appendChild(el("div", "renderer-note", `预览范围内没有第 ${line} 行。`));
        }
      }
      container.appendChild(markdown);
      attachReadingNav({
        content: markdown,
        surface: container.closest?.("#modal-body") ? "modal" : "dock",
        minHeadings: 2,
        signal: previewReadSignal(container),
      });
      if (line) markdown.querySelector?.("mark[data-markdown-line]")?.scrollIntoView?.({ block: "center" });
      if (slice.truncated) {
        partialNotice(container, slice.shown.length);
        previewDownload(container, a, url);
      }
    })
    .catch(readFailure(container, a, url, () => renderMarkdownArtifact(container, a, url)));
}

const SOURCE_PREVIEW_CHARACTERS = TEXT_SOURCE_PREVIEW_CHARACTERS;

/** Render bounded raw text; returns whether an exact-version download entry was included. */
export function renderRawSource(container: HTMLElement, a: ArtifactRow, text: string, url: string): boolean {
  const slice = previewSlice(text, SOURCE_PREVIEW_CHARACTERS);
  const pre = el("pre", "renderer-source");
  pre.textContent = slice.shown;
  container.appendChild(pre);
  if (!slice.truncated) return false;
  partialNotice(container, slice.shown.length);
  // The raw-source preview can prove the already-read bytes are complete, so
  // it keeps the "show complete text" expansion on top of the download entry.
  const expand = el("button", "outline-btn small", filesT("viewer.text.expand"));
  expand.setAttribute("aria-expanded", "false");
  expand.onclick = () => {
    pre.textContent = text;
    expand.setAttribute("aria-expanded", "true");
    expand.disabled = true;
  };
  container.appendChild(expand);
  previewDownload(container, a, url);
  return true;
}

export function renderStructuredText(
  container: HTMLElement,
  a: ArtifactRow,
  text: string,
  url: string = artUrl(a),
): void {
  // A5: a saved science-search envelope is recognised before the table parse
  // (and before the raw-source fallback); anything that does not pass the
  // strict envelope reader keeps the behaviour below.
  const search = readScienceSearchEnvelope(text);
  if (search) {
    renderScienceResults(container, a, url, text, search, (target) => {
      const hasDownload = renderRawSource(target, a, text, url);
      if (hasDownload) return;
      // A complete raw source has no truncation entry of its own; the raw
      // JSON tab still promises the exact-version download (A5).
      previewDownload(target, a, url);
    });
    return;
  }
  const rows = parseTable(text, a);
  if (!rows || !rows.length) {
    // The JSON branch runs before `looksBinary` so long string values are
    // not mistaken for bytes; a `.json` that failed to parse AND is dense
    // with control characters is a mislabelled blob, not source to expand.
    // The tile is built directly: `renderDownloadArtifact` would route a
    // `.json` name back into the text renderer and fetch forever.
    if (controlDense(text)) return renderDownloadCard(container, a, url);
    renderRawSource(container, a, text, url);
    return;
  }
  renderSheet(container, rows);
}

export function renderTextArtifact(container: HTMLElement, a: ArtifactRow, url: string): void {
  fetchArtifactText(url, { signal: previewReadSignal(container) })
    .then((text) => {
      if (!container.isConnected) return;
      const ct = String(a.content_type || "").toLowerCase();
      const nm = String(a.filename || "").toLowerCase();
      // Long string values are valid JSON even when they resemble encoded bytes.
      if (/json/.test(ct) || /\.json$/i.test(nm)) return renderStructuredText(container, a, text, url);
      // The tile directly, as the JSON branch does: `renderDownloadArtifact`
      // sends a text-like name straight back here, which fetched forever.
      if (looksBinary(text)) return renderDownloadCard(container, a, url);
      renderRawSource(container, a, text, url);
    })
    .catch(readFailure(container, a, url, () => renderTextArtifact(container, a, url)));
}

export function renderTableArtifact(
  container: HTMLElement,
  a: ArtifactRow,
  url: string,
  renderer?: { capabilities?: readonly string[] | null },
): void {
  renderTableArtifactM04(container, a, url, {
    capabilities: renderer?.capabilities,
    enhanced: !!container.closest?.("#dock-viewer"),
  });
}

export function renderSequenceArtifact(container: HTMLElement, a: ArtifactRow, url: string): void {
  fetchArtifactText(url, { signal: previewReadSignal(container) })
    .then((text) => {
      if (!container.isConnected) return;
      const runtime = scientificRenderers();
      const parsed = runtime && runtime.parseSequence(text, a.filename);
      if (!parsed || !parsed.records.length) return renderTextArtifact(container, a, url);
      const summary = el(
        "div",
        "bio-summary",
        translate(
          "viewer.sequence.summary",
          parsed.records.length,
          parsed.total_length.toLocaleString(),
          parsed.alphabet,
        ),
      );
      container.appendChild(summary);
      const list = el("div", "sequence-list");
      let remaining = 30000;
      let shown = 0;
      parsed.records.slice(0, 100).forEach((record) => {
        if (remaining <= 0) return;
        const card = el("section", "sequence-record");
        const head = el("div", "sequence-head");
        head.appendChild(el("strong", null, record.name || "sequence"));
        head.appendChild(
          el(
            "span",
            null,
            `${record.sequence.length.toLocaleString()} ${parsed.alphabet === "protein" ? "aa" : "nt"}`,
          ),
        );
        card.appendChild(head);
        if (record.description) {
          card.appendChild(el("div", "sequence-description", record.description));
        }
        const sequence = el("div", "bio-sequence");
        const used = appendResidues(
          sequence,
          record.sequence,
          parsed.alphabet,
          Math.min(remaining, 10000),
        );
        remaining -= used;
        shown += used;
        card.appendChild(sequence);
        list.appendChild(card);
      });
      container.appendChild(list);
      if (shown < parsed.total_length) {
        container.appendChild(
          el(
            "div",
            "renderer-note",
            translate("viewer.sequence.omitted", (parsed.total_length - shown).toLocaleString()),
          ),
        );
      }
    })
    .catch(readFailure(container, a, url, () => renderSequenceArtifact(container, a, url)));
}

export function renderAlignmentArtifact(container: HTMLElement, a: ArtifactRow, url: string): void {
  fetchArtifactText(url, { signal: previewReadSignal(container) })
    .then((text) => {
      if (!container.isConnected) return;
      const runtime = scientificRenderers();
      const parsed = runtime && runtime.parseAlignment(text, a.filename);
      if (!parsed || !parsed.records.length) return renderTextArtifact(container, a, url);
      container.appendChild(
        el(
          "div",
          "bio-summary",
          translate(
            "viewer.msa.summary",
            parsed.records.length,
            parsed.columns.toLocaleString(),
            parsed.format,
          ),
        ),
      );
      const viewport = el("div", "msa-viewport");
      parsed.records.slice(0, 48).forEach((record) => {
        const row = el("div", "msa-row");
        const label = el("div", "msa-label", record.name || "sequence");
        label.title = record.name || "sequence";
        row.appendChild(label);
        const sequence = el("div", "msa-sequence");
        appendResidues(sequence, record.sequence, parsed.alphabet || "protein", 1200);
        row.appendChild(sequence);
        viewport.appendChild(row);
      });
      container.appendChild(viewport);
      const omitted = parsed.records.reduce(
        (sum, record, index) =>
          sum + (index >= 48 ? record.sequence.length : Math.max(0, record.sequence.length - 1200)),
        0,
      );
      if (omitted) {
        container.appendChild(
          el("div", "renderer-note", translate("viewer.sequence.omitted", omitted.toLocaleString())),
        );
      }
    })
    .catch(readFailure(container, a, url, () => renderAlignmentArtifact(container, a, url)));
}

export function renderGenomeTrack(container: HTMLElement, a: ArtifactRow, url: string): void {
  fetchArtifactText(url, { signal: previewReadSignal(container) })
    .then((text) => {
      if (!container.isConnected) return;
      const runtime = scientificRenderers();
      const parsed = runtime && runtime.parseGenome(text, a.filename);
      if (!parsed || !parsed.features.length) return renderTextArtifact(container, a, url);
      container.appendChild(
        el(
          "div",
          "bio-summary",
          `${parsed.format} · ${translate("viewer.genome.features", parsed.features.length.toLocaleString(), parsed.chromosomes.length)}`,
        ),
      );
      if (parsed.invalid) {
        container.appendChild(
          el(
            "div",
            "renderer-note",
            translate("viewer.genome.invalid", parsed.invalid.toLocaleString()),
          ),
        );
      }
      const grouped = new Map<string, GenomeFeature[]>();
      parsed.features.forEach((feature) => {
        const list = grouped.get(feature.chrom) || [];
        list.push(feature);
        grouped.set(feature.chrom, list);
      });
      const tracks = el("div", "genome-tracks");
      let budget = 500;
      parsed.chromosomes.slice(0, 24).forEach((chromosome) => {
        const row = el("section", "genome-row");
        const head = el("div", "genome-head");
        head.appendChild(el("strong", null, chromosome.chrom));
        head.appendChild(
          el(
            "span",
            null,
            `${chromosome.start.toLocaleString()}–${chromosome.end.toLocaleString()} · ${chromosome.count}`,
          ),
        );
        row.appendChild(head);
        const svg = svgElement("svg", {
          viewBox: "0 0 1000 58",
          role: "img",
          "aria-label": `${chromosome.chrom} genome track`,
        });
        svg.appendChild(svgElement("line", { x1: 18, y1: 29, x2: 982, y2: 29, class: "genome-axis" }));
        const span = Math.max(1, chromosome.end - chromosome.start);
        const features = (grouped.get(chromosome.chrom) || []).slice(0, Math.max(0, budget));
        budget -= features.length;
        features.forEach((feature, index) => {
          const x = 18 + 964 * ((feature.start - chromosome.start) / span);
          const width = Math.max(2, 964 * ((feature.end - feature.start) / span));
          const rect = svgElement("rect", {
            x: x.toFixed(2),
            y: 9 + (index % 5) * 8,
            width: Math.min(982 - x, width).toFixed(2),
            height: 6,
            rx: 2,
            class: `genome-feature genome-${String(feature.type || "feature").replace(/[^a-z0-9_-]/gi, "").toLowerCase()}`,
          });
          const title = svgElement("title");
          title.textContent = `${feature.label} · ${feature.chrom}:${feature.start + 1}-${feature.end} · ${feature.type}`;
          rect.appendChild(title);
          svg.appendChild(rect);
        });
        row.appendChild(svg);
        tracks.appendChild(row);
      });
      container.appendChild(tracks);
      const details = el("details", "genome-descriptors");
      details.appendChild(el("summary", null, translate("viewer.genome.list")));
      parsed.features.slice(0, 300).forEach((feature) => {
        const row = el("div", "genome-descriptor");
        row.appendChild(el("code", null, `${feature.chrom}:${feature.start + 1}-${feature.end}`));
        row.appendChild(el("span", "genome-type", feature.type));
        row.appendChild(el("span", "genome-label", feature.label));
        details.appendChild(row);
      });
      container.appendChild(details);
    })
    .catch(readFailure(container, a, url, () => renderGenomeTrack(container, a, url)));
}

function chemistryElementColor(element: string): string {
  return (
    ({
      C: "#38434f",
      N: "#2563eb",
      O: "#dc2626",
      S: "#ca8a04",
      P: "#ea580c",
      F: "#16a34a",
      CL: "#16a34a",
      BR: "#9a3412",
      I: "#7e22ce",
      H: "#64748b",
    } as Record<string, string>)[String(element || "").toUpperCase()] || "#475569"
  );
}

function molecule2dSvg(model: MolfileModel | null | undefined): SVGElement | null {
  if (!model || !model.atoms.length) return null;
  const xs = model.atoms.map((atom) => atom.x);
  const ys = model.atoms.map((atom) => atom.y);
  const minX = Math.min(...xs);
  const maxX = Math.max(...xs);
  const minY = Math.min(...ys);
  const maxY = Math.max(...ys);
  if (model.atoms.length > 1 && Math.abs(maxX - minX) < 1e-8 && Math.abs(maxY - minY) < 1e-8) {
    return null;
  }
  const width = 900,
    height = 520,
    pad = 64;
  const sx = Math.max(1e-6, maxX - minX);
  const sy = Math.max(1e-6, maxY - minY);
  const scale = Math.min((width - pad * 2) / sx, (height - pad * 2) / sy);
  const usedW = sx * scale;
  const usedH = sy * scale;
  const point = (atom: { x: number; y: number }) => ({
    x: (width - usedW) / 2 + (atom.x - minX) * scale,
    y: height - ((height - usedH) / 2 + (atom.y - minY) * scale),
  });
  const svg = svgElement("svg", {
    viewBox: `0 0 ${width} ${height}`,
    role: "img",
    "aria-label": model.title || "2D molecule",
  });
  model.bonds.forEach((bond) => {
    const p1 = point(model.atoms[bond.a] || { x: 0, y: 0 });
    const p2 = point(model.atoms[bond.b] || { x: 0, y: 0 });
    const dx = p2.x - p1.x;
    const dy = p2.y - p1.y;
    const length = Math.max(1, Math.hypot(dx, dy));
    const nx = (-dy / length) * 4;
    const ny = (dx / length) * 4;
    const count = Math.max(1, Math.min(3, bond.order));
    for (let index = 0; index < count; index++) {
      const offset = index - (count - 1) / 2;
      svg.appendChild(
        svgElement("line", {
          x1: p1.x + nx * offset,
          y1: p1.y + ny * offset,
          x2: p2.x + nx * offset,
          y2: p2.y + ny * offset,
          class: "chem-bond",
        }),
      );
    }
  });
  model.atoms.forEach((atom) => {
    const p = point(atom);
    svg.appendChild(svgElement("circle", { cx: p.x, cy: p.y, r: 13, class: "chem-atom-bg" }));
    const label = svgElement("text", {
      x: p.x,
      y: p.y + 5,
      class: "chem-atom",
      fill: chemistryElementColor(atom.element),
      "text-anchor": "middle",
    });
    label.textContent = atom.element;
    svg.appendChild(label);
  });
  return svg;
}

export function renderChemistry2D(container: HTMLElement, a: ArtifactRow, url: string): void {
  if (readWorkbenchFlag()) {
    const bar = el("div", "wb-ketcher-bar");
    const open = el("button", "solid-btn small", translate("wb.ketcher.edit"));
    open.onclick = () => {
      callWindow("openKetcher", a);
    };
    bar.appendChild(open);
    container.appendChild(bar);
  }
  fetchArtifactText(url, { signal: previewReadSignal(container) })
    .then((text) => {
      if (!container.isConnected) return;
      const runtime = scientificRenderers();
      const model = runtime && runtime.parseMolfile(text);
      const drawing = molecule2dSvg(model || null);
      const wrap = el("div", "chemistry-view");
      if (drawing && model) {
        const head = el(
          "div",
          "bio-summary",
          `${model.title} · ${model.atoms.length} atoms · ${model.bonds.length} bonds`,
        );
        wrap.appendChild(head);
        wrap.appendChild(drawing);
      } else {
        wrap.appendChild(el("div", "renderer-note", translate("viewer.chem.fallback")));
        const smiles = runtime ? runtime.smilesLines(text) : [];
        if (/\.(smi|smiles)$/i.test(String(a.filename || "")) && smiles.length) {
          const list = el("div", "smiles-list");
          smiles.forEach((item) => {
            const row = el("div", "smiles-row");
            row.appendChild(el("span", "smiles-name", item.name));
            row.appendChild(el("code", "smiles-code", item.smiles));
            list.appendChild(row);
          });
          wrap.appendChild(list);
        }
      }
      const details = el("details", "chem-source");
      details.appendChild(el("summary", null, translate("viewer.chem.source")));
      const slice = previewSlice(text, CHEMISTRY_SOURCE_PREVIEW_CHARACTERS);
      const pre = el("pre");
      pre.textContent = slice.shown;
      details.appendChild(pre);
      wrap.appendChild(details);
      container.appendChild(wrap);
      if (slice.truncated) partialPreview(container, a, url, slice.shown.length);
    })
    .catch(readFailure(container, a, url, () => renderChemistry2D(container, a, url)));
}

export function renderLatexArtifact(container: HTMLElement, a: ArtifactRow, url: string): void {
  fetchArtifactText(url, { signal: previewReadSignal(container) })
    .then((text) => {
      if (!container.isConnected) return;
      const runtime = scientificRenderers();
      const blocks: LatexBlock[] = runtime ? runtime.latexPreview(text) : [];
      const wrap = el("div", "latex-view");
      const tabs = el("div", "latex-tabs");
      const previewButton = el("button", "latex-tab active", translate("viewer.latex.preview"));
      const sourceButton = el("button", "latex-tab", translate("viewer.latex.source"));
      tabs.appendChild(previewButton);
      tabs.appendChild(sourceButton);
      wrap.appendChild(tabs);
      const preview = el("article", "latex-preview");
      blocks.forEach((block) => {
        const level = Math.max(2, Math.min(4, (block.level || 1) + 1));
        const node =
          block.kind === "heading"
            ? document.createElement("h" + level)
            : el(block.kind === "math" ? "div" : "p", block.kind === "math" ? "latex-math" : null);
        node.textContent = block.text;
        preview.appendChild(node);
      });
      if (!blocks.length) preview.appendChild(el("div", "renderer-note", translate("viewer.chem.fallback")));
      const slice = previewSlice(text, LATEX_SOURCE_PREVIEW_CHARACTERS);
      const source = el("pre", "renderer-source latex-source");
      source.textContent = slice.shown;
      source.classList.add("hidden");
      wrap.appendChild(preview);
      wrap.appendChild(source);
      const show = (mode: string) => {
        const isPreview = mode === "preview";
        preview.classList.toggle("hidden", !isPreview);
        source.classList.toggle("hidden", isPreview);
        previewButton.classList.toggle("active", isPreview);
        sourceButton.classList.toggle("active", !isPreview);
      };
      previewButton.onclick = () => show("preview");
      sourceButton.onclick = () => show("source");
      container.appendChild(wrap);
      if (slice.truncated) partialPreview(container, a, url, slice.shown.length);
    })
    .catch(readFailure(container, a, url, () => renderLatexArtifact(container, a, url)));
}

export function renderDownloadArtifact(container: HTMLElement, a: ArtifactRow, url: string): void {
  container.replaceChildren();
  const ct = String(a.content_type || "").toLowerCase();
  const nm = String(a.filename || "").toLowerCase();
  if (ct.startsWith("text/") || /json|xml|javascript/.test(ct) || TEXT_EXT.test(nm)) {
    return renderTextArtifact(container, a, url);
  }
  renderDownloadCard(container, a, url);
}

/** The download tile itself, for callers that already know the bytes are not text. */
function renderDownloadCard(container: HTMLElement, a: ArtifactRow, url: string): void {
  const card = el("div", "download-artifact");
  card.appendChild(iconEl("package", 28));
  card.appendChild(el("strong", null, a.filename || "artifact"));
  card.appendChild(el("span", null, translate("viewer.downloadOnly")));
  const link = el("a", "solid-btn small", translate("common.download"));
  link.href = url;
  link.setAttribute("download", a.filename || "artifact");
  card.appendChild(link);
  container.appendChild(card);
}

function runIsland(name: string, ...args: unknown[]): boolean {
  const fn = hostWindow()[name];
  if (!isReady(fn)) return false;
  (fn as (...inner: unknown[]) => unknown)(...args);
  return true;
}

function renderImageGlue(content: HTMLElement, a: ArtifactRow, url: string): void {
  if (runIsland("renderAnnotatableImage", content, a, url)) return;
  const frame = el("div", "renderer-image-frame");
  const img = el("img");
  img.alt = a.filename || "artifact";
  frame.appendChild(img);
  content.appendChild(frame);
  const reveal = attachImageReveal(frame, img, {
    aspectRatio: "4 / 3",
    onError: () => {
      if (!content.isConnected) return;
      rendererFailure(content, a, url, undefined, () => renderImageGlue(content, a, url));
    },
  });
  const signal = previewReadSignal(content);
  signal?.addEventListener("abort", () => reveal.dispose(), { once: true });
  readArtifactBytes(url, { signal })
    .then((bytes) => {
      if (!content.isConnected) return;
      img.src = previewObjectUrl(
        bytes,
        artifactMediaType(a.filename, a.content_type, "application/octet-stream"),
        content,
      );
    })
    .catch((error: unknown) => {
      if (isArtifactReadAborted(error) || !content.isConnected) return;
      reveal.markError();
      rendererFailure(content, a, url, error, () => renderImageGlue(content, a, url));
    });
}

function renderPdfGlue(content: HTMLElement, a: ArtifactRow, url: string): void {
  if (content.closest?.("#dock-viewer")) {
    renderDockPdf(content, a, url);
    return;
  }
  renderPdfOriginal(content, a, url, "1");
}

function renderPdfOriginal(content: HTMLElement, a: ArtifactRow, url: string, page: string): HTMLIFrameElement {
  const frame = el("iframe");
  applyArtifactIframeSandbox(frame, "pdf");
  frame.dataset.currentPage = page;
  if (content.closest?.("#dock-viewer")) {
    frame.style.cssText = "width:100%;min-height:420px;height:65vh;border:0";
    frame.title = a.filename || "PDF";
  }
  content.appendChild(frame);
  const load = (): void => {
    readArtifactBytes(url, { signal: previewReadSignal(content) })
      .then((bytes) => {
        if (!content.isConnected) return;
        // A page chosen in the locator while the bytes were still arriving is
        // recorded on the frame; open the blob at that page, not page one.
        const page = frame.dataset.currentPage || "1";
        frame.src =
          previewObjectUrl(bytes, "application/pdf", content) + "#page=" + encodeURIComponent(page);
      })
      .catch((error: unknown) => {
        if (isArtifactReadAborted(error) || !content.isConnected) return;
        // Fail into a sibling of the frame: the locator-comments panel shares
        // `content` and must survive a preview that could not be read.
        const failure = el("div", "renderer-pdf-failure");
        content.insertBefore(failure, frame);
        frame.hidden = true;
        rendererFailure(failure, a, url, error, () => {
          failure.remove();
          frame.hidden = false;
          load();
        });
      });
  };
  load();
  if (readWorkbenchFlag() && !content.closest?.("#dock-viewer")) callWindow("renderLocatorComments", content, a, "pdf", frame);
  return frame;
}

function renderDockPdf(content: HTMLElement, a: ArtifactRow, url: string): void {
  const controls = el("div", "renderer-controls");
  const original = el("button", "outline-btn small", "原版 PDF");
  const text = el("button", "outline-btn small", "文本定位与批注");
  const ask = el("button", "outline-btn small", "追问选中页");
  const pageInput = el("input");
  pageInput.type = "number";
  pageInput.min = "1";
  pageInput.setAttribute("aria-label", "PDF 页码");
  const locator = activeArtifactLocator(a);
  let page = /^pdf/i.test(locator?.kind || "") ? targetIndex(locator, "page") || 1 : 1;
  pageInput.value = String(page);
  const pdf = el("div");
  const reader = el("div");
  const mount = el("div");
  reader.appendChild(mount);
  controls.append(original, text, pageInput, ask);
  content.append(controls, pdf, reader);
  let frame: HTMLIFrameElement | undefined;
  let stop: (() => void) | undefined;
  let textMode = false;
  const selectedPage = () => textMode
    ? Number(reader.querySelector<HTMLElement>("[data-page-number]")?.dataset.pageNumber) || page
    : page;
  const paint = (showText: boolean) => {
    page = selectedPage();
    pageInput.value = String(page);
    textMode = showText;
    original.setAttribute("aria-pressed", String(!showText));
    text.setAttribute("aria-pressed", String(showText));
    pdf.hidden = showText;
    reader.hidden = !showText;
    pageInput.hidden = showText;
    if (showText) {
      if (!stop) {
        stop = mountArtifactPreview(mount, PdfPageViewer, { document: documentInput(a), page, jump: locator?.jump });
        renderLocatorComments(reader, a, "pdf", null, selectedPage);
      }
    } else {
      if (!frame) frame = renderPdfOriginal(pdf, a, url, String(page));
      else setOriginalPage(page);
      if (stop) {
        stop();
        reader.querySelector(".wb-locator")?.remove();
        stop = undefined;
      }
    }
  };
  function setOriginalPage(value: number) {
    if (frame && frame.dataset.currentPage !== String(value)) {
      frame.dataset.currentPage = String(value);
      if (frame.getAttribute("src")) frame.src = frame.src.split("#", 1)[0] + "#page=" + value;
    }
  }
  original.onclick = () => paint(false);
  text.onclick = () => paint(true);
  ask.onclick = () => {
    const n = selectedPage();
    const selection = window.getSelection();
    const quote = selection?.anchorNode && reader.contains(selection.anchorNode) ? selection.toString().slice(0, 1000) : "";
    openArtifactAside(a, `PDF · 第 ${n} 页`, `第 ${n} 页${quote ? "\n" + quote : ""}`, `pdf:${n}`);
  };
  pageInput.onchange = () => {
    page = Math.max(1, Math.floor(Number(pageInput.value) || 1));
    pageInput.value = String(page);
    setOriginalPage(page);
  };
  paint(/^pdf/i.test(locator?.kind || ""));
}

function renderHtmlPreviewGlue(content: HTMLElement, a: ArtifactRow): void {
  renderHtmlPreview(content, a);
  if (readWorkbenchFlag()) callWindow("renderLocatorComments", content, a, "html");
}

function renderMolecule3dGlue(content: HTMLElement, a: ArtifactRow, url: string, nm: string): void {
  if (runIsland("molecule", content, url, nm, a)) return;
  // Degraded path when the 3Dmol island is not mounted: the coordinates as
  // text, still under the main preview budget and cancellable.
  fetchArtifactText(url, { signal: previewReadSignal(content) })
    .then((text) => {
      if (!content.isConnected) return;
      const slice = previewSlice(text, MOLECULE_FALLBACK_PREVIEW_CHARACTERS);
      const pre = el("pre");
      pre.style.padding = "16px";
      pre.textContent = slice.shown;
      content.appendChild(pre);
      if (slice.truncated) partialPreview(content, a, url, slice.shown.length);
    })
    .catch(readFailure(content, a, url, () => renderMolecule3dGlue(content, a, url, nm)));
}

export function renderArtifactDescriptor(
  body: HTMLElement,
  a: ArtifactRow,
  descriptor: ReturnType<typeof compatibilityRendererDescriptor>,
): void {
  body.replaceChildren();
  const renderer = descriptor.renderer || {};
  const nm = String(a.filename || "").toLowerCase();
  const rendererId = localRendererId(nm) || renderer.renderer_id || "download";
  // F4: freeze the read target once for this paint. Every renderer, the
  // expansion and the download use this exact target and URL, so a version
  // published after this paint cannot move part of the preview to new bytes.
  const target = artifactMetadataTarget(a);
  const shell = el("div", "renderer-shell");
  shell.dataset.rendererId = rendererId;
  const meta = el("div", "renderer-meta");
  meta.appendChild(el("span", "renderer-name", publicText(renderer.label || rendererId, 80)));
  const match =
    descriptor.matched_by === "compatibility"
      ? translate("viewer.renderer.compat")
      : translate("viewer.renderer.matched", publicText(descriptor.matched_by || "metadata", 30));
  meta.appendChild(el("span", "renderer-detail", match));
  if (descriptor.matched_by === "compatibility") {
    // The compatibility descriptor is what a failed catalog read degrades to.
    // Retrying re-requests the catalog and the server descriptor in place, so
    // a recovered catalog (and its declared capabilities) applies without a
    // page reload; a still-failing read just degrades again.
    const retry = el("button", "outline-btn small", filesT("viewer.renderer.retry"));
    retry.onclick = () => {
      renderArtifactBody(body, a);
    };
    meta.appendChild(retry);
  }
  if (target._exactVersion) {
    meta.appendChild(
      el(
        "span",
        "renderer-version",
        translate("viewer.renderer.version", publicText(String(target.version_id), 12)),
      ),
    );
  } else {
    // No version identity: the preview reads latest, and this is visible.
    meta.appendChild(el("span", "renderer-version", filesT("viewer.preview.latest")));
  }
  shell.appendChild(meta);
  const content = el("div", "renderer-content");
  shell.appendChild(content);
  body.appendChild(shell);
  const url = artUrl(target);
  const props = { artifact: target, url };
  const dock = !!body.closest?.("#dock-viewer");
  if (rendererId === "image") {
    renderImageGlue(content, target, url);
    if (dock) {
      const details = el("details");
      const summary = el("summary", null, "印刷预检");
      const panel = el("div");
      details.append(summary, panel);
      let stop: (() => void) | undefined;
      details.ontoggle = () => {
        if (details.open && !stop) stop = mountArtifactPreview(panel, FigurePreflight,
          { ...props, image: content.querySelector("img") || undefined });
        else if (!details.open && stop) { stop(); stop = undefined; }
      };
      content.appendChild(details);
    }
  }
  else if (rendererId === "rich-doc") {
    const locator = activeArtifactLocator(target);
    const index = /docx|para/i.test(locator?.kind || "") ? targetIndex(locator, "index") : undefined;
    mountArtifactPreview(content, DocxViewerEditor, { document: documentInput(target), index, jump: locator?.jump });
  }
  else if (rendererId === "legacy-doc") {
    const note = nm.endsWith(".docm") ? "宏启用的 Word 文档仅供下载，预览器不会运行宏。"
      : "旧版 Word .doc 文件可下载阅读。转换为 .docx 后可在画布中定位和编辑。";
    content.appendChild(el("div", "renderer-note", note));
    previewDownload(content, target, url);
  }
  else if (rendererId === "matrix") mountArtifactPreview(content, MatrixPreview, props);
  else if (rendererId === "chart") mountArtifactPreview(content, ChartPreview, props);
  else if (rendererId === "tree") mountArtifactPreview(content, TreePreview, props);
  else if (rendererId === "references") mountArtifactPreview(content, ReferenceLedger, props);
  else if (dock && rendererId === "chemistry-2d" && !nm.endsWith(".mol2")) mountArtifactPreview(content, MoleculeGrid, props);
  else if (dock && rendererId === "genome-track") mountArtifactPreview(content, GenomePreview, props);
  else if (dock && (rendererId === "sequence" || rendererId === "msa")) {
    mountArtifactPreview(content, SequencePreview, { ...props, alignment: rendererId === "msa" });
  }
  else if (rendererId === "pdf") renderPdfGlue(content, target, url);
  else if (rendererId === "html-preview") renderHtmlPreviewGlue(content, target);
  else if (rendererId === "molecule-3d") renderMolecule3dGlue(content, target, url, nm);
  else if (rendererId === "chemistry-2d") renderChemistry2D(content, target, url);
  else if (rendererId === "genome-track") renderGenomeTrack(content, target, url);
  else if (rendererId === "sequence") renderSequenceArtifact(content, target, url);
  else if (rendererId === "msa") renderAlignmentArtifact(content, target, url);
  else if (rendererId === "latex") renderLatexArtifact(content, target, url);
  else if (rendererId === "markdown") renderMarkdownArtifact(content, target, url);
  else if (rendererId === "notebook") renderNotebookArtifact(content, target, url);
  else if (rendererId === "table") renderTableArtifact(content, target, url, renderer);
  else if (rendererId === "text") renderTextArtifact(content, target, url);
  else renderDownloadArtifact(content, target, url);
}

/**
 * app.js:8637-8647.
 *
 * A descriptor paints only while this call's loading row is still in the
 * document. The guard used to be a counter on `body`, but `renderViewer`
 * builds a fresh body every time, so a late descriptor for the previous
 * artifact always matched its own counter and ran its glue: molecule()
 * tore down the 3Dmol viewer now showing, and the image glue dropped the
 * annotation draft being written. The row detaches with its body, and when
 * any later render (or another modal) clears a reused body.
 */
export function renderArtifactBody(body: HTMLElement, a: ArtifactRow): void {
  // A new artifact (or a repaint) owns the viewer: anything the previous view
  // was still reading is no longer needed, and its blob URLs (a notebook's
  // images included) are released by `beginPreviewRead` below. The new read is
  // bound to this body, so replacing the body (or closing the viewer) aborts
  // exactly that read.
  // The molecule island keeps its own abort controller. Replacing the view
  // has to cancel that read here: the next renderer may not be a structure,
  // so waiting for `molecule()` would leave the previous bytes downloading.
  molTeardown(body);
  const signal = beginPreviewRead(body);
  const target = artifactMetadataTarget(a);
  body.replaceChildren();
  const loading = el("div", "renderer-loading");
  loading.appendChild(iconEl("loader", 16, "spin"));
  loading.appendChild(el("span", null, translate("viewer.loading")));
  body.appendChild(loading);
  artifactRendererDescriptor(target)
    .then((descriptor) => {
      if (signal.aborted || !loading.isConnected) return;
      renderArtifactDescriptor(body, target, descriptor);
    })
    .catch(() => {
      if (signal.aborted || !loading.isConnected) return;
      renderArtifactDescriptor(body, target, compatibilityRendererDescriptor(target));
    });
}
