import { useState } from "preact/hooks";
import {
  CheckboxField,
  CopyableBlock,
  fieldId,
  Metric,
  NumericField,
  OutdatedNote,
  SelectField,
} from "./fields";
import { asString, displayValue } from "./payload";
import { requireOk, type ToolkitTabProps, useToolkitAction } from "./useToolkitAction";

const SAMPLE_DEFAULTS: Record<string, string> = {
  mean_diff: "5",
  sd: "10",
  p1: "0.30",
  p2: "0.50",
  sd_diff: "10",
  hr: "0.70",
  event_prob: "0.60",
  expected_prop: "0.30",
  half_width: "0.05",
  alpha: "0.05",
  power: "0.80",
  ratio: "1",
  dropout_rate: "0",
  confidence: "0.95",
};

type SampleMethod =
  | "two_means"
  | "two_proportions"
  | "paired_means"
  | "survival_logrank"
  | "single_proportion_ci";

export function SampleSizeTab({ request, lang, c, baseId }: ToolkitTabProps) {
  const [method, setMethod] = useState<SampleMethod>("two_means");
  const [params, setParams] = useState<Record<string, string>>({ ...SAMPLE_DEFAULTS });
  const [twoSided, setTwoSided] = useState(true);
  const [continuityCorrection, setContinuityCorrection] = useState(false);
  const idPrefix = `${baseId}-sample`;

  function setParam(key: string, value: string): void {
    setParams((prev) => ({ ...prev, [key]: value }));
  }

  function numberParam(key: string): number {
    return Number(params[key] ?? "");
  }

  function buildPayload(): Record<string, unknown> {
    if (method === "single_proportion_ci") {
      return {
        method,
        expected_prop: numberParam("expected_prop"),
        half_width: numberParam("half_width"),
        confidence: numberParam("confidence"),
        dropout_rate: numberParam("dropout_rate"),
      };
    }
    const base: Record<string, unknown> = {
      method,
      alpha: numberParam("alpha"),
      power: numberParam("power"),
      two_sided: twoSided,
      dropout_rate: numberParam("dropout_rate"),
    };
    if (method === "paired_means") {
      return {
        ...base,
        mean_diff: numberParam("mean_diff"),
        sd_diff: numberParam("sd_diff"),
      };
    }
    base.ratio = numberParam("ratio");
    if (method === "two_means") {
      return {
        ...base,
        mean_diff: numberParam("mean_diff"),
        sd: numberParam("sd"),
      };
    }
    if (method === "two_proportions") {
      return {
        ...base,
        p1: numberParam("p1"),
        p2: numberParam("p2"),
        continuity_correction: continuityCorrection,
      };
    }
    return {
      ...base,
      hr: numberParam("hr"),
      event_prob: numberParam("event_prob"),
    };
  }

  // The payload holds only what the chosen method uses, so an edit to a field
  // of another method does not hide the result.
  const { result, outdated, busy, error, run } = useToolkitAction(
    request,
    "/sample-size",
    [JSON.stringify(buildPayload())],
    requireOk,
  );

  function handleSubmit(event: Event): void {
    event.preventDefault();
    void run(buildPayload());
  }

  const justification =
    lang === "zh"
      ? asString(result?.justification_zh) || asString(result?.justification_en)
      : asString(result?.justification_en) || asString(result?.justification_zh);

  return (
    <>
      <form onSubmit={handleSubmit} noValidate>
        <div class="osd-columns">
          <SelectField
            id={fieldId(idPrefix, "method")}
            label={c.sampleMethod}
            value={method}
            onChange={(value) => setMethod(value as SampleMethod)}
          >
            <option value="two_means">{c.sampleMethodTwoMeans}</option>
            <option value="two_proportions">{c.sampleMethodTwoProportions}</option>
            <option value="paired_means">{c.sampleMethodPairedMeans}</option>
            <option value="survival_logrank">{c.sampleMethodSurvival}</option>
            <option value="single_proportion_ci">{c.sampleMethodSingleProp}</option>
          </SelectField>

          {method === "two_means" && (
            <>
              <NumericField
                id={fieldId(idPrefix, "mean_diff")}
                label={c.meanDiff}
                value={params.mean_diff ?? ""}
                onInput={(value) => setParam("mean_diff", value)}
              />
              <NumericField
                id={fieldId(idPrefix, "sd")}
                label={c.sd}
                value={params.sd ?? ""}
                onInput={(value) => setParam("sd", value)}
              />
            </>
          )}
          {method === "two_proportions" && (
            <>
              <NumericField
                id={fieldId(idPrefix, "p1")}
                label={c.p1}
                value={params.p1 ?? ""}
                onInput={(value) => setParam("p1", value)}
              />
              <NumericField
                id={fieldId(idPrefix, "p2")}
                label={c.p2}
                value={params.p2 ?? ""}
                onInput={(value) => setParam("p2", value)}
              />
            </>
          )}
          {method === "paired_means" && (
            <>
              <NumericField
                id={fieldId(idPrefix, "mean_diff")}
                label={c.meanDiff}
                value={params.mean_diff ?? ""}
                onInput={(value) => setParam("mean_diff", value)}
              />
              <NumericField
                id={fieldId(idPrefix, "sd_diff")}
                label={c.sdDiff}
                value={params.sd_diff ?? ""}
                onInput={(value) => setParam("sd_diff", value)}
              />
            </>
          )}
          {method === "survival_logrank" && (
            <>
              <NumericField
                id={fieldId(idPrefix, "hr")}
                label={c.hr}
                value={params.hr ?? ""}
                onInput={(value) => setParam("hr", value)}
              />
              <NumericField
                id={fieldId(idPrefix, "event_prob")}
                label={c.eventProb}
                value={params.event_prob ?? ""}
                onInput={(value) => setParam("event_prob", value)}
              />
            </>
          )}
          {method === "single_proportion_ci" ? (
            <>
              <NumericField
                id={fieldId(idPrefix, "expected_prop")}
                label={c.expectedProp}
                value={params.expected_prop ?? ""}
                onInput={(value) => setParam("expected_prop", value)}
              />
              <NumericField
                id={fieldId(idPrefix, "half_width")}
                label={c.halfWidth}
                value={params.half_width ?? ""}
                onInput={(value) => setParam("half_width", value)}
              />
              <NumericField
                id={fieldId(idPrefix, "confidence")}
                label={c.confidence}
                value={params.confidence ?? ""}
                onInput={(value) => setParam("confidence", value)}
              />
            </>
          ) : (
            <>
              <NumericField
                id={fieldId(idPrefix, "alpha")}
                label={c.alpha}
                value={params.alpha ?? ""}
                onInput={(value) => setParam("alpha", value)}
              />
              <NumericField
                id={fieldId(idPrefix, "power")}
                label={c.power}
                value={params.power ?? ""}
                onInput={(value) => setParam("power", value)}
              />
              {(method === "two_means" ||
                method === "two_proportions" ||
                method === "survival_logrank") && (
                <NumericField
                  id={fieldId(idPrefix, "ratio")}
                  label={c.ratio}
                  value={params.ratio ?? ""}
                  onInput={(value) => setParam("ratio", value)}
                />
              )}
            </>
          )}
          <NumericField
            id={fieldId(idPrefix, "dropout_rate")}
            label={c.dropoutRate}
            value={params.dropout_rate ?? ""}
            onInput={(value) => setParam("dropout_rate", value)}
          />
        </div>
        <div class="osd-actions">
          {method !== "single_proportion_ci" && (
            <CheckboxField
              id={fieldId(idPrefix, "two_sided")}
              label={c.twoSided}
              checked={twoSided}
              onChange={setTwoSided}
            />
          )}
          {method === "two_proportions" && (
            <CheckboxField
              id={fieldId(idPrefix, "continuity_correction")}
              label={c.continuityCorrection}
              checked={continuityCorrection}
              onChange={setContinuityCorrection}
            />
          )}
        </div>
        {error && (
          <p class="osd-warning" role="alert">
            {error}
          </p>
        )}
        <div class="osd-actions">
          <button type="submit" class="osd-primary" disabled={busy}>
            {busy ? c.calculating : c.calculateSample}
          </button>
        </div>
      </form>

      <OutdatedNote show={outdated && !busy} c={c} />
      {result && (
        <section class="osd-card">
          <h3>{c.sampleResultTitle}</h3>
          <dl class="osd-metrics">
            <Metric label={c.nGroup1}>{displayValue(result.n_group1)}</Metric>
            <Metric label={c.nGroup2}>{displayValue(result.n_group2)}</Metric>
            <Metric label={c.nTotal}>{displayValue(result.n_total)}</Metric>
            <Metric label={c.nGroup1Dropout}>{displayValue(result.n_group1_with_dropout)}</Metric>
            <Metric label={c.nGroup2Dropout}>{displayValue(result.n_group2_with_dropout)}</Metric>
            <Metric label={c.nTotalDropout}>{displayValue(result.n_total_with_dropout)}</Metric>
            {result.required_events !== undefined && result.required_events !== null && (
              <Metric label={c.requiredEvents}>{displayValue(result.required_events)}</Metric>
            )}
            {result.formula_name ? (
              <Metric label={c.formulaName}>{asString(result.formula_name)}</Metric>
            ) : null}
          </dl>
        </section>
      )}

      {result && justification && (
        <CopyableBlock
          id={fieldId(idPrefix, "justification")}
          label={lang === "zh" ? c.justificationZh : c.justificationEn}
          text={justification}
          c={c}
        />
      )}
    </>
  );
}
