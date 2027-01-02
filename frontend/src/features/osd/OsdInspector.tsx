import { showToast } from "../chrome/toast";
import { lazy, Suspense } from "preact/compat";
import { useEffect, useRef, useState } from "preact/hooks";
import { LANG } from "../../i18n/runtime";
import { AsideDrawer } from "../aside/AsideDrawer";
import { useReadingNav } from "../md/reading-nav";
import { renderMd } from "../md/render";
import { artifacts, artifactsFrameId, dockArtifact } from "../../stores/artifacts";
import { activeTab, dock, openTabs } from "../../stores/ui";
import { asArtifactList, fetchArtifactText } from "../artifacts/api";
import { artUrl, artifactTabKey } from "../artifacts/cache";
import type { ArtifactRow } from "../artifacts/types";
import { OPEN_RICH_DOC_EVENT, setActiveTab } from "../artifacts/ui";
import { osd, type Anchor, type Finding, type GateReceipt, type ReviewReceipt, type Scope, type ScienceExport, type ScienceExportInclude } from "./api";
import { isInternalPlumbingFilename } from "../artifacts/files-index";
import { showInternalArtifacts } from "../artifacts/state";
import { plainCopy } from "./plain-copy";
import { Feedback, Section, useAction, useRead, workspaceScope } from "./ui";

// Bundle split: the heavy panes and document viewers load on first use,
// mirroring LatexSplitEditor. `focusAnchor` is inlined below (D6) so this
// module does not statically reach DocxViewerEditor at all and the editor
// really is a separate chunk.
const LatexSplitEditor = lazy(() => import("./LatexSplitEditor").then((module) => ({ default: module.LatexSplitEditor })));
const ReviewPane = lazy(() => import("./ReviewPane").then((module) => ({ default: module.ReviewPane })));
const LineagePane = lazy(() => import("./LineagePane").then((module) => ({ default: module.LineagePane })));
const DocxViewerEditor = lazy(() => import("./DocxViewerEditor").then((module) => ({ default: module.DocxViewerEditor })));
const PdfPageViewer = lazy(() => import("./PdfPageViewer").then((module) => ({ default: module.PdfPageViewer })));

/** Focus and scroll a located anchor, as DocxViewerEditor.focusAnchor does. */
function focusAnchor(target: HTMLElement | null | undefined) {
  target?.focus({ preventScroll: true });
  target?.scrollIntoView?.({ block: "nearest" });
}

const MODES = [
  ["notebook", "dock-notebook"],
  ["osd-docs", "dock-osd-docs"],
  ["osd-review", "dock-osd-review"],
  ["osd-lineage", "dock-osd-lineage"],
] as const;
const OSD_MODE_IDS = ["osd-docs", "osd-review", "osd-lineage"];

export function OsdInspectorToolbar() {
  const selected = activeTab.value;
  const tabs = openTabs.value as ArtifactRow[];
  const current = dockArtifact.value as ArtifactRow | null;
  const workbench = tabs.find((file) => current && artifactTabKey(file) === artifactTabKey(current)) ?? tabs.at(-1) ?? current;
  const workbenchPane = workbench ? "dock-viewer" : "dock-notebook";
  return <nav class="osd osd-inspector-toolbar" aria-label={plainCopy("osd.inspector.mode")}
    data-workbench={!OSD_MODE_IDS.includes(selected) ? "" : undefined}>
    {MODES.map(([mode, pane]) => <button type="button" key={mode}
      aria-pressed={selected === mode || (mode === "notebook" && !OSD_MODE_IDS.includes(selected))}
      aria-controls={mode === "notebook" ? workbenchPane : pane}
      onClick={() => setActiveTab(mode === "notebook" && workbench ? artifactTabKey(workbench) : mode)}>{plainCopy(`osd.tab.${mode}`)}</button>)}
  </nav>;
}

type DocumentType = "docx" | "pdf" | "latex" | "markdown";
type Selection = { path: string; type: DocumentType; file?: ArtifactRow; anchor?: Anchor; source?: string; jump?: number };

function documentType(path?: string | null): DocumentType | undefined {
  if (/\.doc[xm]$/i.test(path ?? "")) return "docx";
  if (/\.pdf$/i.test(path ?? "")) return "pdf";
  if (/\.(tex|latex)$/i.test(path ?? "")) return "latex";
  if (/\.(md|markdown|txt)$/i.test(path ?? "")) return "markdown";
}

const DATA_HEALTH_EXT = /\.(csv|tsv|xlsx|h5ad|rds|bib|ris|pdf)$/i;

function supportsDataHealth(file: ArtifactRow): boolean {
  return Boolean(file.filename && DATA_HEALTH_EXT.test(file.filename));
}

function openDataHealth(scope: Scope, file: ArtifactRow): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new CustomEvent("osd:data-health", {
    detail: {
      path: file.filename,
      session_id: scope.session_id,
      project_id: scope.project_id,
      artifact_id: file.artifact_id,
      version_id: file.latest_version_id,
    },
  }));
}

function candidateFile(files: ArtifactRow[], path: string) {
  const exact = files.filter((row) => row.filename === path);
  const basename = path.split(/[/\\]/).at(-1);
  const matches = exact.length ? exact : files.filter((row) => row.filename === basename);
  return matches.length === 1 ? matches[0] : undefined;
}

export function OsdInspector() {
  const scope = workspaceScope();
  return <InspectorSession key={JSON.stringify(scope)} scope={scope} />;
}

function InspectorSession({ scope }: { scope: Scope }) {
  const tab = activeTab.value;
  const opened = dock.value.open;
  const [visited, setVisited] = useState<string[]>([]);
  useEffect(() => {
    if (opened && OSD_MODE_IDS.includes(tab)) {
      setVisited((previous) => previous.includes(tab) ? previous : [...previous, tab]);
    }
  }, [tab, opened]);
  const shouldMount = (mode: string) => (opened && tab === mode) || visited.includes(mode);
  const [selection, setSelection] = useState<Selection>();
  const [review, setReview] = useState<ReviewReceipt>();
  const reviewKey =
    scope.session_id && (shouldMount("osd-docs") || shouldMount("osd-review"))
      ? scope.session_id
      : null;
  const latest = useRead((signal) => osd.review.sessionLatest(scope.session_id!, signal), reviewKey);
  useEffect(() => { if (latest.data) setReview(latest.data); }, [latest.data]);
  // Internal plumbing receipts and job logs stay out of the Docs picker and
  // the Review file helper until the reader turns them on in the Files dock.
  const sessionFiles = scope.session_id && artifactsFrameId.value === scope.session_id ? asArtifactList(artifacts.value) : [];
  const files = sessionFiles.filter((row) =>
    isInternalPlumbingFilename(row.filename)
      ? showInternalArtifacts.value
      : (row.priority || 0) >= 0);
  const selected = dockArtifact.value as ArtifactRow | null;
  const selectedInSession = selected && scope.session_id && selected.root_frame_id === scope.session_id ? selected : undefined;

  // The WS review lane pings `osd:review-updated`; refresh the record from the
  // payload at once and top it up from the persisted receipt in the background.
  // D7: one controller spans the events — each ping aborts the previous
  // top-up so a slow earlier response can never overwrite a newer state, and
  // unmount (or a session change) aborts whatever is still in flight.
  const reviewTopUp = useRef<AbortController | undefined>(undefined);
  useEffect(() => {
    const sessionId = scope.session_id;
    if (!sessionId) return;
    const onReviewUpdated = (event: Event) => {
      const detail = (event as CustomEvent<Record<string, unknown>>).detail;
      const record = detail && typeof detail === "object" ? detail : {};
      const fid = typeof record.session_id === "string" ? record.session_id
        : typeof record.root_frame_id === "string" ? record.root_frame_id : "";
      if (fid !== sessionId) return;
      const findings = Array.isArray(record.findings)
        ? record.findings
        : Array.isArray(record.review_findings)
          ? record.review_findings
          : undefined;
      const status = typeof record.status === "string" ? record.status : undefined;
      if (status || findings || record.gate_receipt || record.reviewed_artifacts) {
        setReview((current) => ({
          ...(current ?? {}),
          session_id: sessionId,
          ...(status != null ? { status } : {}),
          ...(findings ? { findings: findings as Finding[] } : {}),
          ...(Array.isArray(record.reviewed_artifacts) ? { reviewed_artifacts: record.reviewed_artifacts as string[] } : {}),
          ...(record.gate_receipt ? { gate_receipt: record.gate_receipt as GateReceipt } : {}),
        } as ReviewReceipt));
      }
      reviewTopUp.current?.abort();
      const controller = new AbortController();
      reviewTopUp.current = controller;
      void osd.review.sessionLatest(sessionId, controller.signal).then(
        (receipt) => { if (!controller.signal.aborted) setReview(receipt); },
        () => { /* an unreviewed or re-scoped session keeps the partial state */ },
      );
    };
    window.addEventListener("osd:review-updated", onReviewUpdated);
    return () => {
      window.removeEventListener("osd:review-updated", onReviewUpdated);
      reviewTopUp.current?.abort();
      reviewTopUp.current = undefined;
    };
  }, [scope.session_id]);

  useEffect(() => {
    const openRichDoc = (event: Event) => {
      const file = (event as CustomEvent<ArtifactRow>).detail;
      const path = file?.filename;
      const type = documentType(path);
      if (!path || !type) return;
      setSelection({ path, type, file });
      setActiveTab("osd-docs");
    };
    window.addEventListener(OPEN_RICH_DOC_EVENT, openRichDoc);
    return () => window.removeEventListener(OPEN_RICH_DOC_EVENT, openRichDoc);
  }, []);

  function jump(anchor: Anchor, source?: string) {
    const locatorKinds = new Set(["csv_cell", "image", "figure", "table", "chart", "matrix", "mol"]);
    if (locatorKinds.has(anchor.kind)) {
      // ReviewPane already dispatches csv_cell with resolveAnchor; other
      // artifact locators are revealed by the Files/Viewer islands.
      if (anchor.kind !== "csv_cell") {
        const file = !anchor.artifact_id ? candidateFile(files, anchor.target) : undefined;
        window.dispatchEvent(new CustomEvent("osd:reveal-locator", {
          detail: file ? { ...anchor, artifact_id: file.artifact_id ?? file.id } : anchor,
        }));
      }
      return;
    }
    const type = anchor.kind === "docx_paragraph" ? "docx" : anchor.kind === "pdf_page" ? "pdf" : "markdown";
    setSelection({
      type, path: anchor.target, source, anchor,
      file: anchor.artifact_id ? exactAnchorFile(files, anchor) : candidateFile(files, anchor.target), jump: (selection?.jump ?? 0) + 1,
    });
    setActiveTab("osd-docs");
  }

  return <>
    <div id="dock-osd-docs" class={`dock-pane${tab === "osd-docs" ? "" : " hidden"}`}>
      {shouldMount("osd-docs") && <RichViewer scope={scope} files={files} selected={selectedInSession}
        selection={selection} choose={setSelection} review={review} />}
    </div>
    <div id="dock-osd-review" class={`dock-pane${tab === "osd-review" ? "" : " hidden"}`}>
      {shouldMount("osd-review") && <Suspense fallback={<Feedback busy />}>
        <ReviewPane scope={scope} result={review} onResult={setReview}
          onJump={jump} skipInitialFetch resolveAnchor={(anchor) => {
            const file = !anchor.artifact_id && candidateFile(files, anchor.target);
            return file ? { ...anchor, artifact_id: file.artifact_id ?? file.id } : anchor;
          }} files={files.map((row) => row.filename ?? "").filter(Boolean)} visible={opened && tab === "osd-review"} />
      </Suspense>}
    </div>
    <div id="dock-osd-lineage" class={`dock-pane${tab === "osd-lineage" ? "" : " hidden"}`}>
      {shouldMount("osd-lineage") && <Suspense fallback={<Feedback busy />}>
        <LineagePane scope={scope} files={files} selected={selectedInSession} />
      </Suspense>}
    </div>
    <AsideDrawer scope={scope} visible={opened} />
  </>;
}

function RichViewer({ scope, files, selected, selection, choose, review }: {
  scope: Scope; files: ArtifactRow[]; selected?: ArtifactRow;
  selection?: Selection; choose: (selection: Selection) => void; review?: ReviewReceipt;
}) {
  const picked = selection?.file ?? selected;
  const docs = files.filter((row) => documentType(row.filename));
  // A pinned artifact and its current head can coexist in the file picker.
  if (picked?.filename && documentType(picked.filename)
    && !docs.some((row) => artifactTabKey(row) === artifactTabKey(picked))) docs.unshift(picked);
  const healthFiles = files.filter((row) => supportsDataHealth(row));
  if (picked?.filename && supportsDataHealth(picked)
    && !healthFiles.some((row) => artifactTabKey(row) === artifactTabKey(picked))) healthFiles.unshift(picked);
  const healthLabel = LANG === "en" ? "Data Health" : "数据体检";
  const active = selection ?? (picked?.filename && documentType(picked.filename)
    ? { path: picked.filename, type: documentType(picked.filename)!, file: picked } : undefined);
  const file = active?.file;
  const fileScope = file?.root_frame_id && file.root_frame_id !== scope.session_id
    ? { session_id: file.root_frame_id, project_id: file.project_id ?? undefined }
    : scope;
  const doc = active ? { ...fileScope, path: active.path, artifact_id: file?.id, version_id: file?.version_id ?? file?.latest_version_id ?? undefined } : undefined;
  // D5: `version_id` stays in the props (the viewer reads that exact version)
  // but is excluded from the key — an incoming agent version must not remount
  // the open editor and wipe edits that are not saved yet.
  const viewerKey = active ? JSON.stringify({ ...fileScope, path: active.path, artifact_id: file?.id }) : "";
  const [draft, setDraft] = useState<{ key: string; value: string }>();
  const path = draft?.key === viewerKey ? draft.value : active?.path ?? "";
  const type = documentType(path);
  return <div class="osd">
    <h2>{plainCopy("osd.docs.heading")}</h2>
    {!!docs.length && <label>{plainCopy("osd.docs.sessionDocs")}
      <select value={active?.file ? artifactTabKey(active.file) : ""} onChange={(event) => {
        const file = docs.find((row) => artifactTabKey(row) === event.currentTarget.value);
        if (!file?.filename) return;
        const format = documentType(file.filename);
        if (format) { choose({ path: file.filename, type: format, file }); setDraft(undefined); }
      }}>
        <option value="">{plainCopy("osd.docs.chooseDoc")}</option>
        {docs.map((row) => <option key={artifactTabKey(row)} value={artifactTabKey(row)}>{row.filename}{row._exactVersion ? plainCopy("osd.docs.pinnedSuffix") : ""}</option>)}
      </select>
    </label>}
    {!!healthFiles.length && <div class="osd-data-health-files">
      <p class="osd-muted">{LANG === "en" ? "Data files" : "数据文件"}</p>
      <ul class="osd-data-health-file-list">
        {healthFiles.map((row) => <li key={artifactTabKey(row)} class="osd-data-health-file" data-health-file={row.filename ?? ""}>
          <span>{row.filename}</span>
          <button type="button" class="outline-btn small osd-data-health-trigger"
            data-health-file={row.filename ?? ""} title={`${healthLabel} ${row.filename ?? ""}`}
            onClick={() => openDataHealth(scope, row)}>{healthLabel}</button>
        </li>)}
      </ul>
    </div>}
    <form class="osd-actions osd-open-document" onSubmit={(event) => {
      event.preventDefault();
      const value = path.trim();
      const format = documentType(value);
      if (format) { choose({ path: value, type: format, file: candidateFile(files, value) }); setDraft(undefined); }
    }}>
      <label>{plainCopy("osd.docs.pathLabel")}
        <input value={path} placeholder="paper.docx / paper.pdf / paper.tex"
          onInput={(event) => setDraft({ key: viewerKey, value: event.currentTarget.value })} />
      </label>
      <button disabled={!type}>{plainCopy("osd.docs.open")}</button>
      <button type="button" onClick={() => { choose({ type: "latex", path: "document.tex" }); setDraft(undefined); }}>{plainCopy("osd.docs.editLatex")}</button>
    </form>
    {active && doc && <div class="osd-document">
      <h3>{active.path}</h3>
      {active.type === "docx" && <Suspense fallback={<Feedback busy />}>
        <DocxViewerEditor key={viewerKey} document={doc} index={active.anchor?.index} jump={active.jump} />
      </Suspense>}
      {active.type === "pdf" && <Suspense fallback={<Feedback busy />}>
        <PdfPageViewer key={viewerKey} document={doc} page={active.anchor?.index} jump={active.jump} />
      </Suspense>}
      {active.type === "latex" && <SourceViewer key={viewerKey} selection={active} scope={scope} files={files} />}
      {active.type === "markdown" && <SourceViewer key={viewerKey} selection={active} scope={scope} files={files} />}
    </div>}
    <ScienceExportButton scope={scope} review={review} />
  </div>;
}

function SourceViewer({ selection, scope, files }: { selection: Selection; scope: Scope; files: ArtifactRow[] }) {
  const file = selection.file;
  const read = useRead((signal) => fetchArtifactText(artUrl(file!), { signal, maxBytes: 500_000 }), file ? artifactTabKey(file) : null);
  const source = selection.source ?? read.data;
  const anchor = selection.anchor?.index;
  const line = useRef<HTMLSpanElement>(null);
  const mdRef = useRef<HTMLDivElement>(null);
  const shellRef = useRef<HTMLDivElement>(null);
  useEffect(() => { focusAnchor(line.current); }, [source, anchor, selection.jump]);
  useReadingNav(mdRef, [source, selection.path], {
    shellRef,
    surface: "dock",
    minHeadings: 2,
    enabled: selection.type === "markdown" && anchor == null && source != null && !read.busy && !read.error,
  });
  if (read.busy || read.error) return <Feedback busy={read.busy} error={read.error} retry={read.error ? read.reload : undefined} />;
  if (selection.type === "latex") return <Suspense fallback={<Feedback busy />}>
    <LatexSplitEditor filename={selection.path} initial={source}
      artifact={selection.file} sessionId={scope.session_id} files={files} />
  </Suspense>;
  if (source == null) return <p class="osd-muted">{plainCopy("osd.docs.notFound")}</p>;
  if (anchor == null) return <div ref={shellRef} class="osd-reading-shell">
    <div ref={mdRef} class="osd-paper md" dangerouslySetInnerHTML={{
      __html: renderMd(source, { resources: "none" }),
    }} />
  </div>;
  const rows = source.split(/\r?\n/);
  return <>
    {anchor != null && anchor > rows.length && <p class="osd-warning" role="status">{plainCopy("osd.docs.lineNotFound", anchor)}</p>}
    <pre class="osd-paper osd-markdown-lines">{rows.map((text, index) => {
      const number = index + 1;
      return <span key={number} data-markdown-line={number} tabIndex={number === anchor ? -1 : undefined}
        class={number === anchor ? "osd-anchor-active" : undefined} ref={number === anchor ? line : undefined}>
        <span class="osd-line-number" aria-hidden="true">{number}</span>{text || " "}
      </span>;
    })}</pre>
  </>;
}

function exactAnchorFile(files: ArtifactRow[], anchor: Anchor): ArtifactRow | undefined {
  const row = files.find((file) => (file.artifact_id ?? file.id) === anchor.artifact_id);
  if (!row || !anchor.version_id) return row;
  return { ...row, version_id: anchor.version_id, _exactVersion: true };
}

function ScienceExportButton({ scope, review }: { scope: Scope; review?: ReviewReceipt }) {
  const exported = useAction<ScienceExport>();
  const [include, setInclude] = useState<ScienceExportInclude>({
    notebook: true, artifacts: true, provenance: true, frozen_plan: true, review_receipt: true, aside: false,
  });
  const options = [
    ["notebook", "osd.export.notebook"], ["artifacts", "osd.export.artifacts"], ["provenance", "osd.export.provenance"],
    ["frozen_plan", "osd.export.frozenPlan"], ["aside", "osd.export.aside"],
  ] as const;
  const findings = [
    ...(review?.findings ?? []),
    ...(review?.audit?.findings ?? []),
    ...(review?.gate_receipt?.findings ?? []),
  ];
  const unique = new Map(findings.map((item) => [JSON.stringify([item.severity, item.category, item.claim_ref, item.anchor, item.evidence ?? item.message]), item]));
  const openMaterialCount = [...unique.values()].filter((item) => item?.severity === "high" || item?.severity === "medium").length;
  const gatePassed = review?.gate_receipt?.passed;
  const readinessRows = [
    [
      "osd.readiness.independentReview",
      review?.status === "verified" ? plainCopy("osd.review.status.verified") : review?.status === "completed_with_issues" ? plainCopy("osd.review.status.completed_with_issues") : plainCopy("osd.readiness.notRun"),
      review?.status === "verified" ? "verified" : review?.status === "completed_with_issues" ? "warn" : "idle",
    ],
    [
      "osd.readiness.openFindings",
      openMaterialCount === 0 ? plainCopy("osd.findings.none") : plainCopy("osd.findings.open", openMaterialCount),
      openMaterialCount === 0 && review?.status === "verified" ? "verified" : openMaterialCount > 0 ? "warn" : "idle",
    ],
    [
      "osd.readiness.gateChecks",
      gatePassed === true ? plainCopy("osd.gate.passed") : gatePassed === false ? plainCopy("osd.gate.failed") : plainCopy("osd.gate.notRun"),
      gatePassed === true ? "verified" : gatePassed === false ? "warn" : "idle",
    ],
    [
      "osd.readiness.methodPlan",
      review?.frozen_plan_hash ? plainCopy("osd.plan.archived", String(review.frozen_plan_hash).slice(0, 8)) : plainCopy("osd.plan.auto"),
      review?.frozen_plan_hash ? "verified" : "idle",
    ],
  ] as const;
  const result = exported.data;
  const url = result?.download_url ?? result?.artifact?.url;
  let download: string | undefined;
  if (url) {
    try {
      const parsed = new URL(url, location.origin);
      if (parsed.origin === location.origin && (parsed.pathname.startsWith("/v2/exports/") || parsed.pathname.startsWith("/osd/"))) download = parsed.href;
    } catch { /* only application downloads */ }
  }
  return <Section title={plainCopy("osd.handoff.title")}>
    <details class="osd-readiness">
      <summary>{plainCopy("osd.handoff.readiness")}</summary>
      <ul class="osd-readiness-list">
        {readinessRows.map(([label, value, tone]) => (
          <li key={label} class="osd-readiness-row" data-tone={tone}>
            <span>{plainCopy(label)}</span>
            <button type="button" class="osd-anchor-link" onClick={() => setActiveTab(label === "osd.readiness.methodPlan" ? "osd-lineage" : "osd-review")}>{value}</button>
          </li>
        ))}
      </ul>
    </details>
    <fieldset class="osd-export-items" disabled={exported.busy}>
      <legend>{plainCopy("osd.export.title")}</legend>
      {options.map(([key, label]) => <label key={key}>
        <input type="checkbox" checked={include[key]} onChange={(event) => {
          const checked = event.currentTarget.checked;
          setInclude((current) => ({
            ...current, [key]: checked, ...(key === "frozen_plan" ? { review_receipt: checked } : {}),
          }));
        }} />{plainCopy(label)}
      </label>)}
    </fieldset>
    <div class="osd-actions">
      <button type="button" disabled={!scope.session_id || exported.busy || !Object.values(include).some(Boolean)}
        onClick={async () => {
          const ready = await exported.run(() => osd.docs.exportScience({
            ...scope, review_receipt: include.review_receipt && review?.status !== "not_reviewed" ? review : undefined, include,
          }));
          if (ready) showToast(plainCopy("osd.export.toast"));
        }}>{plainCopy("osd.export.button")}</button>
      <button type="button" class="outline-btn" disabled={!scope.session_id}
        onClick={() => {
          if (typeof window !== "undefined") {
            window.dispatchEvent(new CustomEvent("osd:overlay", { detail: "deliverable" }));
          }
        }}>
        一键导出交付包
      </button>
    </div>
    <Feedback busy={exported.busy} error={exported.error} />
    {result && !exported.error && <p role="status">{download
      ? <a href={download} download={result.filename ?? "session.science.zip"}>{plainCopy("osd.export.download")}</a>
      : result.path ? <>{plainCopy("osd.export.exported")} <code>{result.path}</code></> : plainCopy("osd.export.done")}
      {result.sha256 && <code class="osd-hash">{result.sha256}</code>}
    </p>}
  </Section>;
}
