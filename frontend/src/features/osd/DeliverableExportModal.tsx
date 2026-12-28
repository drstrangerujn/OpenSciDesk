import { useEffect, useRef, useState } from "preact/hooks";
import { LANG, languageRevision } from "../../i18n/runtime";

export interface DeliverableExportOptions {
  title: string;
  includeFigures: boolean;
  includeTables: boolean;
  includeMethods: boolean;
  makeZip: boolean;
  selectedFiles: string[];
}

export interface DeliverableMethodsDetected {
  packages: string[];
  tests: string[];
  languages: string[];
  markdown: string;
}

export interface DeliverableExportResult {
  out_dir: string;
  zip_path: string | null;
  manifest_path: string;
  file_count: number;
  warnings: string[];
  methods_detected: DeliverableMethodsDetected;
}

export interface DeliverableExportModalProps {
  open: boolean;
  defaultTitle: string;
  candidateFigures?: string[];
  candidateTables?: string[];
  busy?: boolean;
  result?: DeliverableExportResult | null;
  error?: string | null;
  onExport: (options: DeliverableExportOptions) => void;
  onClose: () => void;
  lang?: "zh" | "en";
}

type LangCode = "zh" | "en";
type Copy = { [K in keyof (typeof COPY)["zh"]]: string };

const COPY = {
  zh: {
    title: "一键导出交付包",
    close: "关闭",
    titleLabel: "交付包标题",
    titleHint: "标题会写入交付包清单和统计方法草稿。",
    titlePlaceholder: "例如：OA 队列研究交付包",
    sectionsLegend: "包含内容",
    includeFigures: "01_figures/ · 图表（矢量 PDF/SVG + 300 DPI PNG）",
    includeTables: "02_tables/ · 表格与自动生成的 Word 三线表（.docx）",
    includeMethods: "03_methods/ · 统计方法草稿",
    makeZip: "同时打包为 ZIP 压缩包",
    candidatesLegend: "选择要纳入的文件",
    candidatesHint: "取消勾选不需要打包的文件。",
    figuresGroup: "图表",
    tablesGroup: "表格",
    submit: "导出交付包",
    exporting: "正在生成交付包…",
    resultTitle: "交付包已生成",
    fileCount: "文件数",
    outDir: "输出目录",
    zipPath: "ZIP 压缩包",
    manifestPath: "清单文件",
    noZip: "未生成 ZIP",
    methodsTitle: "检测到的软件包与统计方法",
    packagesLabel: "软件包",
    testsLabel: "统计检验与模型",
    languagesLabel: "语言",
    noneDetected: "未检测到",
    warningsTitle: "需要留意",
  },
  en: {
    title: "One-click deliverable export",
    close: "Close",
    titleLabel: "Bundle title",
    titleHint:
      "The title is written into the bundle manifest and the statistical methods draft.",
    titlePlaceholder: "e.g. OA cohort study deliverables",
    sectionsLegend: "Include",
    includeFigures: "01_figures/ · Figures (vector PDF/SVG + 300 DPI PNG)",
    includeTables:
      "02_tables/ · Tables and auto-generated three-line Word tables (.docx)",
    includeMethods: "03_methods/ · Statistical methods draft",
    makeZip: "Also package as a ZIP archive",
    candidatesLegend: "Choose files to include",
    candidatesHint: "Uncheck files you do not want in the bundle.",
    figuresGroup: "Figures",
    tablesGroup: "Tables",
    submit: "Export bundle",
    exporting: "Building the deliverable bundle…",
    resultTitle: "Bundle ready",
    fileCount: "Files",
    outDir: "Output folder",
    zipPath: "ZIP archive",
    manifestPath: "Manifest",
    noZip: "No ZIP created",
    methodsTitle: "Detected software and statistical methods",
    packagesLabel: "Packages",
    testsLabel: "Tests and models",
    languagesLabel: "Languages",
    noneDetected: "None detected",
    warningsTitle: "Review these warnings",
  },
} as const;

let modalSequence = 0;

function useModalBaseId(prefix: string): string {
  const ref = useRef<string | null>(null);
  if (ref.current === null) {
    modalSequence += 1;
    ref.current = `${prefix}-${modalSequence}`;
  }
  return ref.current;
}

function joinOrNone(values: string[] | undefined, lang: LangCode, none: string): string {
  if (!values || values.length === 0) return none;
  return values.join(lang === "zh" ? "、" : ", ");
}

export function DeliverableExportModal({
  open,
  defaultTitle,
  candidateFigures,
  candidateTables,
  busy = false,
  result,
  error,
  onExport,
  onClose,
  lang: langProp,
}: DeliverableExportModalProps) {
  void languageRevision.value;
  const lang: LangCode = langProp ?? (LANG === "en" ? "en" : "zh");
  const c: Copy = COPY[lang];
  const dialogRef = useRef<HTMLDialogElement>(null);
  const wasOpen = useRef(false);
  const baseId = useModalBaseId("osd-export");
  const titleId = `${baseId}-title`;
  const titleInputId = `${baseId}-title-input`;
  const resultHeadingId = `${baseId}-result-title`;

  const figures = candidateFigures ?? [];
  const tables = candidateTables ?? [];
  const allCandidates: string[] = [];
  for (const path of [...figures, ...tables]) {
    if (!allCandidates.includes(path)) allCandidates.push(path);
  }
  const hasCandidates = allCandidates.length > 0;
  const candidateKey = `${figures.join("\u0000")}\u0001${tables.join("\u0000")}`;

  const [title, setTitle] = useState(defaultTitle);
  const [includeFigures, setIncludeFigures] = useState(true);
  const [includeTables, setIncludeTables] = useState(true);
  const [includeMethods, setIncludeMethods] = useState(true);
  const [makeZip, setMakeZip] = useState(true);
  const [selectedFiles, setSelectedFiles] = useState<string[]>(allCandidates);

  useEffect(() => {
    const node = dialogRef.current;
    if (!open || !node) return;
    if (typeof node.showModal === "function") node.showModal();
    else node.setAttribute("open", "");
    return () => {
      node.returnValue = "";
      if (typeof node.close === "function") node.close();
      else node.removeAttribute("open");
    };
  }, [open]);

  useEffect(() => {
    if (!open) {
      wasOpen.current = false;
      return;
    }
    if (!wasOpen.current) {
      wasOpen.current = true;
      setTitle(defaultTitle);
      setIncludeFigures(true);
      setIncludeTables(true);
      setIncludeMethods(true);
      setMakeZip(true);
      setSelectedFiles(allCandidates);
      return;
    }
    setSelectedFiles((prev) => {
      const valid = new Set(allCandidates);
      const kept = prev.filter((path) => valid.has(path));
      const added = allCandidates.filter((path) => !kept.includes(path));
      if (added.length === 0 && kept.length === prev.length) return prev;
      return [...kept, ...added];
    });
    // candidateKey captures changes to the candidate arrays.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, defaultTitle, candidateKey]);

  if (!open) return null;

  function toggleFile(path: string, checked: boolean): void {
    setSelectedFiles((prev) => {
      if (checked) return prev.includes(path) ? prev : [...prev, path];
      return prev.filter((item) => item !== path);
    });
  }

  function handleSubmit(event: Event): void {
    event.preventDefault();
    onExport({
      title: title.trim() || defaultTitle,
      includeFigures,
      includeTables,
      includeMethods,
      makeZip,
      selectedFiles: allCandidates.filter((path) => selectedFiles.includes(path)),
    });
  }

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      aria-busy={busy ? "true" : undefined}
      class="osd osd-dialog osd-export-dialog"
      {...({ closedby: "any" } as Record<string, string>)}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      onClose={(event) => {
        const node = event.currentTarget;
        void node.returnValue;
        node.returnValue = "";
      }}
    >
      <header class="osd-dialog-head">
        <h2 id={titleId}>{c.title}</h2>
        <button type="button" aria-label={c.close} onClick={() => onClose()}>
          <span aria-hidden="true">×</span>
        </button>
      </header>
      <div class="osd-dialog-body">
        <form class="osd-export-form" onSubmit={handleSubmit} noValidate>
          <div class="osd-field">
            <label htmlFor={titleInputId}>{c.titleLabel}</label>
            <span class="osd-field-hint">{c.titleHint}</span>
            <input
              id={titleInputId}
              name="title"
              type="text"
              value={title}
              placeholder={c.titlePlaceholder}
              autocomplete="off"
              onInput={(event) => setTitle(event.currentTarget.value)}
            />
          </div>

          <fieldset class="osd-export-options">
            <legend>{c.sectionsLegend}</legend>
            <label class="osd-check">
              <input
                type="checkbox"
                name="includeFigures"
                checked={includeFigures}
                onChange={(event) => setIncludeFigures(event.currentTarget.checked)}
              />
              <span>{c.includeFigures}</span>
            </label>
            <label class="osd-check">
              <input
                type="checkbox"
                name="includeTables"
                checked={includeTables}
                onChange={(event) => setIncludeTables(event.currentTarget.checked)}
              />
              <span>{c.includeTables}</span>
            </label>
            <label class="osd-check">
              <input
                type="checkbox"
                name="includeMethods"
                checked={includeMethods}
                onChange={(event) => setIncludeMethods(event.currentTarget.checked)}
              />
              <span>{c.includeMethods}</span>
            </label>
            <label class="osd-check">
              <input
                type="checkbox"
                name="makeZip"
                checked={makeZip}
                onChange={(event) => setMakeZip(event.currentTarget.checked)}
              />
              <span>{c.makeZip}</span>
            </label>
          </fieldset>

          {hasCandidates && (
            <fieldset class="osd-export-candidates">
              <legend>{c.candidatesLegend}</legend>
              <p class="osd-muted">{c.candidatesHint}</p>
              {figures.length > 0 && (
                <div class="osd-export-candidate-group">
                  <h4>{c.figuresGroup}</h4>
                  {figures.map((path) => (
                    <label key={path} class="osd-check">
                      <input
                        type="checkbox"
                        name="candidate-file"
                        value={path}
                        checked={selectedFiles.includes(path)}
                        onChange={(event) => toggleFile(path, event.currentTarget.checked)}
                      />
                      <span>{path}</span>
                    </label>
                  ))}
                </div>
              )}
              {tables.length > 0 && (
                <div class="osd-export-candidate-group">
                  <h4>{c.tablesGroup}</h4>
                  {tables.map((path) => (
                    <label key={path} class="osd-check">
                      <input
                        type="checkbox"
                        name="candidate-file"
                        value={path}
                        checked={selectedFiles.includes(path)}
                        onChange={(event) => toggleFile(path, event.currentTarget.checked)}
                      />
                      <span>{path}</span>
                    </label>
                  ))}
                </div>
              )}
            </fieldset>
          )}

          {result && (
            <section
              class="osd-export-result"
              role="status"
              aria-labelledby={resultHeadingId}
            >
              <h3 id={resultHeadingId}>{c.resultTitle}</h3>
              <dl class="osd-metrics">
                <dt>{c.fileCount}</dt>
                <dd>{result.file_count}</dd>
                <dt>{c.outDir}</dt>
                <dd>
                  <span class="osd-hash">{result.out_dir}</span>
                </dd>
                <dt>{c.zipPath}</dt>
                <dd>
                  <span class="osd-hash">{result.zip_path ?? c.noZip}</span>
                </dd>
                <dt>{c.manifestPath}</dt>
                <dd>
                  <span class="osd-hash">{result.manifest_path}</span>
                </dd>
              </dl>
              <div class="osd-export-methods">
                <h4>{c.methodsTitle}</h4>
                <dl class="osd-metrics">
                  <dt>{c.packagesLabel}</dt>
                  <dd>
                    {joinOrNone(
                      result.methods_detected?.packages,
                      lang,
                      c.noneDetected,
                    )}
                  </dd>
                  <dt>{c.testsLabel}</dt>
                  <dd>
                    {joinOrNone(
                      result.methods_detected?.tests,
                      lang,
                      c.noneDetected,
                    )}
                  </dd>
                  <dt>{c.languagesLabel}</dt>
                  <dd>
                    {joinOrNone(
                      result.methods_detected?.languages,
                      lang,
                      c.noneDetected,
                    )}
                  </dd>
                </dl>
              </div>
              {result.warnings.length > 0 && (
                <div class="osd-export-warnings">
                  <h4>{c.warningsTitle}</h4>
                  <ul class="osd-list">
                    {result.warnings.map((warning, index) => (
                      <li key={index} class="osd-warning">{warning}</li>
                    ))}
                  </ul>
                </div>
              )}
            </section>
          )}

          {error && (
            <p class="osd-warning" role="alert">
              {error}
            </p>
          )}

          {busy && (
            <p class="osd-muted" role="status">
              {c.exporting}
            </p>
          )}

          <footer class="osd-actions osd-export-actions">
            <button type="submit" class="osd-primary" autofocus disabled={busy}>
              {busy ? c.exporting : c.submit}
            </button>
            <button type="button" onClick={() => onClose()}>
              {c.close}
            </button>
          </footer>
        </form>
      </div>
    </dialog>
  );
}
