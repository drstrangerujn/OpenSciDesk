/**
 * PDF / HTML locator comments. Port of app.js:10835-10897.
 */

import { annotations, currentId } from "../stores/session";
import { api, apiErrorText, previewReadSignal } from "../features/artifacts/api";
import type { ArtifactLocator, ArtifactRow } from "../features/artifacts/types";
import { artifactBinding, artifactRendererVersion, artifactTabKey } from "../features/artifacts/cache";
import { applyArtifactDeepLink, dockOpen, openViewer, setActiveTab } from "../features/artifacts/ui";
import { artifacts, dockArtifact } from "../stores/artifacts";
import { openTabs, provMode } from "../stores/ui";
import { rememberMolView } from "./mol";
import { hint } from "../features/sessions/chrome";
import { el } from "./dom";
import { callWindow, translate } from "./host";
import { loadAnnotations, type Annotation } from "./annot";

type Reveal = ArtifactLocator & { jump: number; session: string | null };
let reveal: Reveal | undefined;
let jump = 0;

export function activeArtifactLocator(a: ArtifactRow): Reveal | undefined {
  return reveal?.artifact_id === a.id && reveal.session === currentId.value &&
    (!reveal.version_id || reveal.version_id === artifactRendererVersion(a)) ? reveal : undefined;
}

export function revealArtifactLocator(detail: unknown): void {
  if (detail == null || typeof detail !== "object") return;
  const input = detail as Partial<ArtifactLocator>;
  const target = input.target && typeof input.target === "object"
    ? input.target as Partial<ArtifactLocator> : {};
  const locator = { ...target, ...input };
  if (typeof locator.kind !== "string") return;
  if (locator.version_id != null && typeof locator.version_id !== "string") return;
  const tabs = openTabs.value as ArtifactRow[];
  const known = [dockArtifact.value as ArtifactRow | null, ...tabs, ...(artifacts.value as ArtifactRow[])]
    .filter((row): row is ArtifactRow => !!row?.id);
  const name = typeof locator.target === "string" ? locator.target : "";
  const matching = known.filter((row) => name && row.filename === name);
  const resolved = new Set(matching.map((row) => row.id));
  const artifactId = typeof locator.artifact_id === "string" && locator.artifact_id
    ? locator.artifact_id : resolved.size === 1 ? matching[0]?.id : undefined;
  if (!artifactId) return;
  const versionId = locator.version_id || null;
  reveal = { ...locator, artifact_id: artifactId, kind: locator.kind, jump: ++jump, session: currentId.value };
  const selected = tabs.find((row) => row.id === artifactId &&
    (versionId ? row._exactVersion && row.version_id === versionId : !row._exactVersion));
  const source = known.find((row) => row.id === artifactId);
  dockOpen();
  provMode.value = false;
  if (selected) setActiveTab(artifactTabKey(selected));
  else if (source && !versionId && !source._exactVersion) {
    void openViewer({ ...source, version_id: undefined, latest_version_id: artifactRendererVersion(source) });
  } else void applyArtifactDeepLink({ artifactId, versionId }, source ?? undefined);
}

if (typeof window !== "undefined") {
  window.addEventListener("osd:reveal-locator", (event) => {
    revealArtifactLocator((event as CustomEvent<unknown>).detail);
  });
}

export function openArtifactAside(a: ArtifactRow, label: string, excerpt = "", locator?: string): void {
  const { artifact_id, version_id } = artifactBinding(a);
  window.dispatchEvent(new CustomEvent("osd:open-aside", { detail: {
    session_id: currentId.value || a.root_frame_id,
    anchor_key: JSON.stringify([artifact_id, version_id ?? null, locator ?? null]),
    artifact_id,
    version_id,
    filename: a.filename,
    title: a.filename || "Artifact",
    excerpt: excerpt || label,
    tab_label: label,
  } }));
}

type PdfPage = { page?: number; text?: string };

export function renderLocatorComments(
  container: HTMLElement,
  a: ArtifactRow,
  kind: string,
  viewer?: HTMLIFrameElement | null,
  currentPage?: () => number,
): void {
  const box = el("div", "wb-locator");
  box.appendChild(el("div", "wb-locator-title", translate("wb.locator.title")));
  const quote = el("textarea", "wb-locator-quote");
  quote.placeholder = translate("wb.locator.quote");
  const selector = el("input", "wb-locator-selector");
  selector.placeholder = translate("wb.locator.selector");
  const comment = el("textarea", "wb-locator-body");
  comment.placeholder = translate("wb.locator.body");
  const save = el("button", "solid-btn small", translate("common.save"));
  const preview = el("pre", "wb-locator-preview");
  let pdfPage: HTMLInputElement | null = null;
  let pdfPages: PdfPage[] = [];
  const selectPdfPage = (value: unknown): number => {
    if (!pdfPage) return 1;
    const page = Math.max(1, Math.floor(Number(value) || 1));
    pdfPage.value = String(page);
    if (viewer && viewer.dataset.currentPage !== String(page)) {
      viewer.dataset.currentPage = String(page);
      // No src yet means the bounded preview read is still in flight. Never
      // fall back to the raw artifact URL (an unbudgeted, uncancellable read);
      // the PDF glue opens its blob at `currentPage` when the bytes arrive.
      if (viewer.src) {
        viewer.src = viewer.src.split("#", 1)[0] + "#page=" + encodeURIComponent(String(page));
      }
    }
    const extracted = pdfPages.find((item) => Number(item && item.page) === page);
    preview.textContent = extracted ? String(extracted.text || "").slice(0, 4000) : "";
    return page;
  };
  if (kind === "pdf") {
    const pageControls = el("div", "wb-pdf-page-controls");
    const label = el("label", "wb-pdf-page-label", translate("wb.locator.pdfPage"));
    pdfPage = el("input", "wb-pdf-page");
    pdfPage.type = "number";
    pdfPage.min = "1";
    pdfPage.step = "1";
    pdfPage.value = viewer?.dataset.currentPage || "1";
    label.appendChild(pdfPage);
    pageControls.appendChild(label);
    const previous = el("button", "outline-btn small", translate("wb.locator.pdfPrev"));
    previous.type = "button";
    const next = el("button", "outline-btn small", translate("wb.locator.pdfNext"));
    next.type = "button";
    previous.onclick = () => selectPdfPage(Number(pdfPage && pdfPage.value) - 1);
    next.onclick = () => selectPdfPage(Number(pdfPage && pdfPage.value) + 1);
    pdfPage.onchange = () => selectPdfPage(pdfPage && pdfPage.value);
    pageControls.appendChild(previous);
    pageControls.appendChild(next);
    box.appendChild(pageControls);
  }
  if (kind === "html") box.appendChild(selector);
  box.appendChild(quote);
  box.appendChild(comment);
  box.appendChild(save);
  box.appendChild(preview);
  container.appendChild(box);
  const endpoint = kind === "pdf" ? "pdf-text" : "html-outline";
  // These legacy outline routes resolve by ID. Use them only for unversioned files.
  if (!artifactRendererVersion(a)) api(`/artifacts/${encodeURIComponent(a.id)}/${endpoint}`, {
    signal: previewReadSignal(container),
  })
    .then((payload) => {
      const rec = payload && typeof payload === "object" ? (payload as Record<string, unknown>) : {};
      if (kind === "pdf") {
        pdfPages = Array.isArray(rec.pages) ? (rec.pages as PdfPage[]) : [];
        selectPdfPage(pdfPage && pdfPage.value);
      } else {
        const elements = Array.isArray(rec.elements) ? (rec.elements as Array<Record<string, unknown>>) : [];
        preview.textContent = elements
          .map((item) => (item.selector || item.tag) + " " + (item.text || ""))
          .join("\n")
          .slice(0, 4000);
      }
    })
    .catch(() => {
      preview.textContent = "";
    });
  save.onclick = async () => {
    if (!currentId.value || !String(comment.value || "").trim()) return;
    save.disabled = true;
    try {
      const fid = currentId.value;
      const existing = (annotations.value as Annotation[] | null) || [];
      const nextNumber = existing.reduce((max, item) => Math.max(max, Number(item.number) || 0), 0) + 1;
      const next: Annotation = {
        id: `local-${Date.now()}-${nextNumber}`,
        number: nextNumber,
        ...artifactBinding(a),
        artifact_name: a.filename || "",
        kind,
        body: comment.value,
        status: "open",
        locator:
          kind === "pdf"
            ? { page: Math.max(1, currentPage?.() || selectPdfPage(pdfPage && pdfPage.value)), quote: quote.value }
            : { selector: selector.value, quote: quote.value },
      };
      annotations.value = existing.concat([next]);
      comment.value = "";
      hint(translate("wb.locator.saved"));
      if (fid === currentId.value) void loadAnnotations(fid);
    } catch (error) {
      hint(translate("wb.locator.err", apiErrorText(error)), true);
    }
    save.disabled = false;
  };
}

/* ─── Wave 3A: the unified artifact entry point ──────────────────────────── */

export type OpenArtifactPane = "dock" | "split";

export type OpenArtifactAtOptions = {
  /** Mount into the split pane instead of the primary dock. */
  pane?: OpenArtifactPane;
};

function knownRowFor(artifactId: string, supplied?: ArtifactRow): ArtifactRow | undefined {
  if (supplied && supplied.id === artifactId) return supplied;
  const tabs = (openTabs.value as ArtifactRow[]) || [];
  const listed = (artifacts.value as ArtifactRow[]) || [];
  const docked = dockArtifact.value as ArtifactRow | null;
  return [docked, ...tabs, ...listed].find((row) => row && row.id === artifactId) ?? undefined;
}

/**
 * Open an artifact — by row or by id, optionally at an exact version and
 * optionally at a structured locator (`csv_cell`, `image`, `figure`,
 * `table`, `chart`, `matrix`, `mol`, `pdf_page`, `docx_paragraph`,
 * `markdown_line`, `latex_line`). Locator handling normalizes through
 * `revealArtifactLocator`, so the matching renderer receives the active
 * locator exactly as the deep-link path delivers it; a `mol` locator with a
 * camera view restores that view when the structure opens.
 */
export function openArtifactAt(
  target: ArtifactRow | string,
  versionId?: string | null,
  locator?: ArtifactLocator,
  options?: OpenArtifactAtOptions,
): void {
  const artifactId = typeof target === "string" ? target : target && target.id;
  if (!artifactId) return;
  const row = knownRowFor(artifactId, typeof target === "object" ? target : undefined);

  // The split pane is its own viewer session, not the singleton dock tab.
  if (options?.pane === "split") {
    const splitRow = row ?? ({ id: artifactId, ...(versionId ? { version_id: versionId } : {}) } as ArtifactRow);
    const viaSplit = callWindow("openArtifactInSplitPane", splitRow);
    if (viaSplit !== undefined) return;
    // No split pane mounted: fall through to the dock below.
  }

  const molView = locator && (locator as { view?: unknown }).view;
  if (locator && typeof locator.kind === "string") {
    if (locator.kind === "mol" && Array.isArray(molView) && molView.every((value) => typeof value === "number")) {
      // Seed the structure's remembered camera so its 3Dmol boot restores it.
      rememberMolView(artifactId, { camera: molView as number[] });
    }
    revealArtifactLocator({
      ...locator,
      artifact_id: row?.id || artifactId,
      version_id: versionId ?? locator.version_id ?? (row ? artifactRendererVersion(row) || null : null),
      target: typeof locator.target === "string" ? locator.target : row?.filename,
    });
    return;
  }

  if (versionId) {
    dockOpen();
    provMode.value = false;
    void applyArtifactDeepLink({ artifactId, versionId }, row ?? undefined);
    return;
  }
  const latest = row ?? ({ id: artifactId } as ArtifactRow);
  if (latest.version_id && !latest._exactVersion) {
    void openViewer({ ...latest, version_id: String(latest.version_id) });
    return;
  }
  void openViewer(latest);
}
