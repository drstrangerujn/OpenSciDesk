import { useState } from "preact/hooks";
import { severityLabel } from "./copy";
import { fieldId, Metric, OutdatedNote, SelectField } from "./fields";
import { asRecordArray, asString } from "./payload";
import { requireOk, type ToolkitTabProps, useToolkitAction } from "./useToolkitAction";

type ReproLanguage = "python" | "r";

const DEFAULT_REPRO_FILENAMES: Record<ReproLanguage, string> = {
  python: "analysis.py",
  r: "analysis.R",
};

export function ReproAuditTab({ request, lang, c, baseId }: ToolkitTabProps) {
  const [language, setLanguage] = useState<ReproLanguage>("python");
  const [filename, setFilename] = useState(DEFAULT_REPRO_FILENAMES.python);
  const [source, setSource] = useState("");
  const { result, outdated, busy, error, run } = useToolkitAction(
    request,
    "/repro-audit",
    [source, filename, language],
    requireOk,
  );
  const idPrefix = `${baseId}-repro`;
  const captionId = fieldId(idPrefix, "findings-caption");

  function handleLanguageChange(value: string): void {
    const next: ReproLanguage = value === "r" ? "r" : "python";
    const previousDefault = DEFAULT_REPRO_FILENAMES[language];
    const nextDefault = DEFAULT_REPRO_FILENAMES[next];
    setLanguage(next);
    setFilename((current) =>
      current.trim() === "" || current === previousDefault ? nextDefault : current,
    );
  }

  const findings = asRecordArray(result?.findings);
  const passed = result
    ? result.passed !== undefined
      ? Boolean(result.passed)
      : result.ok === true
    : false;
  const rawScore = result?.score;
  const score =
    typeof rawScore === "number" && Number.isFinite(rawScore)
      ? Math.max(0, Math.min(100, rawScore))
      : null;
  const summary =
    lang === "zh"
      ? asString(result?.summary_zh) || asString(result?.summary_en)
      : asString(result?.summary_en) || asString(result?.summary_zh);

  return (
    <>
      <div class="osd-columns">
        <SelectField
          id={fieldId(idPrefix, "language")}
          label={c.reproLanguage}
          value={language}
          onChange={handleLanguageChange}
        >
          <option value="python">{c.reproLangPython}</option>
          <option value="r">{c.reproLangR}</option>
        </SelectField>
        <div class="osd-field">
          <label htmlFor={fieldId(idPrefix, "filename")}>{c.reproFilename}</label>
          <input
            id={fieldId(idPrefix, "filename")}
            name={fieldId(idPrefix, "filename")}
            type="text"
            value={filename}
            onInput={(event) => setFilename(event.currentTarget.value)}
          />
        </div>
      </div>
      <div class="osd-field">
        <label htmlFor={fieldId(idPrefix, "source")}>{c.reproSource}</label>
        <textarea
          id={fieldId(idPrefix, "source")}
          name={fieldId(idPrefix, "source")}
          rows={9}
          value={source}
          onInput={(event) => setSource(event.currentTarget.value)}
        />
      </div>
      {error && (
        <p class="osd-warning" role="alert">
          {error}
        </p>
      )}
      <div class="osd-actions">
        <button
          type="button"
          class="osd-primary"
          disabled={busy}
          onClick={() => void run({ source, filename, language })}
        >
          {busy ? c.reproAuditing : c.reproAudit}
        </button>
      </div>

      <OutdatedNote show={outdated && !busy} c={c} />
      {result && (
        <>
          <section class="osd-card">
            <div class="osd-row-between">
              <h3>{c.reproResultTitle}</h3>
              <span class="osd-badge" data-tone={passed ? "verified" : "candidate"}>
                {passed ? c.passed : c.needsFix}
              </span>
            </div>
            <dl class="osd-metrics">
              <Metric label={c.reproScore}>{score === null ? "—" : String(score)}</Metric>
              {summary && <Metric label={c.reproSummary}>{summary}</Metric>}
            </dl>
          </section>

          <div
            class="osd-table-wrap"
            tabindex={0}
            role="region"
            aria-label={c.reproFindingsCaption}
            aria-labelledby={captionId}
          >
            <table>
              <caption id={captionId}>{c.reproFindingsCaption}</caption>
              <thead>
                <tr>
                  <th scope="col">{c.findingSeverity}</th>
                  <th scope="col">{c.findingLine}</th>
                  <th scope="col">{c.findingExcerpt}</th>
                  <th scope="col">{c.findingMessage}</th>
                  <th scope="col">{c.findingFix}</th>
                </tr>
              </thead>
              <tbody>
                {findings.map((finding, index) => {
                  const severity = asString(finding.severity);
                  const excerpt = asString(finding.excerpt);
                  const line = finding.line;
                  const message =
                    lang === "zh"
                      ? asString(finding.message_zh) || asString(finding.message_en)
                      : asString(finding.message_en) || asString(finding.message_zh);
                  const fix =
                    lang === "zh"
                      ? asString(finding.fix_zh) || asString(finding.fix_en)
                      : asString(finding.fix_en) || asString(finding.fix_zh);
                  return (
                    <tr key={`${asString(finding.code)}-${index}`}>
                      <th scope="row">
                        <span
                          class="osd-badge"
                          data-tone={severity === "low" ? "verified" : "candidate"}
                        >
                          {severityLabel(severity, c)}
                        </span>
                      </th>
                      <td>
                        {line === null || line === undefined || line === ""
                          ? "—"
                          : String(line)}
                      </td>
                      <td>{excerpt ? <code>{excerpt}</code> : "—"}</td>
                      <td>{message}</td>
                      <td>{fix}</td>
                    </tr>
                  );
                })}
                {findings.length === 0 && (
                  <tr>
                    <td colSpan={5} class="osd-muted">
                      {c.none}
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </>
      )}
    </>
  );
}
