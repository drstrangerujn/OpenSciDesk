import { useState } from "preact/hooks";
import { numberedLabel } from "./copy";
import { CopyableBlock, fieldId, Metric, OutdatedNote, SelectField } from "./fields";
import { asRecordArray, asString, displayValue } from "./payload";
import { requireOk, type ToolkitTabProps, useToolkitAction } from "./useToolkitAction";

export function ChecklistsTab({ request, lang, c, baseId }: ToolkitTabProps) {
  const [checklistId, setChecklistId] = useState<string>("strobe");
  const [text, setText] = useState("");
  const { result, outdated, busy, error, run } = useToolkitAction(
    request,
    "/checklists/audit",
    [checklistId, text, lang],
    requireOk,
  );
  const idPrefix = `${baseId}-checklists`;
  const captionId = fieldId(idPrefix, "items-caption");

  function handleSubmit(event: Event): void {
    event.preventDefault();
    void run({ checklist_id: checklistId, text, lang });
  }

  const items = asRecordArray(result?.items);
  const redFlags = asRecordArray(result?.red_flags);
  const markdown = asString(result?.markdown);

  return (
    <>
      <form onSubmit={handleSubmit} noValidate>
        <div class="osd-columns">
          <SelectField
            id={fieldId(idPrefix, "checklist_id")}
            label={c.checklist}
            value={checklistId}
            onChange={setChecklistId}
          >
            <option value="strobe">{c.checklistStrobe}</option>
            <option value="consort">{c.checklistConsort}</option>
            <option value="prisma">{c.checklistPrisma}</option>
            <option value="arrive">{c.checklistArrive}</option>
            <option value="tripod_ai">{c.checklistTripodAi}</option>
          </SelectField>
        </div>
        <div class="osd-field">
          <label htmlFor={fieldId(idPrefix, "text")}>{c.manuscriptText}</label>
          <textarea
            id={fieldId(idPrefix, "text")}
            name={fieldId(idPrefix, "text")}
            rows={6}
            value={text}
            onInput={(event) => setText(event.currentTarget.value)}
          />
        </div>
        {error && (
          <p class="osd-warning" role="alert">
            {error}
          </p>
        )}
        <div class="osd-actions">
          <button type="submit" class="osd-primary" disabled={busy}>
            {busy ? c.auditing : c.auditChecklist}
          </button>
        </div>
      </form>

      <OutdatedNote show={outdated && !busy} c={c} />
      {result && (
        <>
          <section class="osd-card">
            <h3>{c.auditResultTitle}</h3>
            <dl class="osd-metrics">
              <Metric label={c.coverage}>{`${displayValue(result.coverage_pct)}%`}</Metric>
              <Metric label={c.presentCount}>
                {`${displayValue(result.present_count)} / ${displayValue(result.total_items)}`}
              </Metric>
              <Metric label={c.requiredMissing}>
                {displayValue(result.required_missing_count)}
              </Metric>
            </dl>
            {redFlags.length > 0 && (
              <div>
                <h4>{c.redFlagsTitle}</h4>
                <ul class="osd-list">
                  {redFlags.map((flag, index) => {
                    const message =
                      lang === "zh"
                        ? asString(flag.message_zh) || asString(flag.message_en)
                        : asString(flag.message_en) || asString(flag.message_zh);
                    const line = numberedLabel(c.line, flag.line);
                    return (
                      <li key={`${asString(flag.code)}-${index}`} class="osd-warning" role="alert">
                        <span class="osd-badge" data-tone="candidate">
                          {asString(flag.code) || c.redFlagsTitle}
                        </span>{" "}
                        {message}
                        {line ? ` (${line})` : ""}
                      </li>
                    );
                  })}
                </ul>
              </div>
            )}
          </section>

          <div
            class="osd-table-wrap"
            tabindex={0}
            role="region"
            aria-label={c.itemsTableCaption}
            aria-labelledby={captionId}
          >
            <table>
              <caption id={captionId}>{c.itemsTableCaption}</caption>
              <thead>
                <tr>
                  <th scope="col">{c.colId}</th>
                  <th scope="col">{c.colSection}</th>
                  <th scope="col">{c.colRequired}</th>
                  <th scope="col">{c.colStatus}</th>
                  <th scope="col">{c.colItem}</th>
                  <th scope="col">{c.colLine}</th>
                </tr>
              </thead>
              <tbody>
                {items.map((item, index) => {
                  const status = asString(item.status);
                  const matchedLine = item.matched_line;
                  const excerpt = asString(item.matched_excerpt);
                  return (
                    <tr key={`${asString(item.id)}-${index}`}>
                      <th scope="row">{asString(item.id)}</th>
                      <td>{asString(item.section)}</td>
                      <td>{item.required ? c.requiredYes : c.requiredNo}</td>
                      <td>{status === "present" ? c.statusPresent : c.statusMissing}</td>
                      <td>
                        {asString(item.title)}
                        {excerpt ? ` — ${excerpt}` : ""}
                      </td>
                      <td>{matchedLine === null || matchedLine === undefined ? "—" : String(matchedLine)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          {markdown && (
            <CopyableBlock
              id={fieldId(idPrefix, "markdown")}
              label={c.markdownTitle}
              text={markdown}
              c={c}
            />
          )}
        </>
      )}
    </>
  );
}
