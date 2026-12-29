import type { ComponentChildren } from "preact";
import { useEffect, useRef } from "preact/hooks";
import { LANG, languageRevision } from "../../i18n/runtime";

export interface PiiFinding {
  column: string;
  categories: string[];
  match_count: number;
  sample_masked: string;
}

export interface PiiReport {
  has_pii: boolean;
  risk_level: "high" | "low" | "none";
  scanned_rows: number;
  findings: PiiFinding[];
  warning_zh: string;
  warning_en: string;
}

export interface ColumnHealth {
  name: string;
  inferred_type: "empty" | "integer" | "numeric" | "date" | "categorical" | "text";
  missing_count: number;
  missing_pct: number;
  unique_count: number;
  min: number | null;
  max: number | null;
  median: number | null;
}

export interface DataHealthTableReport {
  kind: "table";
  size_bytes: number;
  encoding: string | null;
  delimiter: string | null;
  row_count: number;
  sampled: boolean;
  col_count: number;
  missing_cells_pct: number;
  duplicate_rows_sampled: number;
  columns: ColumnHealth[];
  warnings: string[];
  pii: PiiReport;
}

export interface DataHealthBibliographyReport {
  kind: "bibliography";
  entry_count: number;
  entry_types?: Record<string, number>;
  size_bytes: number;
  warnings: string[];
}

export interface DataHealthPdfReport {
  kind: "pdf";
  size_bytes: number;
  page_count: number;
  page_count_estimate: number;
  has_text_hint: boolean;
  warnings: string[];
}

export interface DataHealthMatrixReport {
  kind: "matrix";
  format: string;
  size_bytes: number;
  header_valid: boolean;
  magic_ok: boolean;
  hint_zh: string;
  hint_en: string;
  warnings: string[];
}

export interface DataHealthUnknownReport {
  kind: "unknown";
  size_bytes: number;
  warnings: string[];
}

export type DataHealthReport =
  | DataHealthTableReport
  | DataHealthBibliographyReport
  | DataHealthPdfReport
  | DataHealthMatrixReport
  | DataHealthUnknownReport;

type LangCode = "zh" | "en";
type Copy = { [K in keyof (typeof COPY)["zh"]]: string };

const COPY = {
  zh: {
    title: "数据健康与隐私预检",
    loading: "正在读取数据健康检查结果…",
    working: "正在处理…",
    summaryAria: "数据健康概览",
    kind: "文件类型",
    kindTable: "表格数据",
    kindBibliography: "文献库文件",
    kindPdf: "PDF 文档",
    kindMatrix: "矩阵数据",
    kindUnknown: "未知类型",
    size: "文件大小",
    rowsCols: "行 × 列",
    rowsColsValue: "{0} 行 × {1} 列",
    encoding: "文本编码",
    missingCells: "缺失单元格",
    duplicateRows: "重复行",
    entryCount: "条目数",
    pageCount: "页数",
    matrixHeader: "文件头校验",
    matrixHeaderOk: "通过（格式签名匹配）",
    matrixHeaderBad: "未匹配（可能损坏或扩展名不符）",
    matrixHintFallback: "矩阵文件建议按需或抽样读取；大文件优先使用远端计算。",
    gbWarning: "检测到 GB18030/GBK 旧版中文编码，请确认中文列名与内容显示正常。",
    warningsTitle: "数据检查提示",
    privacyTitle: "检测到临床隐私信息",
    privacyHigh: "高风险",
    privacyLow: "低风险",
    privacyCloudStrong:
      "当前已启用云端模型 API。请务必先完成本地匿名化再继续，避免患者信息离开本机。",
    privacyLocal:
      "请先在工作区本地匿名化后再继续分析；匿名化映射表仅保存在本机。",
    privacyTableCaption: "检出的隐私字段与脱敏示例",
    colColumn: "字段",
    colCategories: "类别",
    colMatches: "匹配数",
    colSample: "脱敏示例",
    columnsTitle: "字段健康概览",
    columnsCaption: "字段健康概览表",
    colType: "推断类型",
    colMissing: "缺失",
    colUnique: "唯一值",
    colMin: "最小值",
    colMedian: "中位数",
    colMax: "最大值",
    anonymizeAndProceed: "一键本地匿名化后再分析（映射表仅存本机）",
    confirmRedactedProceed: "我已确认已脱敏，直接继续",
    startAnalysis: "开始分析",
    cancel: "取消",
  },
  en: {
    title: "Data health and privacy pre-check",
    loading: "Loading data health results…",
    working: "Working…",
    summaryAria: "Data health overview",
    kind: "File type",
    kindTable: "Tabular data",
    kindBibliography: "Bibliography",
    kindPdf: "PDF document",
    kindMatrix: "Matrix data",
    kindUnknown: "Unknown type",
    size: "File size",
    rowsCols: "Rows × columns",
    rowsColsValue: "{0} rows × {1} columns",
    encoding: "Text encoding",
    missingCells: "Missing cells",
    duplicateRows: "Duplicate rows",
    entryCount: "Entries",
    pageCount: "Pages",
    matrixHeader: "File header",
    matrixHeaderOk: "OK (format signature matches)",
    matrixHeaderBad: "Mismatch (corrupt file or wrong extension?)",
    matrixHintFallback:
      "Read matrix files lazily or by sampling; use remote compute for large files.",
    gbWarning:
      "GB18030/GBK legacy Chinese encoding detected. Check that Chinese headers and values display correctly.",
    warningsTitle: "Data checks",
    privacyTitle: "Clinical privacy information detected",
    privacyHigh: "High risk",
    privacyLow: "Low risk",
    privacyCloudStrong:
      "A cloud model API is currently active. Anonymize locally before continuing so patient information never leaves this device.",
    privacyLocal:
      "Anonymize locally before continuing; the anonymization mapping is stored only on this device.",
    privacyTableCaption: "Detected privacy fields and masked examples",
    colColumn: "Field",
    colCategories: "Category",
    colMatches: "Matches",
    colSample: "Masked example",
    columnsTitle: "Column health",
    columnsCaption: "Column health overview",
    colType: "Inferred type",
    colMissing: "Missing",
    colUnique: "Unique values",
    colMin: "Min",
    colMedian: "Median",
    colMax: "Max",
    anonymizeAndProceed:
      "Anonymize locally and continue (mapping stays on this device)",
    confirmRedactedProceed:
      "I confirm the data is already de-identified; continue",
    startAnalysis: "Start analysis",
    cancel: "Cancel",
  },
} as const;

const CATEGORY_LABELS: Record<LangCode, Record<string, string>> = {
  zh: {
    prc_national_id: "身份证号",
    phone: "手机号",
    mrn: "病历号",
    patient_name: "姓名",
    email: "邮箱",
    address: "地址",
    dob: "出生日期",
    date: "日期",
    anon: "其他标识",
  },
  en: {
    prc_national_id: "National ID",
    phone: "Phone number",
    mrn: "Medical record number",
    patient_name: "Patient name",
    email: "Email",
    address: "Address",
    dob: "Date of birth",
    date: "Calendar date",
    anon: "Other identifier",
  },
};

const INFERRED_TYPE_LABELS: Record<LangCode, Record<string, string>> = {
  zh: {
    empty: "空",
    integer: "整数",
    numeric: "数值",
    date: "日期",
    categorical: "分类",
    text: "文本",
  },
  en: {
    empty: "Empty",
    integer: "Integer",
    numeric: "Numeric",
    date: "Date",
    categorical: "Categorical",
    text: "Text",
  },
};

export interface DataHealthModalProps {
  open: boolean;
  filename: string;
  report: DataHealthReport | null;
  cloudModelActive?: boolean;
  busy?: boolean;
  onAnonymizeAndProceed: () => void;
  onProceedRaw: () => void;
  onCancel: () => void;
  lang?: LangCode;
}

let modalSequence = 0;

function useModalBaseId(prefix: string): string {
  const ref = useRef<string | null>(null);
  if (ref.current === null) {
    modalSequence += 1;
    ref.current = `${prefix}-${modalSequence}`;
  }
  return ref.current;
}

function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "—";
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  const units = ["KB", "MB", "GB", "TB"] as const;
  let value = bytes / 1024;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  const unit = units[index] ?? "KB";
  return `${value >= 100 ? value.toFixed(0) : value.toFixed(1)} ${unit}`;
}

function fill(template: string, ...args: string[]): string {
  return template.replace(/\{(\d+)\}/g, (match, index: string) => args[Number(index)] ?? match);
}

function isLegacyEncoding(encoding: string | null): boolean {
  if (!encoding) return false;
  const lowered = encoding.toLowerCase();
  return lowered.includes("gb18030") || lowered.includes("gbk") || lowered.includes("gb2312");
}

function kindLabel(report: DataHealthReport, c: Copy): string {
  switch (report.kind) {
    case "table":
      return c.kindTable;
    case "bibliography":
      return c.kindBibliography;
    case "pdf":
      return c.kindPdf;
    case "matrix":
      return `${c.kindMatrix} (.${report.format})`;
    case "unknown":
      return c.kindUnknown;
  }
}

function formatStat(value: number | null): string {
  if (value === null || !Number.isFinite(value)) return "—";
  return String(value);
}

function Metric({ label, children }: { label: string; children: ComponentChildren }) {
  return (
    <>
      <dt>{label}</dt>
      <dd>{children}</dd>
    </>
  );
}

export function DataHealthModal({
  open,
  filename,
  report,
  cloudModelActive = false,
  busy = false,
  onAnonymizeAndProceed,
  onProceedRaw,
  onCancel,
  lang: langProp,
}: DataHealthModalProps) {
  void languageRevision.value;
  const lang: LangCode = langProp ?? (LANG === "en" ? "en" : "zh");
  const c = COPY[lang];
  const dialogRef = useRef<HTMLDialogElement>(null);
  const baseId = useModalBaseId("osd-data-health");
  const titleId = `${baseId}-title`;
  const piiCaptionId = `${baseId}-pii-caption`;
  const columnsCaptionId = `${baseId}-columns-caption`;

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

  if (!open) return null;

  const pii = report?.kind === "table" ? report.pii : undefined;
  const hasPii = Boolean(pii?.has_pii);
  const columns = report?.kind === "table" ? report.columns : [];
  const warnings = report?.warnings ?? [];
  const legacyEncoding =
    report?.kind === "table" ? isLegacyEncoding(report.encoding) : false;

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      aria-busy={busy ? "true" : undefined}
      class="osd osd-dialog osd-data-health-dialog"
      {...({ closedby: "any" } as Record<string, string>)}
      onCancel={(event) => {
        event.preventDefault();
        onCancel();
      }}
      onClose={(event) => {
        const node = event.currentTarget;
        void node.returnValue;
        node.returnValue = "";
      }}
    >
      <header class="osd-dialog-head">
        <div>
          <h2 id={titleId}>{c.title}</h2>
          <p class="osd-muted">{filename}</p>
        </div>
      </header>
      <div class="osd-dialog-body">
        {!report ? (
          <p class="osd-muted" role="status">{c.loading}</p>
        ) : (
          <>
            <dl class="osd-metrics osd-data-health-summary" aria-label={c.summaryAria}>
              <Metric label={c.kind}>{kindLabel(report, c)}</Metric>
              <Metric label={c.size}>{formatBytes(report.size_bytes)}</Metric>
              {report.kind === "table" && (
                <>
                  <Metric label={c.rowsCols}>
                    {fill(c.rowsColsValue, String(report.row_count), String(report.col_count))}
                  </Metric>
                  <Metric label={c.encoding}>
                    <span class={legacyEncoding ? "osd-data-health-encoding-warn" : undefined}>
                      {report.encoding ?? "—"}
                    </span>
                  </Metric>
                  <Metric label={c.missingCells}>{`${report.missing_cells_pct}%`}</Metric>
                  <Metric label={c.duplicateRows}>{report.duplicate_rows_sampled}</Metric>
                </>
              )}
              {report.kind === "bibliography" && (
                <Metric label={c.entryCount}>{report.entry_count}</Metric>
              )}
              {report.kind === "pdf" && (
                <Metric label={c.pageCount}>{report.page_count}</Metric>
              )}
            </dl>

            {legacyEncoding && <p class="osd-warning">{c.gbWarning}</p>}

            {report.kind === "matrix" && (
              <section class="osd-card osd-data-health-matrix">
                <dl class="osd-metrics">
                  <Metric label={c.matrixHeader}>
                    <span class={report.magic_ok ? undefined : "osd-warning"}>
                      {report.magic_ok ? c.matrixHeaderOk : c.matrixHeaderBad}
                    </span>
                  </Metric>
                </dl>
                <p class={report.magic_ok ? "osd-muted" : "osd-warning"}>
                  {(lang === "en" ? report.hint_en : report.hint_zh) || c.matrixHintFallback}
                </p>
              </section>
            )}

            {warnings.length > 0 && (
              <section class="osd-data-health-warnings">
                <h3>{c.warningsTitle}</h3>
                <ul class="osd-list">
                  {warnings.map((warning, index) => (
                    <li key={index} class="osd-warning">{warning}</li>
                  ))}
                </ul>
              </section>
            )}

            {pii?.has_pii && (
              <section class="osd-data-health-privacy" role="alert">
                <h3>{c.privacyTitle}</h3>
                <p>
                  <span class="osd-badge" data-tone="candidate">
                    {pii.risk_level === "high" ? c.privacyHigh : c.privacyLow}
                  </span>
                </p>
                {(lang === "en" ? pii.warning_en : pii.warning_zh) ? (
                  <p>{lang === "en" ? pii.warning_en : pii.warning_zh}</p>
                ) : null}
                <p class={cloudModelActive ? "osd-warning" : undefined}>
                  {cloudModelActive ? c.privacyCloudStrong : c.privacyLocal}
                </p>
                <div
                  tabindex={0}
                  role="region"
                  aria-labelledby={piiCaptionId}
                  class="osd-table-wrap"
                >
                  <table class="osd-data-health-table">
                    <caption id={piiCaptionId}>{c.privacyTableCaption}</caption>
                    <thead>
                      <tr>
                        <th scope="col">{c.colColumn}</th>
                        <th scope="col">{c.colCategories}</th>
                        <th scope="col">{c.colMatches}</th>
                        <th scope="col">{c.colSample}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {pii.findings.map((finding, index) => (
                        <tr key={`${finding.column}-${index}`}>
                          <th scope="row">{finding.column}</th>
                          <td>
                            {finding.categories
                              .map((category) => CATEGORY_LABELS[lang][category] ?? category)
                              .join(lang === "zh" ? "、" : ", ")}
                          </td>
                          <td>{finding.match_count}</td>
                          <td>
                            <code>{finding.sample_masked || "—"}</code>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
            )}

            {columns.length > 0 && (
              <section class="osd-data-health-columns">
                <h3>{c.columnsTitle}</h3>
                <div
                  tabindex={0}
                  role="region"
                  aria-labelledby={columnsCaptionId}
                  class="osd-table-wrap"
                >
                  <table class="osd-data-health-table">
                    <caption id={columnsCaptionId}>{c.columnsCaption}</caption>
                    <thead>
                      <tr>
                        <th scope="col">{c.colColumn}</th>
                        <th scope="col">{c.colType}</th>
                        <th scope="col">{c.colMissing}</th>
                        <th scope="col">{c.colUnique}</th>
                        <th scope="col">{c.colMin}</th>
                        <th scope="col">{c.colMedian}</th>
                        <th scope="col">{c.colMax}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {columns.map((column, index) => (
                        <tr key={`${column.name}-${index}`}>
                          <th scope="row">{column.name}</th>
                          <td>
                            {INFERRED_TYPE_LABELS[lang][column.inferred_type] ??
                              column.inferred_type}
                          </td>
                          <td>{`${column.missing_count} (${column.missing_pct}%)`}</td>
                          <td>{column.unique_count}</td>
                          <td>{formatStat(column.min)}</td>
                          <td>{formatStat(column.median)}</td>
                          <td>{formatStat(column.max)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
            )}
          </>
        )}

        {busy && (
          <p class="osd-muted" role="status">
            {c.working}
          </p>
        )}

        <footer class="osd-actions osd-data-health-actions">
          {hasPii ? (
            <>
              <button
                type="button"
                class="osd-primary"
                autofocus
                disabled={busy}
                onClick={() => onAnonymizeAndProceed()}
              >
                {c.anonymizeAndProceed}
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() => onProceedRaw()}
              >
                {c.confirmRedactedProceed}
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() => onCancel()}
              >
                {c.cancel}
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                class="osd-primary"
                autofocus
                disabled={busy}
                onClick={() => onProceedRaw()}
              >
                {c.startAnalysis}
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() => onCancel()}
              >
                {c.cancel}
              </button>
            </>
          )}
        </footer>
      </div>
    </dialog>
  );
}
