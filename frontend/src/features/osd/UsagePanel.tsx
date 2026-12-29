import { useEffect, useRef, useState } from "preact/hooks";
import { LANG } from "../../i18n/runtime";
import { isAdminOnly } from "./ui";

/** The backend's four aggregation windows. */
export type UsageWindow = "day" | "week" | "month" | "all";

/** Shared counters returned by every usage bucket in ``usage_stats.py``. */
export interface UsageTotals {
  input_tokens: number;
  cached_tokens: number;
  output_tokens: number;
  total_tokens: number;
  event_count: number;
  estimated_cost_usd: number | null;
  unpriced_tokens: number;
}

/** One UTC day in ``daily_series``. */
export interface UsageDailyPoint {
  date: string;
  input_tokens: number;
  cached_tokens: number;
  output_tokens: number;
  total_tokens: number;
  estimated_cost_usd: number | null;
}

/** Values stored under ``by_model``. */
export type UsageModelRow = UsageTotals;

/** Values stored under ``by_role``. */
export type UsageRoleRow = UsageTotals;

/** Values stored under ``by_billing_mode``. */
export type UsageBillingRow = UsageTotals;

/** Response from ``GET /usage/summary?window=...``. */
export interface UsageSummaryPayload extends UsageTotals {
  window: UsageWindow;
  by_model: Record<string, UsageModelRow>;
  by_role: Record<string, UsageRoleRow>;
  by_billing_mode: Record<string, UsageBillingRow>;
  daily_series: UsageDailyPoint[];
}

/** Response from ``GET /usage/session?session_id=...``. */
export interface SessionUsagePayload extends UsageTotals {
  session_id: string;
  by_model: Record<string, UsageModelRow>;
  by_role: Record<string, UsageRoleRow>;
  by_billing_mode: Record<string, UsageBillingRow>;
  daily_series: UsageDailyPoint[];
}

export interface PricingEntry {
  input: number;
  cached_input: number;
  output: number;
}

export type PricingMap = Record<string, PricingEntry>;

/** Response from ``GET`` / ``PUT /usage/pricing``. */
export interface PricingPayload {
  default_pricing: PricingMap;
  custom_pricing: PricingMap;
}

type UiLang = "zh" | "en";

const WINDOWS: readonly UsageWindow[] = ["day", "week", "month", "all"];
const PLAN_OR_LOCAL_MODES = new Set(["chatgpt_web", "local", "subscription"]);
const TOKEN_UNIT: Record<UiLang, string> = { zh: "tokens", en: "tokens" };

let componentCounter = 0;
function nextComponentId(prefix: string): string {
  componentCounter += 1;
  return `${prefix}-${componentCounter}`;
}

function resolveLang(lang?: UiLang): UiLang {
  if (lang === "zh" || lang === "en") return lang;
  return LANG === "en" ? "en" : "zh";
}

function pick(lang: UiLang, zh: string, en: string): string {
  if (lang === "en") return en || zh;
  return zh || en;
}

function trimTrailingZeros(text: string): string {
  if (!text.includes(".")) return text;
  return text.replace(/\.?0+$/, "");
}

/** Compact token count: 850 -> "850", 12400 -> "12.4k", 1250000 -> "1.25M". */
export function formatTokenCount(n: number): string {
  const value = Number.isFinite(n) && n > 0 ? n : 0;
  if (value < 1000) return String(Math.round(value));
  if (value < 1_000_000) {
    const thousands = value / 1000;
    if (Number(thousands.toFixed(1)) >= 1000) {
      return `${trimTrailingZeros((value / 1_000_000).toFixed(2))}M`;
    }
    return `${trimTrailingZeros(thousands.toFixed(1))}k`;
  }
  if (value < 1_000_000_000) {
    return `${trimTrailingZeros((value / 1_000_000).toFixed(2))}M`;
  }
  return `${trimTrailingZeros((value / 1_000_000_000).toFixed(2))}B`;
}

/** Format a metered dollar estimate with four decimals; never used for null. */
function formatUsd(value: number): string {
  const safe = Number.isFinite(value) && value > 0 ? value : 0;
  return `$${safe.toFixed(4)}`;
}

function hasPlanOrLocalOnly(payload: {
  by_billing_mode?: Record<string, UsageBillingRow> | null;
}): boolean {
  const modes = Object.keys(payload.by_billing_mode ?? {});
  return modes.length > 0 && modes.every((mode) => PLAN_OR_LOCAL_MODES.has(mode));
}

function costLabel(
  payload: {
    estimated_cost_usd: number | null;
    by_billing_mode?: Record<string, UsageBillingRow> | null;
  },
  lang: UiLang,
): string {
  if (typeof payload.estimated_cost_usd === "number" && Number.isFinite(payload.estimated_cost_usd)) {
    return formatUsd(payload.estimated_cost_usd);
  }
  if (hasPlanOrLocalOnly(payload)) return pick(lang, "订阅/本地", "Plan / Local");
  return pick(lang, "未定价", "Unpriced");
}

function windowLabel(window: UsageWindow, lang: UiLang): string {
  switch (window) {
    case "day":
      return pick(lang, "今日", "Today");
    case "week":
      return pick(lang, "7天", "7 days");
    case "month":
      return pick(lang, "30天", "30 days");
    case "all":
      return pick(lang, "全部", "All");
  }
}

function numberOrZero(value: unknown): number {
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
}

export interface UsagePillProps {
  sessionId: string;
  data?: SessionUsagePayload | null;
  loadSession?: (sessionId: string) => Promise<SessionUsagePayload>;
  /** Change it to read the session usage again; a new `loadSession` alone does not. */
  refreshKey?: number;
  lang?: "zh" | "en";
  onOpenPanel?: () => void;
}

/**
 * Compact composer/session usage pill. Clicking opens the full Usage & Cost
 * panel; cost is shown only when the backend produced a metered estimate.
 */
export function UsagePill({
  sessionId,
  data,
  loadSession,
  refreshKey = 0,
  lang,
  onOpenPanel,
}: UsagePillProps) {
  const activeLang = resolveLang(lang);
  const [loaded, setLoaded] = useState<{ sessionId: string; payload: SessionUsagePayload } | null>(null);
  const loadRef = useRef(loadSession);
  loadRef.current = loadSession;
  const shouldLoad = Boolean(sessionId && !data && loadSession);

  useEffect(() => {
    if (!shouldLoad) return;
    let active = true;
    void Promise.resolve()
      .then(() => loadRef.current?.(sessionId))
      .then(
        (payload) => {
          if (active && payload) setLoaded({ sessionId, payload });
        },
        () => {
          /* The pill stays unobtrusive when session usage is unavailable. */
        },
      );
    return () => {
      active = false;
    };
  }, [sessionId, shouldLoad, refreshKey]);

  const payload = data ?? (loaded && loaded.sessionId === sessionId ? loaded.payload : null);
  const text = payload
    ? `${formatTokenCount(numberOrZero(payload.total_tokens))} ${TOKEN_UNIT[activeLang]} · ${costLabel(payload, activeLang)}`
    : pick(activeLang, "用量", "Usage");

  return (
    <button
      type="button"
      class="osd osd-pill osd-usage-pill"
      data-session-id={sessionId}
      title={pick(activeLang, "查看用量与费用", "Open usage and costs")}
      onClick={() => onOpenPanel?.()}
    >
      {text}
    </button>
  );
}

export interface UsagePanelProps {
  summary?: UsageSummaryPayload | null;
  loadSummary?: (window: UsageWindow) => Promise<UsageSummaryPayload>;
  loadPricing?: () => Promise<PricingPayload>;
  savePricing?: (pricing: PricingMap) => Promise<PricingPayload | void>;
  lang?: "zh" | "en";
  close?: () => void;
}

type PricingField = "model" | "input" | "cachedInput" | "output";

function rateError(raw: string, lang: UiLang): string | null {
  const text = raw.trim();
  if (!text) return pick(lang, "请填写单价。", "Enter a price.");
  const value = Number(text);
  if (!Number.isFinite(value)) return pick(lang, "请输入有效数字。", "Enter a valid number.");
  if (value < 0) return pick(lang, "单价不能为负数。", "Price cannot be negative.");
  return null;
}

function modelError(raw: string, lang: UiLang): string | null {
  if (!raw.trim()) return pick(lang, "请输入模型名称。", "Enter a model name.");
  return null;
}

/**
 * Usage & Cost panel: time-window switcher, KPI cards, daily bar series,
 * per-model table and a custom pricing override editor.
 */
export function UsagePanel({
  summary,
  loadSummary,
  loadPricing,
  savePricing,
  lang,
  close,
}: UsagePanelProps) {
  const activeLang = resolveLang(lang);
  const idRef = useRef<string>("");
  if (!idRef.current) idRef.current = nextComponentId("osd-usage");
  const uid = idRef.current;

  const [window, setWindow] = useState<UsageWindow>(summary?.window ?? "month");
  const [fetched, setFetched] = useState<{ window: UsageWindow; payload: UsageSummaryPayload } | null>(null);
  const [busy, setBusy] = useState(false);
  const [summaryError, setSummaryError] = useState("");
  const [adminOnly, setAdminOnly] = useState(false);
  const requestRef = useRef(0);
  const aliveRef = useRef(true);

  const [pricing, setPricing] = useState<PricingPayload | null>(null);
  const [pricingLoadError, setPricingLoadError] = useState("");

  const [modelInput, setModelInput] = useState("");
  const [inputRate, setInputRate] = useState("");
  const [cachedRate, setCachedRate] = useState("");
  const [outputRate, setOutputRate] = useState("");
  const [touched, setTouched] = useState<Record<PricingField, boolean>>({
    model: false,
    input: false,
    cachedInput: false,
    output: false,
  });
  const [submitted, setSubmitted] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveNotice, setSaveNotice] = useState<{ kind: "ok" | "error"; message: string } | null>(null);

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  async function switchWindow(next: UsageWindow) {
    setWindow(next);
    if (!loadSummary) return;
    const seq = ++requestRef.current;
    setBusy(true);
    setSummaryError("");
    try {
      const payload = await loadSummary(next);
      if (aliveRef.current && seq === requestRef.current && payload) setFetched({ window: next, payload });
    } catch (cause) {
      if (aliveRef.current && seq === requestRef.current) {
        if (isAdminOnly(cause)) setAdminOnly(true);
        else setSummaryError(
          pick(
            activeLang,
            "无法更新用量汇总，请稍后重试。",
            "Could not refresh the usage summary. Please try again.",
          ),
        );
      }
    } finally {
      if (aliveRef.current && seq === requestRef.current) setBusy(false);
    }
  }

  useEffect(() => {
    if (summary || !loadSummary) return;
    void switchWindow(window);
    // Load once for the initial window; later switches call switchWindow directly.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const loadPricingRef = useRef(loadPricing);
  loadPricingRef.current = loadPricing;
  const canLoadPricing = Boolean(loadPricing);
  useEffect(() => {
    if (!canLoadPricing) return;
    let active = true;
    void Promise.resolve()
      .then(() => loadPricingRef.current?.())
      .then(
        (payload) => {
          if (!active) return;
          if (payload) {
            setPricing(payload);
            setPricingLoadError("");
          }
        },
        () => {
          if (active) {
            setPricingLoadError(
              pick(activeLang, "无法加载自定义价格，请稍后重试。", "Could not load custom pricing. Please try again."),
            );
          }
        },
      );
    return () => {
      active = false;
    };
  }, [canLoadPricing]);

  // Never show the numbers of one range under the name of another: while a new
  // range loads, or when it could not be loaded, there is nothing to show yet.
  const data =
    fetched?.window === window
      ? fetched.payload
      : summary && (!loadSummary || summary.window === window)
        ? summary
        : null;

  const errors: Record<PricingField, string | null> = {
    model: modelError(modelInput, activeLang),
    input: rateError(inputRate, activeLang),
    cachedInput: rateError(cachedRate, activeLang),
    output: rateError(outputRate, activeLang),
  };

  const showError = (field: PricingField): boolean =>
    (submitted || touched[field]) && errors[field] !== null;

  const fieldErrorId = (field: PricingField): string => `${uid}-${field}-err`;
  const fieldHintId = (field: PricingField): string => `${uid}-${field}-hint`;
  const describedBy = (field: PricingField): string =>
    showError(field) ? `${fieldHintId(field)} ${fieldErrorId(field)}` : fieldHintId(field);

  function markTouched(field: PricingField) {
    setTouched((previous) => (previous[field] ? previous : { ...previous, [field]: true }));
  }

  async function submitPricing() {
    setSubmitted(true);
    setSaveNotice(null);
    const currentErrors: Record<PricingField, string | null> = {
      model: modelError(modelInput, activeLang),
      input: rateError(inputRate, activeLang),
      cachedInput: rateError(cachedRate, activeLang),
      output: rateError(outputRate, activeLang),
    };
    if (Object.values(currentErrors).some((value) => value !== null)) return;
    if (!savePricing) return;

    const modelKey = modelInput.trim().toLowerCase();
    setSaving(true);
    // Saving replaces the whole price list, so it must start from what the
    // server holds now: a list that is still loading, failed to load or was
    // edited in another window would delete the prices missing from it.
    let saved = pricing;
    if (loadPricing) {
      try {
        saved = (await loadPricing()) || null;
      } catch {
        saved = null;
      }
      if (!aliveRef.current) return;
      if (!saved) {
        setSaving(false);
        setSaveNotice({
          kind: "error",
          message: pick(
            activeLang,
            "保存失败，请稍后重试。",
            "Could not save custom pricing. Please try again.",
          ),
        });
        return;
      }
      setPricing(saved);
      setPricingLoadError("");
    }
    const nextMap: PricingMap = {
      ...(saved?.custom_pricing ?? {}),
      [modelKey]: {
        input: Number(inputRate),
        cached_input: Number(cachedRate),
        output: Number(outputRate),
      },
    };

    try {
      const result = await savePricing(nextMap);
      if (!aliveRef.current) return;
      if (result) {
        setPricing(result);
      } else {
        setPricing((previous) => ({
          default_pricing: previous?.default_pricing ?? {},
          custom_pricing: nextMap,
        }));
      }
      setSaveNotice({
        kind: "ok",
        message: pick(activeLang, "自定义价格已保存。", "Custom pricing saved."),
      });
      setModelInput("");
      setInputRate("");
      setCachedRate("");
      setOutputRate("");
      setTouched({ model: false, input: false, cachedInput: false, output: false });
      setSubmitted(false);
    } catch {
      if (aliveRef.current) {
        setSaveNotice({
          kind: "error",
          message: pick(
            activeLang,
            "保存失败，请稍后重试。",
            "Could not save custom pricing. Please try again.",
          ),
        });
      }
    } finally {
      if (aliveRef.current) setSaving(false);
    }
  }

  const totalTokens = numberOrZero(data?.total_tokens);
  const inputTokens = numberOrZero(data?.input_tokens);
  const cachedTokens = numberOrZero(data?.cached_tokens);
  const outputTokens = numberOrZero(data?.output_tokens);
  const estimatedCost = data?.estimated_cost_usd ?? null;
  const unpricedTokens = numberOrZero(data?.unpriced_tokens);
  const authorTokens = numberOrZero(data?.by_role?.author?.total_tokens);
  const reviewerTokens = numberOrZero(data?.by_role?.reviewer?.total_tokens);
  const costText = data
    ? costLabel(
        { estimated_cost_usd: estimatedCost, by_billing_mode: data.by_billing_mode },
        activeLang,
      )
    : pick(activeLang, "未定价", "Unpriced");

  const dailyPoints = data?.daily_series ?? [];
  const maxDaily = dailyPoints.reduce((max, point) => Math.max(max, numberOrZero(point.total_tokens)), 0);
  const modelRows = data ? Object.entries(data.by_model ?? {}) : [];
  const customEntries = Object.entries(pricing?.custom_pricing ?? {});

  const tableCaptionId = `${uid}-models-caption`;
  const titleId = `${uid}-title`;

  const fieldHint = {
    model: pick(
      activeLang,
      "按模型名称前缀匹配，例如 gpt-4o-mini、claude-sonnet。",
      "Matched by model-name prefix, e.g. gpt-4o-mini or claude-sonnet.",
    ),
    input: pick(
      activeLang,
      "未命中缓存的输入 token 单价（USD / 1M）。",
      "Uncached input price in USD per 1M tokens.",
    ),
    cachedInput: pick(
      activeLang,
      "缓存命中的输入 token 单价（USD / 1M）。",
      "Cached input price in USD per 1M tokens.",
    ),
    output: pick(
      activeLang,
      "输出 token 单价（USD / 1M）。",
      "Output price in USD per 1M tokens.",
    ),
  };

  const header = (
    <header class="osd-usage-head">
      <h2 id={titleId}>{pick(activeLang, "用量与费用", "Usage & Cost")}</h2>
      {close && (
        <button type="button" class="osd-usage-close" onClick={close}>
          {pick(activeLang, "关闭", "Close")}
        </button>
      )}
    </header>
  );

  // Totals over every member and the price list belong to the administrator,
  // so there is nothing here a member could switch, retry or save.
  if (adminOnly) {
    return (
      <section class="osd osd-usage-panel" aria-labelledby={titleId}>
        {header}
        <p class="osd-muted" role="status">
          {pick(
            activeLang,
            "团队总用量与费用仅管理员可查看；如需查看当前会话的用量，请点击输入框上方的用量标签。",
            "Team totals and prices are available to the administrator only. The usage button above the message box shows the tokens of the open session.",
          )}
        </p>
      </section>
    );
  }

  return (
    <section class="osd osd-usage-panel" aria-labelledby={titleId}>
      {header}

      <div class="osd-segments" role="group" aria-label={pick(activeLang, "统计时间范围", "Usage time range")}>
        {WINDOWS.map((candidate) => (
          <button
            key={candidate}
            type="button"
            aria-pressed={window === candidate}
            onClick={() => void switchWindow(candidate)}
          >
            {windowLabel(candidate, activeLang)}
          </button>
        ))}
      </div>

      {busy && data && (
        <p class="osd-muted" role="status">
          {pick(activeLang, "正在更新用量…", "Refreshing usage…")}
        </p>
      )}
      {summaryError && (
        <p class="osd-warning" role="alert">
          {summaryError}
        </p>
      )}

      {data ? (
        <>
          <div class="osd-usage-kpis">
            <div class="osd-kpi">
              <span class="osd-kpi-label">{pick(activeLang, "总 Token 数", "Total Tokens")}</span>
              <strong class="osd-kpi-value">{formatTokenCount(totalTokens)}</strong>
            </div>

            <div class="osd-kpi">
              <span class="osd-kpi-label">{pick(activeLang, "输入 / 缓存 / 输出", "Input / Cached / Output")}</span>
              <dl class="osd-usage-mini">
                <div>
                  <dt>{pick(activeLang, "输入", "Input")}</dt>
                  <dd>{formatTokenCount(inputTokens)}</dd>
                </div>
                <div>
                  <dt>{pick(activeLang, "缓存", "Cached")}</dt>
                  <dd>{formatTokenCount(cachedTokens)}</dd>
                </div>
                <div>
                  <dt>{pick(activeLang, "输出", "Output")}</dt>
                  <dd>{formatTokenCount(outputTokens)}</dd>
                </div>
              </dl>
            </div>

            <div class="osd-kpi">
              <span class="osd-kpi-label">{pick(activeLang, "作者 / 审阅", "Author / Reviewer")}</span>
              <dl class="osd-usage-mini">
                <div>
                  <dt>{pick(activeLang, "作者", "Author")}</dt>
                  <dd>{formatTokenCount(authorTokens)}</dd>
                </div>
                <div>
                  <dt>{pick(activeLang, "审阅", "Reviewer")}</dt>
                  <dd>{formatTokenCount(reviewerTokens)}</dd>
                </div>
              </dl>
            </div>

            <div class="osd-kpi">
              <span class="osd-kpi-label">{pick(activeLang, "估算费用", "Estimated USD")}</span>
              <strong class="osd-kpi-value" data-cost={estimatedCost === null ? "unpriced" : "priced"}>
                {costText}
              </strong>
              <span class="osd-kpi-note">
                {unpricedTokens > 0
                  ? pick(
                      activeLang,
                      `另有 ${formatTokenCount(unpricedTokens)} tokens 未计入估算。`,
                      `${formatTokenCount(unpricedTokens)} tokens are not included in this estimate.`,
                    )
                  : pick(activeLang, "全部用量已计入估算。", "All usage is included in this estimate.")}
              </span>
            </div>
          </div>

          <section class="osd-usage-daily-section">
            <h3>{pick(activeLang, "每日用量", "Daily usage")}</h3>
            {dailyPoints.length > 0 ? (
              <div
                class="osd-usage-bars"
                role="list"
                aria-label={pick(activeLang, "每日 Token 用量柱状图", "Daily token usage bar series")}
              >
                {dailyPoints.map((point) => {
                  const total = numberOrZero(point.total_tokens);
                  const percent = maxDaily > 0 ? Math.round((total / maxDaily) * 100) : 0;
                  const label = `${point.date}: ${formatTokenCount(total)} ${TOKEN_UNIT[activeLang]}`;
                  return (
                    <div key={point.date} class="osd-usage-bar-col" role="listitem" aria-label={label} title={label}>
                      <span
                        class="osd-usage-bar"
                        data-date={point.date}
                        data-tokens={total}
                        style={{ height: `${percent}%` }}
                        aria-hidden="true"
                      />
                    </div>
                  );
                })}
              </div>
            ) : (
              <p class="osd-muted">{pick(activeLang, "暂无每日用量。", "No daily usage yet.")}</p>
            )}
          </section>

          <section class="osd-usage-models-section">
            <h3>{pick(activeLang, "按模型统计", "Usage by model")}</h3>
            <div tabindex={0} role="region" aria-labelledby={tableCaptionId} class="osd-table-wrap">
              <table class="osd-usage-table">
                <caption id={tableCaptionId}>{pick(activeLang, "按模型统计", "Usage by model")}</caption>
                <thead>
                  <tr>
                    <th scope="col">{pick(activeLang, "模型", "Model")}</th>
                    <th scope="col">{pick(activeLang, "总 Token 数", "Total Tokens")}</th>
                    <th scope="col">{pick(activeLang, "输入", "Input")}</th>
                    <th scope="col">{pick(activeLang, "缓存", "Cached")}</th>
                    <th scope="col">{pick(activeLang, "输出", "Output")}</th>
                    <th scope="col">{pick(activeLang, "调用次数", "Calls")}</th>
                    <th scope="col">{pick(activeLang, "估算费用", "Estimated USD")}</th>
                  </tr>
                </thead>
                <tbody>
                  {modelRows.length === 0 ? (
                    <tr>
                      <td colSpan={7}>{pick(activeLang, "暂无模型用量记录。", "No model usage recorded yet.")}</td>
                    </tr>
                  ) : (
                    modelRows.map(([model, row]) => {
                      const rowTotal = numberOrZero(row.total_tokens);
                      const rowCost =
                        typeof row.estimated_cost_usd === "number" && Number.isFinite(row.estimated_cost_usd)
                          ? formatUsd(row.estimated_cost_usd)
                          : rowTotal === 0
                            ? "—"
                            : hasPlanOrLocalOnly(data)
                              ? pick(activeLang, "订阅/本地", "Plan / Local")
                              : pick(activeLang, "未定价", "Unpriced");
                      return (
                        <tr key={model}>
                          <th scope="row">{model}</th>
                          <td>{formatTokenCount(rowTotal)}</td>
                          <td>{formatTokenCount(numberOrZero(row.input_tokens))}</td>
                          <td>{formatTokenCount(numberOrZero(row.cached_tokens))}</td>
                          <td>{formatTokenCount(numberOrZero(row.output_tokens))}</td>
                          <td>{numberOrZero(row.event_count)}</td>
                          <td>{rowCost}</td>
                        </tr>
                      );
                    })
                  )}
                </tbody>
              </table>
            </div>
          </section>
        </>
      ) : busy ? (
        <p class="osd-muted" role="status">
          {pick(activeLang, "正在读取用量…", "Loading usage…")}
        </p>
      ) : summaryError ? null : (
        <p class="osd-muted" role="status">
          {pick(activeLang, "暂无用量数据。", "No usage data yet.")}
        </p>
      )}

      <details class="osd-usage-pricing">
        <summary>{pick(activeLang, "自定义价格", "Custom pricing")}</summary>
        <p class="osd-muted">
          {pick(
            activeLang,
            "为未收录或新增的模型设置 USD / 百万 tokens 单价；保存后将用于重新估算费用。",
            "Set USD per 1M token prices for a new or previously unlisted model; saved overrides are used for future estimates.",
          )}
        </p>
        {pricingLoadError && (
          <p class="osd-warning" role="alert">
            {pricingLoadError}
          </p>
        )}
        {customEntries.length > 0 && (
          <div class="osd-usage-custom-prices">
            <h4>{pick(activeLang, "已保存的自定义价格", "Saved custom prices")}</h4>
            <ul>
              {customEntries.map(([key, entry]) => (
                <li key={key}>
                  <code>{key}</code> · {pick(activeLang, "输入", "Input")} ${entry.input}/1M ·{" "}
                  {pick(activeLang, "缓存", "Cached")} ${entry.cached_input}/1M ·{" "}
                  {pick(activeLang, "输出", "Output")} ${entry.output}/1M
                </li>
              ))}
            </ul>
          </div>
        )}

        <form
          class="osd-usage-pricing-form"
          noValidate
          aria-label={pick(activeLang, "自定义价格编辑", "Custom pricing editor")}
          onSubmit={(event) => {
            event.preventDefault();
            void submitPricing();
          }}
        >
          <div class="osd-field">
            <label htmlFor={`${uid}-model`}>{pick(activeLang, "模型名称", "Model name")}</label>
            <span id={fieldHintId("model")} class="osd-field-hint">
              {fieldHint.model}
            </span>
            <input
              id={`${uid}-model`}
              name="model"
              type="text"
              required
              autoComplete="off"
              spellcheck={false}
              value={modelInput}
              class={showError("model") ? "osd-field-invalid" : undefined}
              aria-invalid={showError("model") ? "true" : "false"}
              aria-describedby={describedBy("model")}
              onInput={(event) => {
                setModelInput(event.currentTarget.value);
                setSaveNotice(null);
              }}
              onBlur={() => markTouched("model")}
            />
            {showError("model") && (
              <div id={fieldErrorId("model")} class="osd-field-error">
                <span aria-hidden="true">!</span> {errors.model}
              </div>
            )}
          </div>

          <div class="osd-field">
            <label htmlFor={`${uid}-input`}>{pick(activeLang, "输入单价", "Input price")}</label>
            <span id={fieldHintId("input")} class="osd-field-hint">
              {fieldHint.input}
            </span>
            <input
              id={`${uid}-input`}
              name="input"
              type="number"
              min="0"
              step="any"
              required
              inputMode="decimal"
              value={inputRate}
              class={showError("input") ? "osd-field-invalid" : undefined}
              aria-invalid={showError("input") ? "true" : "false"}
              aria-describedby={describedBy("input")}
              onInput={(event) => {
                setInputRate(event.currentTarget.value);
                setSaveNotice(null);
              }}
              onBlur={() => markTouched("input")}
            />
            {showError("input") && (
              <div id={fieldErrorId("input")} class="osd-field-error">
                <span aria-hidden="true">!</span> {errors.input}
              </div>
            )}
          </div>

          <div class="osd-field">
            <label htmlFor={`${uid}-cachedInput`}>{pick(activeLang, "缓存输入单价", "Cached input price")}</label>
            <span id={fieldHintId("cachedInput")} class="osd-field-hint">
              {fieldHint.cachedInput}
            </span>
            <input
              id={`${uid}-cachedInput`}
              name="cached_input"
              type="number"
              min="0"
              step="any"
              required
              inputMode="decimal"
              value={cachedRate}
              class={showError("cachedInput") ? "osd-field-invalid" : undefined}
              aria-invalid={showError("cachedInput") ? "true" : "false"}
              aria-describedby={describedBy("cachedInput")}
              onInput={(event) => {
                setCachedRate(event.currentTarget.value);
                setSaveNotice(null);
              }}
              onBlur={() => markTouched("cachedInput")}
            />
            {showError("cachedInput") && (
              <div id={fieldErrorId("cachedInput")} class="osd-field-error">
                <span aria-hidden="true">!</span> {errors.cachedInput}
              </div>
            )}
          </div>

          <div class="osd-field">
            <label htmlFor={`${uid}-output`}>{pick(activeLang, "输出单价", "Output price")}</label>
            <span id={fieldHintId("output")} class="osd-field-hint">
              {fieldHint.output}
            </span>
            <input
              id={`${uid}-output`}
              name="output"
              type="number"
              min="0"
              step="any"
              required
              inputMode="decimal"
              value={outputRate}
              class={showError("output") ? "osd-field-invalid" : undefined}
              aria-invalid={showError("output") ? "true" : "false"}
              aria-describedby={describedBy("output")}
              onInput={(event) => {
                setOutputRate(event.currentTarget.value);
                setSaveNotice(null);
              }}
              onBlur={() => markTouched("output")}
            />
            {showError("output") && (
              <div id={fieldErrorId("output")} class="osd-field-error">
                <span aria-hidden="true">!</span> {errors.output}
              </div>
            )}
          </div>

          <div class="osd-actions">
            <button type="submit" class="solid-btn small" disabled={saving}>
              {saving
                ? pick(activeLang, "正在保存…", "Saving…")
                : pick(activeLang, "保存价格", "Save pricing")}
            </button>
          </div>
          {saveNotice && (
            <p
              class={saveNotice.kind === "error" ? "osd-warning" : "osd-muted"}
              role={saveNotice.kind === "error" ? "alert" : "status"}
            >
              {saveNotice.message}
            </p>
          )}
        </form>
      </details>
    </section>
  );
}
