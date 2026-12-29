import { useEffect, useRef, useState } from "preact/hooks";
import { journalLabel } from "./copy";
import { CheckboxField, CopyableBlock, fieldId, Metric, OutdatedNote, SelectField } from "./fields";
import { asRecord, asRecordArray, asString, asStringArray, displayValue } from "./payload";
import { FigurePreflight } from "./FigurePreflight";
import {
  errorMessage,
  requireOk,
  type ToolkitRequest,
  type ToolkitTabProps,
  useToolkitAction,
} from "./useToolkitAction";

const JOURNAL_IDS = ["nature", "science", "cell", "nejm", "lancet", "general_sci"] as const;

export interface JournalsState {
  journals: Record<string, unknown>[];
  loading: boolean;
  loadError: string | null;
  retry: () => void;
}

/**
 * The journal list, fetched the first time it is `wanted`. The dialog holds it,
 * so closing and opening the dialog does not fetch it again.
 */
export function useJournals(request: ToolkitRequest, wanted: boolean): JournalsState {
  const [journals, setJournals] = useState<Record<string, unknown>[]>([]);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);
  const requested = useRef(false);

  useEffect(() => {
    if (!wanted || requested.current) return;
    requested.current = true;
    setLoading(true);
    setLoadError(null);
    void request("/journals", undefined, "GET")
      .then((payload) => setJournals(asRecordArray(requireOk(payload).journals)))
      .catch((err) => {
        setJournals([]);
        setLoadError(errorMessage(err));
      })
      .finally(() => setLoading(false));
  }, [wanted, refresh, request]);

  return {
    journals,
    loading,
    loadError,
    retry: () => {
      requested.current = false;
      setRefresh((value) => value + 1);
    },
  };
}

export function JournalsTab({
  request,
  lang,
  c,
  baseId,
  journals: { journals, loading, loadError, retry },
}: ToolkitTabProps & { journals: JournalsState }) {
  const [journalId, setJournalId] = useState<string>("nature");
  const [layout, setLayout] = useState<"single_column" | "double_column">("single_column");
  const [includeCjk, setIncludeCjk] = useState(false);
  const { result: snippet, outdated, busy, error, run } = useToolkitAction(
    request,
    "/journals/matplotlib-rc",
    [journalId, layout, includeCjk],
    (payload) => asString(requireOk(payload).snippet),
  );
  const idPrefix = `${baseId}-journals`;

  const selected =
    journals.find((item) => asString(item.id) === journalId) ?? journals[0] ?? null;

  function handleGenerate(event: Event): void {
    event.preventDefault();
    void run({ journal_id: journalId, layout, include_cjk: includeCjk });
  }

  const displayName = selected
    ? lang === "zh"
      ? asString(selected.name_zh) || asString(selected.name_en) || journalLabel(journalId, c)
      : asString(selected.name_en) || asString(selected.name_zh) || journalLabel(journalId, c)
    : journalLabel(journalId, c);

  const minDpi = selected ? asRecord(selected.min_dpi) : null;
  const fontPolicy = selected ? asRecord(selected.font_policy) : null;
  const fonts = fontPolicy ? asStringArray(fontPolicy.sans_serif_families) : [];
  const formats = selected ? asStringArray(selected.preferred_formats) : [];
  const palette = selected ? asStringArray(selected.palette) : [];

  return (
    <>
      {loading && (
        <p class="osd-muted" role="status">
          {c.journalsLoading}
        </p>
      )}
      {loadError && (
        <div class="osd-warning" role="alert">
          <p>{loadError}</p>
          <button type="button" onClick={retry}>
            {c.journalsRetry}
          </button>
        </div>
      )}
      <form onSubmit={handleGenerate} noValidate>
        <div class="osd-columns">
          <SelectField
            id={fieldId(idPrefix, "journal")}
            label={c.journal}
            value={journalId}
            onChange={setJournalId}
          >
            {JOURNAL_IDS.map((id) => (
              <option key={id} value={id}>
                {journalLabel(id, c)}
              </option>
            ))}
          </SelectField>
          <SelectField
            id={fieldId(idPrefix, "layout")}
            label={c.layout}
            value={layout}
            onChange={(value) => setLayout(value as "single_column" | "double_column")}
          >
            <option value="single_column">{c.layoutSingle}</option>
            <option value="double_column">{c.layoutDouble}</option>
          </SelectField>
        </div>
        <div class="osd-actions">
          <CheckboxField
            id={fieldId(idPrefix, "include_cjk")}
            label={c.includeCjk}
            checked={includeCjk}
            onChange={setIncludeCjk}
          />
        </div>
        {error && (
          <p class="osd-warning" role="alert">
            {error}
          </p>
        )}
        <div class="osd-actions">
          <button type="submit" class="osd-primary" disabled={busy || loading}>
            {busy ? c.generatingRc : c.generateRc}
          </button>
        </div>
      </form>

      {selected && (
        <section class="osd-card">
          <h3>{displayName}</h3>
          <dl class="osd-metrics">
            <Metric label={c.singleWidth}>
              {`${displayValue(selected.single_col_mm)} mm`}
            </Metric>
            <Metric label={c.doubleWidth}>
              {`${displayValue(selected.double_col_mm)} mm`}
            </Metric>
            <Metric label={c.maxHeight}>
              {`${displayValue(selected.max_height_mm)} mm`}
            </Metric>
          </dl>
          {minDpi && (
            <div>
              <h4>{c.dpiTitle}</h4>
              <dl class="osd-metrics">
                <Metric label={c.dpiLineart}>{`${displayValue(minDpi.lineart)} DPI`}</Metric>
                <Metric label={c.dpiCombo}>{`${displayValue(minDpi.combo)} DPI`}</Metric>
                <Metric label={c.dpiPhoto}>{`${displayValue(minDpi.photo)} DPI`}</Metric>
              </dl>
            </div>
          )}
          {fontPolicy && (
            <div>
              <h4>{c.fontPolicy}</h4>
              <dl class="osd-metrics">
                <Metric label={c.fontMinSize}>{displayValue(fontPolicy.min_font_pt)}</Metric>
                <Metric label={c.embedFonts}>
                  {fontPolicy.embed_truetype ? c.yes : c.no}
                </Metric>
                <Metric label={c.fontFamilies}>
                  {fonts.length > 0 ? fonts.join(lang === "zh" ? "、" : ", ") : c.none}
                </Metric>
              </dl>
            </div>
          )}
          {formats.length > 0 && (
            <p class="osd-muted">
              {c.preferredFormats}: {formats.join(lang === "zh" ? "、" : ", ")}
            </p>
          )}
          {palette.length > 0 && (
            <p class="osd-muted">
              {c.palette}: {palette.join(" ")}
            </p>
          )}
        </section>
      )}

      <OutdatedNote show={outdated && !busy} c={c} />
      {snippet !== null && (
        <CopyableBlock
          id={fieldId(idPrefix, "snippet")}
          label={c.rcTitle}
          text={snippet}
          c={c}
        />
      )}
      <FigurePreflight request={request} lang={lang} journalId={journalId} layout={layout} />
    </>
  );
}
