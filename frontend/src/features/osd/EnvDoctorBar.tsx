import { useEffect, useRef, useState } from "preact/hooks";
import { LANG } from "../../i18n/runtime";
import { isAdminOnly } from "./ui";

export type DoctorStatus = "green" | "yellow" | "red";

export interface DoctorLight {
  id: string;
  status: DoctorStatus;
  title_zh: string;
  title_en: string;
  detail_zh: string;
  detail_en: string;
  fix_action: string | null;
}

export interface DoctorReport {
  ok?: boolean;
  overall: DoctorStatus;
  lights: DoctorLight[];
}

export interface ErrorRecoveryAction {
  id: string;
  label_zh: string;
  label_en: string;
  payload: string | null;
}

export interface TranslatedError {
  ok?: boolean;
  code: string;
  title_zh: string;
  title_en: string;
  explanation_zh: string;
  explanation_en: string;
  message: string;
  actions: ErrorRecoveryAction[];
  raw_excerpt: string;
}

type UiLang = "zh" | "en";

const STATUS_META: Record<DoctorStatus, { icon: string; zh: string; en: string }> = {
  green: { icon: "✓", zh: "正常", en: "OK" },
  yellow: { icon: "!", zh: "注意", en: "Warning" },
  red: { icon: "×", zh: "异常", en: "Error" },
};

const LIGHT_LABELS: Record<string, { zh: string; en: string }> = {
  model: { zh: "模型", en: "Model" },
  runtime: { zh: "本地环境", en: "Local Runtime" },
  scholarly: { zh: "学术工具", en: "Scholarly Tools" },
  storage: { zh: "存储空间", en: "Storage" },
};

const LIGHT_ORDER: Record<string, number> = {
  model: 0,
  runtime: 1,
  scholarly: 2,
  storage: 3,
};

const FIX_ACTION_LABELS: Record<string, { zh: string; en: string }> = {
  open_model_settings: { zh: "打开模型设置", en: "Open model settings" },
  open_env_wizard: { zh: "打开环境向导", en: "Open Environment Wizard" },
  open_mcp_settings: { zh: "打开学术工具设置", en: "Open scholarly tool settings" },
  free_disk_space: { zh: "清理存储空间", en: "Free disk space" },
};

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

function statusMeta(status: DoctorStatus) {
  return STATUS_META[status] ?? STATUS_META.green;
}

function lightLabel(light: DoctorLight, lang: UiLang): string {
  const fixed = LIGHT_LABELS[light.id];
  if (fixed) return pick(lang, fixed.zh, fixed.en);
  return pick(lang, light.title_zh, light.title_en) || light.id;
}

function fixActionLabel(action: string, lang: UiLang): string {
  const fixed = FIX_ACTION_LABELS[action];
  if (fixed) return pick(lang, fixed.zh, fixed.en);
  return pick(lang, "一键修复", "Fix now");
}

export interface EnvDoctorBarProps {
  report?: DoctorReport | null;
  loadReport?: () => Promise<DoctorReport>;
  onAction?: (action: string, payload?: string | null) => void;
  lang?: "zh" | "en";
}

/**
 * Four-light environment doctor bar. Each pill carries an icon, text and
 * color status; expanding a pill shows its plain-language detail and the
 * one-click fix action supplied by the backend.
 */
export function EnvDoctorBar({ report, loadReport, onAction, lang }: EnvDoctorBarProps) {
  const activeLang = resolveLang(lang);
  const idRef = useRef<string>("");
  if (!idRef.current) idRef.current = nextComponentId("osd-doctor");
  const uid = idRef.current;

  const [localReport, setLocalReport] = useState<DoctorReport | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [adminOnly, setAdminOnly] = useState(false);
  const [openId, setOpenId] = useState<string | null>(null);
  const aliveRef = useRef(true);
  const requestRef = useRef(0);

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  async function refresh() {
    if (!loadReport) return;
    const seq = ++requestRef.current;
    setBusy(true);
    setError("");
    try {
      const next = await loadReport();
      if (aliveRef.current && seq === requestRef.current && next) setLocalReport(next);
    } catch (cause) {
      if (aliveRef.current && seq === requestRef.current) {
        if (isAdminOnly(cause)) setAdminOnly(true);
        else setError(
          pick(
            activeLang,
            "无法读取环境状态，请稍后重试。",
            "Could not read the environment status. Please try again.",
          ),
        );
      }
    } finally {
      if (aliveRef.current && seq === requestRef.current) setBusy(false);
    }
  }

  useEffect(() => {
    if (report || !loadReport) return;
    void refresh();
    // Load once when no initial report was supplied.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const data = localReport ?? report ?? null;
  const lights = data && Array.isArray(data.lights)
    ? [...data.lights].sort((left, right) => {
        const a = LIGHT_ORDER[left.id] ?? 99;
        const b = LIGHT_ORDER[right.id] ?? 99;
        return a - b;
      })
    : [];
  const activeLight = openId ? lights.find((light) => light.id === openId) ?? null : null;
  const detailId = `${uid}-detail`;
  const overallMeta = data ? statusMeta(data.overall) : null;

  return (
    <section
      class="osd osd-doctor-bar"
      data-overall={data?.overall ?? "unknown"}
      aria-label={pick(activeLang, "环境检查", "Environment Check")}
    >
      <div class="osd-doctor-head">
        <h2>{pick(activeLang, "环境检查", "Environment Check")}</h2>
        {data && overallMeta && (
          <span
            class={`osd-doctor-overall osd-doctor-${data.overall}`}
            data-status={data.overall}
          >
            <span class="osd-doctor-icon" aria-hidden="true">
              {overallMeta.icon}
            </span>{" "}
            {pick(activeLang, "整体：", "Overall: ")}
            {pick(activeLang, overallMeta.zh, overallMeta.en)}
          </span>
        )}
        {!adminOnly && (
          <button
            type="button"
            class="osd-doctor-refresh"
            disabled={busy}
            onClick={() => void refresh()}
          >
            {busy ? pick(activeLang, "检查中…", "Checking…") : pick(activeLang, "刷新", "Refresh")}
          </button>
        )}
      </div>

      {busy && !data && (
        <p class="osd-muted" role="status">
          {pick(activeLang, "正在检查环境…", "Checking the environment…")}
        </p>
      )}
      {error && (
        <p class="osd-warning" role="alert">
          {error}
        </p>
      )}
      {adminOnly && (
        <p class="osd-muted" role="status">
          {pick(
            activeLang,
            "诊断仅对管理员开放。",
            "The environment check is available to the administrator only.",
          )}
        </p>
      )}
      {!data && !busy && !error && !adminOnly && (
        <p class="osd-muted">{pick(activeLang, "暂无环境检查结果。", "No environment check result yet.")}</p>
      )}

      {data && (
        <>
          <div
            class="osd-doctor-lights"
            role="group"
            aria-label={pick(activeLang, "四项环境状态", "Four environment status lights")}
          >
            {lights.map((light) => {
              const meta = statusMeta(light.status);
              const isOpen = openId === light.id;
              const label = lightLabel(light, activeLang);
              const statusText = pick(activeLang, meta.zh, meta.en);
              return (
                <button
                  key={light.id}
                  type="button"
                  class={`osd-doctor-pill osd-doctor-${light.status}`}
                  data-light={light.id}
                  data-status={light.status}
                  aria-expanded={isOpen}
                  aria-controls={isOpen ? detailId : undefined}
                  onClick={() => setOpenId(isOpen ? null : light.id)}
                >
                  <span class="osd-doctor-icon" aria-hidden="true">
                    {meta.icon}
                  </span>
                  <span class="osd-doctor-label">{label}</span>
                  <span class="osd-doctor-status" data-status={light.status}>
                    {statusText}
                  </span>
                </button>
              );
            })}
          </div>

          {activeLight && (
            <div
              id={detailId}
              class="osd-doctor-detail"
              role="region"
              aria-live="polite"
              aria-label={lightLabel(activeLight, activeLang)}
            >
              <div class="osd-doctor-detail-head">
                <strong>{pick(activeLang, activeLight.title_zh, activeLight.title_en)}</strong>
                <span
                  class={`osd-doctor-status osd-doctor-${activeLight.status}`}
                  data-status={activeLight.status}
                >
                  <span class="osd-doctor-icon" aria-hidden="true">
                    {statusMeta(activeLight.status).icon}
                  </span>{" "}
                  {pick(
                    activeLang,
                    statusMeta(activeLight.status).zh,
                    statusMeta(activeLight.status).en,
                  )}
                </span>
              </div>
              <p>{pick(activeLang, activeLight.detail_zh, activeLight.detail_en)}</p>
              {activeLight.fix_action && (
                <div class="osd-actions">
                  <button
                    type="button"
                    class="solid-btn small"
                    data-fix-action={activeLight.fix_action}
                    onClick={() => onAction?.(activeLight.fix_action as string)}
                  >
                    {fixActionLabel(activeLight.fix_action, activeLang)}
                  </button>
                </div>
              )}
            </div>
          )}
        </>
      )}
    </section>
  );
}

export interface FriendlyErrorBannerProps {
  error: TranslatedError | null | undefined;
  onAction?: (action: ErrorRecoveryAction) => void;
  onDismiss?: () => void;
  lang?: "zh" | "en";
}

/**
 * Plain-language error banner with one-click recovery actions, a dismiss
 * action, and a collapsed raw error excerpt for deeper diagnosis.
 */
export function FriendlyErrorBanner({
  error,
  onAction,
  onDismiss,
  lang,
}: FriendlyErrorBannerProps) {
  const activeLang = resolveLang(lang);
  const idRef = useRef<string>("");
  if (!idRef.current) idRef.current = nextComponentId("osd-error");
  const uid = idRef.current;

  if (!error) return null;

  const titleId = `${uid}-title`;
  const title =
    pick(activeLang, error.title_zh, error.title_en) ||
    pick(activeLang, "出错了", "Something went wrong");
  const explanation =
    pick(activeLang, error.explanation_zh, error.explanation_en) ||
    error.message ||
    pick(activeLang, "请稍后重试。", "Please try again.");
  const actions = Array.isArray(error.actions) ? error.actions : [];

  return (
    <section class="osd osd-error-banner" role="alert" aria-labelledby={titleId}>
      <div class="osd-error-banner-head">
        <span class="osd-error-icon" aria-hidden="true">
          !
        </span>
        <h3 id={titleId}>{title}</h3>
        <button type="button" class="osd-error-dismiss" onClick={() => onDismiss?.()}>
          {pick(activeLang, "忽略", "Dismiss")}
        </button>
      </div>
      <p class="osd-error-explanation">{explanation}</p>
      {actions.length > 0 && (
        <div class="osd-actions osd-error-actions">
          {actions.map((action, index) => (
            <button
              key={`${action.id}-${index}`}
              type="button"
              class={index === 0 ? "solid-btn small" : "small"}
              data-action-id={action.id}
              onClick={() => onAction?.(action)}
            >
              {pick(activeLang, action.label_zh, action.label_en) || action.id}
            </button>
          ))}
        </div>
      )}
      <details class="osd-error-raw">
        <summary>{pick(activeLang, "查看原始错误", "Show original error")}</summary>
        <pre class="osd-error-raw-text">
          {error.raw_excerpt || pick(activeLang, "（无原始信息）", "(no raw message)")}
        </pre>
      </details>
    </section>
  );
}
