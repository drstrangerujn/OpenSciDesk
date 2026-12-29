import { useState } from "preact/hooks";
import { severityLabel } from "./copy";
import {
  CheckboxField,
  CopyableBlock,
  fieldId,
  Metric,
  NumericField,
  OutdatedNote,
  SelectField,
} from "./fields";
import { asRecordArray, asString, asStringArray, displayValue } from "./payload";
import { requireOk, type ToolkitTabProps, useToolkitAction } from "./useToolkitAction";

const OUTCOME_OPTIONS = [
  "continuous",
  "binary",
  "categorical",
  "ordinal",
  "survival",
  "count",
  "correlation",
] as const;
const DESIGN_OPTIONS = [
  "observational",
  "cross_sectional",
  "cohort",
  "case_control",
  "rct",
  "experimental",
] as const;

export function StatAdvisorTab({ request, lang, c, baseId }: ToolkitTabProps) {
  const [outcomeType, setOutcomeType] = useState<string>("continuous");
  const [groupCount, setGroupCount] = useState("2");
  const [studyDesign, setStudyDesign] = useState<string>("observational");
  const [paired, setPaired] = useState(false);
  const [normal, setNormal] = useState(true);
  const [equalVariance, setEqualVariance] = useState(false);
  const [minGroupN, setMinGroupN] = useState("20");
  const [minExpectedCell, setMinExpectedCell] = useState("5");
  const [multipleComparisons, setMultipleComparisons] = useState("1");
  const { result, outdated, busy, error, run } = useToolkitAction(
    request,
    "/stat-advisor",
    [
      outcomeType,
      groupCount,
      studyDesign,
      paired,
      normal,
      equalVariance,
      minGroupN,
      minExpectedCell,
      multipleComparisons,
    ],
    requireOk,
  );
  const [alpha, setAlpha] = useState("0.05");
  const [twoSided, setTwoSided] = useState(true);
  const [correction, setCorrection] = useState("");
  const footnote = useToolkitAction(
    request,
    "/stat-advisor/footnote",
    [result, lang, alpha, twoSided, correction],
    (payload) => asString(requireOk(payload).footnote),
  );
  const idPrefix = `${baseId}-stat`;

  function optionalInt(value: string): number | null {
    return value.trim() === "" ? null : Number(value);
  }

  function handleSubmit(event: Event): void {
    event.preventDefault();
    footnote.clear();
    void run({
      outcome_type: outcomeType,
      group_count: Number(groupCount),
      study_design: studyDesign,
      paired,
      normal,
      equal_variance: equalVariance,
      min_group_n: optionalInt(minGroupN),
      min_expected_cell: optionalInt(minExpectedCell),
      multiple_comparisons: Number(multipleComparisons),
    });
  }

  function handleFootnote(): void {
    if (!result) return;
    const primary = asString(result.primary_test);
    void footnote.run({
      tests_used: primary ? [primary] : [],
      alpha: Number(alpha),
      two_sided: twoSided,
      ...(correction ? { fdr_method: correction } : {}),
      multiple_comparisons: Number(multipleComparisons),
      lang,
    });
  }

  const outcomeLabels: Record<string, string> = {
    continuous: c.outcomeContinuous,
    binary: c.outcomeBinary,
    categorical: c.outcomeCategorical,
    ordinal: c.outcomeOrdinal,
    survival: c.outcomeSurvival,
    count: c.outcomeCount,
    correlation: c.outcomeCorrelation,
  };
  const designLabels: Record<string, string> = {
    observational: c.designObservational,
    cross_sectional: c.designCrossSectional,
    cohort: c.designCohort,
    case_control: c.designCaseControl,
    rct: c.designRct,
    experimental: c.designExperimental,
  };

  const alternatives = asStringArray(result?.alternative_tests);
  const assumptions = asStringArray(result?.assumptions_to_check);
  const guards = asRecordArray(result?.guards);
  const rationale =
    lang === "zh"
      ? asString(result?.rationale_zh) || asString(result?.rationale_en)
      : asString(result?.rationale_en) || asString(result?.rationale_zh);

  return (
    <>
      <form onSubmit={handleSubmit} noValidate>
        <div class="osd-columns">
          <SelectField
            id={fieldId(idPrefix, "outcome_type")}
            label={c.outcomeType}
            value={outcomeType}
            onChange={setOutcomeType}
          >
            {OUTCOME_OPTIONS.map((option) => (
              <option key={option} value={option}>
                {outcomeLabels[option] ?? option}
              </option>
            ))}
          </SelectField>
          <NumericField
            id={fieldId(idPrefix, "group_count")}
            label={c.groupCount}
            value={groupCount}
            onInput={setGroupCount}
            step="1"
          />
          <SelectField
            id={fieldId(idPrefix, "study_design")}
            label={c.studyDesign}
            value={studyDesign}
            onChange={setStudyDesign}
          >
            {DESIGN_OPTIONS.map((option) => (
              <option key={option} value={option}>
                {designLabels[option] ?? option}
              </option>
            ))}
          </SelectField>
          <NumericField
            id={fieldId(idPrefix, "min_group_n")}
            label={c.minGroupN}
            value={minGroupN}
            onInput={setMinGroupN}
            step="1"
          />
          <NumericField
            id={fieldId(idPrefix, "min_expected_cell")}
            label={c.minExpectedCell}
            value={minExpectedCell}
            onInput={setMinExpectedCell}
            step="1"
          />
          <NumericField
            id={fieldId(idPrefix, "multiple_comparisons")}
            label={c.multipleComparisons}
            value={multipleComparisons}
            onInput={setMultipleComparisons}
            step="1"
          />
        </div>
        <div class="osd-actions">
          <CheckboxField
            id={fieldId(idPrefix, "paired")}
            label={c.paired}
            checked={paired}
            onChange={setPaired}
          />
          <CheckboxField
            id={fieldId(idPrefix, "normal")}
            label={c.normal}
            checked={normal}
            onChange={setNormal}
          />
          <CheckboxField
            id={fieldId(idPrefix, "equal_variance")}
            label={c.equalVariance}
            checked={equalVariance}
            onChange={setEqualVariance}
          />
        </div>
        {error && (
          <p class="osd-warning" role="alert">
            {error}
          </p>
        )}
        <div class="osd-actions">
          <button type="submit" class="osd-primary" disabled={busy}>
            {busy ? c.advising : c.advise}
          </button>
        </div>
      </form>

      <OutdatedNote show={outdated && !busy} c={c} />
      {result && (
        <section class="osd-card">
          <h3>{c.advisorResultTitle}</h3>
          <dl class="osd-metrics">
            <Metric label={c.primaryTest}>{displayValue(result.primary_test)}</Metric>
            <Metric label={c.effectSizeMetric}>{displayValue(result.effect_size_metric)}</Metric>
          </dl>
          {alternatives.length > 0 && (
            <div>
              <h4>{c.alternativeTests}</h4>
              <ul class="osd-list">
                {alternatives.map((item, index) => (
                  <li key={`${item}-${index}`}>{item}</li>
                ))}
              </ul>
            </div>
          )}
          {assumptions.length > 0 && (
            <div>
              <h4>{c.assumptions}</h4>
              <ul class="osd-list">
                {assumptions.map((item, index) => (
                  <li key={`${item}-${index}`}>{item}</li>
                ))}
              </ul>
            </div>
          )}
          {rationale && <p>{rationale}</p>}
          {guards.length > 0 && (
            <div>
              <h4>{c.guardsTitle}</h4>
              {guards.map((guard, index) => {
                const message =
                  lang === "zh"
                    ? asString(guard.message_zh) || asString(guard.message_en)
                    : asString(guard.message_en) || asString(guard.message_zh);
                const severity = asString(guard.severity);
                return (
                  <div class="osd-warning" role="alert" key={`${asString(guard.code)}-${index}`}>
                    <span
                      class="osd-badge"
                      data-tone={severity === "low" ? "verified" : "candidate"}
                    >
                      {severityLabel(severity, c)}
                    </span>{" "}
                    {message}
                  </div>
                );
              })}
            </div>
          )}
          {asString(result.python_call_hint) && (
            <div>
              <h4>{c.pythonHint}</h4>
              <pre class="osd-data">
                <code>{asString(result.python_call_hint)}</code>
              </pre>
            </div>
          )}
          {asString(result.r_call_hint) && (
            <div>
              <h4>{c.rHint}</h4>
              <pre class="osd-data">
                <code>{asString(result.r_call_hint)}</code>
              </pre>
            </div>
          )}
        </section>
      )}

      {result && (
        <section class="osd-card">
          {footnote.error && (
            <p class="osd-warning" role="alert">
              {footnote.error}
            </p>
          )}
          <div class="osd-columns">
            <NumericField
              id={fieldId(idPrefix, "footnote-alpha")}
              label={c.alpha}
              value={alpha}
              onInput={setAlpha}
            />
            <SelectField
              id={fieldId(idPrefix, "footnote-correction")}
              label={c.correction}
              value={correction}
              onChange={setCorrection}
            >
              <option value="">{c.none}</option>
              <option value="BH">Benjamini-Hochberg (FDR)</option>
              <option value="Holm">Holm-Bonferroni</option>
              <option value="Bonferroni">Bonferroni</option>
            </SelectField>
          </div>
          <div class="osd-actions">
            <CheckboxField
              id={fieldId(idPrefix, "footnote-two-sided")}
              label={c.twoSided}
              checked={twoSided}
              onChange={setTwoSided}
            />
          </div>
          <div class="osd-actions">
            <button
              type="button"
              class="osd-primary"
              disabled={footnote.busy}
              onClick={handleFootnote}
            >
              {footnote.busy ? c.footnoteBusy : c.footnoteButton}
            </button>
          </div>
          {footnote.result && (
            <CopyableBlock
              id={fieldId(idPrefix, "footnote")}
              label={c.footnoteTitle}
              text={footnote.result}
              c={c}
            />
          )}
        </section>
      )}
    </>
  );
}
