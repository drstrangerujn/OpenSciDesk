import { useState } from "preact/hooks";
import { numberedLabel } from "./copy";
import { fieldId, Metric, OutdatedNote, SelectField } from "./fields";
import { asRecordArray, asString, asStringArray, displayValue } from "./payload";
import { requireOk, type ToolkitTabProps, useToolkitAction } from "./useToolkitAction";

function BibList({
  title,
  items,
  noneLabel,
}: {
  title: string;
  items: string[];
  noneLabel: string;
}) {
  return (
    <div>
      <h4>{title}</h4>
      {items.length === 0 ? (
        <p class="osd-muted">{noneLabel}</p>
      ) : (
        <ul class="osd-list">
          {items.map((item, index) => (
            <li key={`${item}-${index}`}>{item}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function BibAuditTab({ request, c, baseId }: ToolkitTabProps) {
  const [format, setFormat] = useState<"bibtex" | "ris">("bibtex");
  const [content, setContent] = useState("");
  const [manuscriptText, setManuscriptText] = useState("");
  const auditAction = useToolkitAction(
    request,
    "/bib-audit",
    [format, content, manuscriptText],
    // `/bib-audit` returns `ok: false` when the audit finds issues; that is
    // a successful response, not a transport error.
    (payload) => payload,
  );
  const dedupAction = useToolkitAction(
    request,
    "/bib-audit/deduplicate",
    [format, content],
    requireOk,
  );
  const audit = auditAction.result;
  const dedup = dedupAction.result;
  const idPrefix = `${baseId}-bib`;

  function handleSubmit(event: Event): void {
    event.preventDefault();
    dedupAction.clear();
    void auditAction.run({
      format,
      content,
      manuscript_text: manuscriptText.trim() ? manuscriptText : null,
    });
  }

  function objectLines(value: unknown, kind: "missing" | "year" | "doi" | "placeholder"): string[] {
    return asRecordArray(value).map((entry) => {
      const citekey = asString(entry.citekey);
      const line = numberedLabel(c.line, entry.line);
      const suffix = line ? ` (${line})` : "";
      if (kind === "missing") {
        const missing = asStringArray(entry.missing).length
          ? asStringArray(entry.missing)
          : asStringArray(entry.fields);
        return `${citekey}: ${missing.join(", ")}${suffix}`;
      }
      if (kind === "year") {
        return `${citekey}: ${asString(entry.year) || asString(entry.value)}${suffix}`;
      }
      if (kind === "doi") {
        return `${citekey}: ${asString(entry.doi) || asString(entry.value)}${suffix}`;
      }
      return `${citekey}.${asString(entry.field)}: ${asString(entry.value)}${suffix}`;
    });
  }

  const dedupKept = Array.isArray(dedup?.kept) ? (dedup.kept as unknown[]) : [];
  const dedupRemoved = Array.isArray(dedup?.removed) ? (dedup.removed as unknown[]) : [];
  const dedupGroups = Array.isArray(dedup?.duplicate_groups)
    ? (dedup.duplicate_groups as unknown[])
    : [];
  const groupLines = dedupGroups.map((group) => {
    if (Array.isArray(group)) return group.map((item) => asString(item)).join(", ");
    return asString(group);
  });

  return (
    <>
      <form onSubmit={handleSubmit} noValidate>
        <div class="osd-columns">
          <SelectField
            id={fieldId(idPrefix, "format")}
            label={c.bibFormat}
            value={format}
            onChange={(value) => setFormat(value as "bibtex" | "ris")}
          >
            <option value="bibtex">{c.formatBibtex}</option>
            <option value="ris">{c.formatRis}</option>
          </SelectField>
        </div>
        <div class="osd-field">
          <label htmlFor={fieldId(idPrefix, "content")}>{c.bibContent}</label>
          <textarea
            id={fieldId(idPrefix, "content")}
            name={fieldId(idPrefix, "content")}
            rows={7}
            value={content}
            onInput={(event) => setContent(event.currentTarget.value)}
          />
        </div>
        <div class="osd-field">
          <label htmlFor={fieldId(idPrefix, "manuscript")}>{c.manuscriptOptional}</label>
          <textarea
            id={fieldId(idPrefix, "manuscript")}
            name={fieldId(idPrefix, "manuscript")}
            rows={4}
            value={manuscriptText}
            onInput={(event) => setManuscriptText(event.currentTarget.value)}
          />
        </div>
        {auditAction.error && (
          <p class="osd-warning" role="alert">
            {auditAction.error}
          </p>
        )}
        {dedupAction.error && (
          <p class="osd-warning" role="alert">
            {dedupAction.error}
          </p>
        )}
        <div class="osd-actions">
          <button type="submit" class="osd-primary" disabled={auditAction.busy}>
            {auditAction.busy ? c.auditingBib : c.auditBib}
          </button>
          <button
            type="button"
            disabled={dedupAction.busy}
            onClick={() => void dedupAction.run({ format, content })}
          >
            {dedupAction.busy ? c.deduplicating : c.deduplicate}
          </button>
        </div>
      </form>

      <OutdatedNote
        show={
          (auditAction.outdated || dedupAction.outdated) &&
          !auditAction.busy &&
          !dedupAction.busy
        }
        c={c}
      />
      {audit && (
        <section class="osd-card">
          <div class="osd-row-between">
            <h3>{c.bibResultTitle}</h3>
            <span class="osd-badge" data-tone={audit.ok ? "verified" : "candidate"}>
              {audit.ok ? c.passed : c.needsFix}
            </span>
          </div>
          <dl class="osd-metrics">
            <Metric label={c.totalEntries}>{displayValue(audit.total_entries)}</Metric>
          </dl>
          <BibList
            title={c.duplicateKeys}
            items={asStringArray(audit.duplicate_keys)}
            noneLabel={c.none}
          />
          <BibList
            title={c.duplicateDois}
            items={asStringArray(audit.duplicate_dois)}
            noneLabel={c.none}
          />
          <BibList
            title={c.duplicateTitles}
            items={asStringArray(audit.duplicate_titles)}
            noneLabel={c.none}
          />
          <BibList
            title={c.missingFields}
            items={objectLines(audit.missing_fields, "missing")}
            noneLabel={c.none}
          />
          <BibList
            title={c.malformedYears}
            items={objectLines(audit.malformed_years, "year")}
            noneLabel={c.none}
          />
          <BibList
            title={c.malformedDois}
            items={objectLines(audit.malformed_dois, "doi")}
            noneLabel={c.none}
          />
          <BibList
            title={c.placeholders}
            items={objectLines(audit.placeholder_entries, "placeholder")}
            noneLabel={c.none}
          />
          <BibList
            title={c.missingInBib}
            items={asStringArray(audit.missing_in_bib)}
            noneLabel={c.none}
          />
          <BibList
            title={c.uncitedInManuscript}
            items={asStringArray(audit.uncited_in_manuscript)}
            noneLabel={c.none}
          />
        </section>
      )}

      {dedup && (
        <section class="osd-card">
          <h3>{c.dedupTitle}</h3>
          <dl class="osd-metrics">
            <Metric label={c.keptCount}>{dedupKept.length}</Metric>
            <Metric label={c.removedCount}>{dedupRemoved.length}</Metric>
            <Metric label={c.duplicateGroups}>{dedupGroups.length}</Metric>
          </dl>
          {groupLines.length > 0 && (
            <ul class="osd-list">
              {groupLines.map((group, index) => (
                <li key={`${group}-${index}`}>{group}</li>
              ))}
            </ul>
          )}
        </section>
      )}
    </>
  );
}
