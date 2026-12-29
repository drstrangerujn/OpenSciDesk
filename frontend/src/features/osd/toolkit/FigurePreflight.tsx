import { useId, useState } from "preact/hooks";
import { artifacts, artifactsFrameId } from "../../../stores/artifacts";
import { currentId } from "../../../stores/session";
import { asArtifactList } from "../../artifacts/api";
import type { ToolkitRequest } from "../ResearchToolkitModal";

type FigureKind = "lineart" | "combo" | "photo";
type FigureLayout = "single_column" | "double_column";

type FigureIssue = {
  code: string;
  severity: string;
  message_zh: string;
  message_en: string;
};

/** The `audit` object of `POST /journals/audit` (`documents/journal_specs.py`). */
type FigureAudit = {
  status: "pass" | "warn" | "fail";
  format: string;
  measured: Record<string, unknown>;
  issues: FigureIssue[];
};

const COPY = {
  zh: {
    title: "图表预检",
    path: "图表文件（PNG / PDF / SVG）",
    pathHint: "工作区内的相对路径，例如 results/figure1.pdf",
    pathInvalid: "请填写工作区内的相对路径（如 results/figure1.pdf），不要以斜杠或盘符开头，也不要包含 “..”。",
    kind: "图表类型",
    lineart: "线条图",
    combo: "组合图",
    photo: "照片 / 电镜",
    run: "检查图表",
    running: "正在检查图表…",
    pass: "通过",
    warn: "通过（有提示）",
    fail: "需修正",
    issueError: "异常",
    issueWarning: "注意",
    size: "实测尺寸（mm）",
    limit: "期刊上限（mm）",
    notFound: "工作区中未找到指定的图像文件。",
    changed: "输入已更改，请重新检查以获取最新结果。",
    rasterNote: "暂不检查 PDF / SVG 内嵌位图的分辨率，请核对原始图片。",
  },
  en: {
    title: "Figure preflight",
    path: "Figure file (PNG, PDF or SVG)",
    pathHint: "Path inside the session's workspace, e.g. results/figure1.pdf",
    pathInvalid:
      "Use a path inside the workspace, such as results/figure1.pdf. Paths that start with a slash or a drive letter, or contain “..”, are not accepted.",
    kind: "Figure type",
    lineart: "Line art",
    combo: "Combination",
    photo: "Photo",
    run: "Check figure",
    running: "Checking the figure…",
    pass: "Passed",
    warn: "Passed with warnings",
    fail: "Needs fixes",
    issueError: "Error",
    issueWarning: "Warning",
    size: "Size (mm)",
    limit: "Allowed (mm)",
    notFound: "There is no such file in this workspace.",
    changed: "The inputs have changed since the last result. Run it again.",
    rasterNote:
      "The resolution of photos placed inside a PDF or SVG is not checked. Check the original images.",
  },
} as const;

const TONE = { pass: "verified", warn: "candidate", fail: "candidate" } as const;

/** The same rule as `_validate_workspace_path` on the server, which decides. */
function isWorkspacePath(path: string): boolean {
  return (
    path !== "" &&
    !/^([/\\]|[A-Za-z]:)/.test(path) &&
    !path.includes("\0") &&
    !path.split(/[/\\]/).includes("..")
  );
}

function mm(value: unknown): string {
  return typeof value === "number" && Number.isFinite(value) ? value.toFixed(1) : "—";
}

/** Checks one figure of the session against the journal and layout chosen above. */
export function FigurePreflight({
  request,
  lang,
  journalId,
  layout,
}: {
  request: ToolkitRequest;
  lang: "zh" | "en";
  journalId: string;
  layout: FigureLayout;
}) {
  const c = COPY[lang];
  const id = useId();
  const [path, setPath] = useState("");
  const [kind, setKind] = useState<FigureKind>("combo");
  const [busy, setBusy] = useState(false);
  const [held, setHeld] = useState<{ key: string; audit?: FigureAudit; error?: string } | null>(null);

  const sessionId = currentId.value;
  // An answer counts only for the inputs it was asked for, also if it arrives late.
  const key = JSON.stringify([journalId, layout, kind, path.trim(), sessionId]);
  const current = held?.key === key ? held : null;
  const audit = current?.audit;

  const figures =
    sessionId && artifactsFrameId.value === sessionId
      ? asArtifactList(artifacts.value)
          .map((row) => row.filename ?? "")
          .filter((name) => /\.(png|pdf|svg)$/i.test(name))
      : [];

  async function check(event: Event): Promise<void> {
    event.preventDefault();
    if (busy) return;
    const file = path.trim();
    if (!isWorkspacePath(file)) {
      setHeld({ key, error: c.pathInvalid });
      return;
    }
    setBusy(true);
    try {
      const payload = await request(
        "/journals/audit",
        {
          journal_id: journalId,
          layout,
          kind,
          path: file,
          ...(sessionId ? { session_id: sessionId } : {}),
        },
        "POST",
      );
      if (payload.ok === false || !payload.audit) {
        throw new Error(String(payload.error || "Request failed"));
      }
      setHeld({ key, audit: payload.audit as FigureAudit });
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : String(cause);
      setHeld({ key, error: message === "file not found in workspace" ? c.notFound : message });
    } finally {
      setBusy(false);
    }
  }

  return (
    <section class="osd-card" aria-labelledby={`${id}-title`}>
      <h3 id={`${id}-title`}>{c.title}</h3>
      <form onSubmit={(event) => void check(event)} noValidate>
        <div class="osd-columns">
          <div class="osd-field">
            <label htmlFor={`${id}-path`}>{c.path}</label>
            <span id={`${id}-hint`} class="osd-field-hint">{c.pathHint}</span>
            <input
              id={`${id}-path`}
              name="figure-path"
              type="text"
              autocomplete="off"
              spellcheck={false}
              list={`${id}-files`}
              value={path}
              aria-invalid={current?.error ? "true" : "false"}
              aria-describedby={current?.error ? `${id}-hint ${id}-error` : `${id}-hint`}
              onInput={(event) => setPath(event.currentTarget.value)}
            />
            <datalist id={`${id}-files`}>
              {figures.map((name) => <option key={name} value={name} />)}
            </datalist>
          </div>
          <div class="osd-field">
            <label htmlFor={`${id}-kind`}>{c.kind}</label>
            <select
              id={`${id}-kind`}
              value={kind}
              onChange={(event) => setKind(event.currentTarget.value as FigureKind)}
            >
              <option value="lineart">{c.lineart}</option>
              <option value="combo">{c.combo}</option>
              <option value="photo">{c.photo}</option>
            </select>
          </div>
        </div>
        {current?.error && (
          <p id={`${id}-error`} class="osd-warning" role="alert">{current.error}</p>
        )}
        <div class="osd-actions">
          <button type="submit" disabled={busy}>{busy ? c.running : c.run}</button>
        </div>
      </form>
      {held && !current && !busy && <p class="osd-muted" role="status">{c.changed}</p>}
      {audit && (
        <div role="status" data-preflight={audit.status}>
          <p>
            <span class="osd-badge" data-tone={TONE[audit.status]}>{c[audit.status]}</span>
          </p>
          <dl class="osd-metrics">
            <dt>{c.size}</dt>
            <dd>{mm(audit.measured.width_mm)} × {mm(audit.measured.height_mm)}</dd>
            <dt>{c.limit}</dt>
            <dd>{mm(audit.measured.column_width_mm)} × {mm(audit.measured.max_height_mm)}</dd>
            {audit.format === "png" && (
              <>
                <dt>DPI</dt>
                <dd>
                  {typeof audit.measured.dpi === "number" ? Math.round(audit.measured.dpi) : "—"}
                  {" / "}
                  {String(audit.measured.required_dpi ?? "—")}
                </dd>
              </>
            )}
          </dl>
          {audit.issues.length > 0 && (
            <ul class="osd-list">
              {audit.issues.map((issue) => (
                <li key={issue.code} data-issue={issue.code}>
                  <strong>{issue.severity === "error" ? c.issueError : c.issueWarning}</strong>
                  {": "}
                  {lang === "en" ? issue.message_en : issue.message_zh}
                </li>
              ))}
            </ul>
          )}
          {(audit.format === "pdf" || audit.format === "svg") && (
            <p class="osd-muted">{c.rasterNote}</p>
          )}
        </div>
      )}
    </section>
  );
}
