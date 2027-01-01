import { useEffect, useState } from "preact/hooks";
import { formatAutoErrorMessage } from "./api";
import { autoModeT } from "./copy";
import {
  autoError,
  autoLoading,
  autoMutating,
  autoRun,
  cancelAutoRun,
  pauseAutoRun,
  refreshAutoMode,
  resumeAutoRun,
  startAutoRun,
} from "./store";
import {
  ACTIVE_AUTO_STATES,
  DEFAULT_AUTO_CAPS,
  EFFORT_LEVELS,
  SPEED_TIERS,
  type AutoModelOption,
  type AutoRunRow,
  type CapsPatch,
  type EffortLevel,
  type SpeedTier,
} from "./types";

export interface AutoModePanelProps {
  sessionId: string;
  models?: readonly (string | AutoModelOption)[];
  defaultModel?: string | null;
  onClose?: () => void;
}

function normalizeModels(
  models: readonly (string | AutoModelOption)[] | undefined,
): AutoModelOption[] {
  if (!models) return [];
  return models.map((m) => (typeof m === "string" ? { value: m, label: m } : m));
}

function formatUsd(uusd: number): string {
  return (uusd / 1_000_000).toFixed(2);
}

function formatMin(ms: number): string {
  return (ms / 60_000).toFixed(1);
}

function parsePositiveInt(raw: string): number | undefined {
  const n = Number(raw);
  if (!raw.trim() || !Number.isFinite(n) || n < 1) return undefined;
  return Math.floor(n);
}

function parseNonNegInt(raw: string): number | undefined {
  const n = Number(raw);
  if (!raw.trim() || !Number.isFinite(n) || n < 0) return undefined;
  return Math.floor(n);
}

function parsePositiveFloat(raw: string): number | undefined {
  const n = Number(raw);
  if (!raw.trim() || !Number.isFinite(n) || n <= 0) return undefined;
  return n;
}

function AutoRunSummary({ run }: { run: AutoRunRow }) {
  const spendText =
    run.max_spend_uusd != null
      ? autoModeT(
          "autoMode.meter.usd",
          formatUsd(run.spent_uusd),
          formatUsd(run.max_spend_uusd),
        )
      : autoModeT("autoMode.meter.usdUnlimited", formatUsd(run.spent_uusd));

  return (
    <section class="am-run-card" data-state={run.state} data-auto-id={run.id}>
      <div class="am-run-head">
        <span class={`am-state-badge am-state-${run.state}`}>
          {autoModeT(`autoMode.state.${run.state}`)}
        </span>
        {run.reason ? <span class="am-run-reason">{run.reason}</span> : null}
      </div>
      <dl class="am-run-meta">
        <dt>{autoModeT("autoMode.label.goal")}</dt>
        <dd>{run.goal}</dd>
        <dt>{autoModeT("autoMode.label.doneWhen")}</dt>
        <dd>{run.done_when}</dd>
      </dl>
      <div class="am-meters">
        <div class="am-meter-cell">
          <span class="am-meter-label">{autoModeT("autoMode.meter.steps")}</span>
          <span class="am-meter-val">
            {autoModeT("autoMode.meter.ratio", run.steps, run.max_steps)}
          </span>
        </div>
        <div class="am-meter-cell">
          <span class="am-meter-label">{autoModeT("autoMode.meter.tokens")}</span>
          <span class="am-meter-val">
            {autoModeT("autoMode.meter.ratio", run.tokens, run.max_tokens)}
          </span>
        </div>
        <div class="am-meter-cell">
          <span class="am-meter-label">{autoModeT("autoMode.meter.activeTime")}</span>
          <span class="am-meter-val">
            {autoModeT(
              "autoMode.meter.minutes",
              formatMin(run.active_ms),
              formatMin(run.max_active_ms),
            )}
          </span>
        </div>
        <div class="am-meter-cell">
          <span class="am-meter-label">{autoModeT("autoMode.meter.spend")}</span>
          <span class="am-meter-val">{spendText}</span>
        </div>
        <div class="am-meter-cell">
          <span class="am-meter-label">{autoModeT("autoMode.meter.unverified")}</span>
          <span class="am-meter-val">
            {autoModeT("autoMode.meter.ratio", run.unverified, run.max_unverified)}
          </span>
        </div>
        <div class="am-meter-cell">
          <span class="am-meter-label">{autoModeT("autoMode.meter.sameError")}</span>
          <span class="am-meter-val">
            {autoModeT("autoMode.meter.ratio", run.same_error, run.max_same_error)}
          </span>
        </div>
        <div class="am-meter-cell">
          <span class="am-meter-label">{autoModeT("autoMode.meter.noProgress")}</span>
          <span class="am-meter-val">
            {autoModeT("autoMode.meter.ratio", run.no_progress, run.max_no_progress)}
          </span>
        </div>
      </div>
    </section>
  );
}

export function AutoModePanel({
  sessionId,
  models,
  defaultModel,
  onClose,
}: AutoModePanelProps) {
  const run = autoRun.value;
  const loading = autoLoading.value;
  const busy = autoMutating.value;
  const err = autoError.value;
  const modelOptions = normalizeModels(models);

  const [goal, setGoal] = useState("");
  const [doneWhen, setDoneWhen] = useState("");
  const [model, setModel] = useState(defaultModel ?? "");
  const [effort, setEffort] = useState<EffortLevel | "">("");
  const [thinking, setThinking] = useState<"default" | "on" | "off">("default");
  const [speed, setSpeed] = useState<SpeedTier | "">("");
  const [maxSteps, setMaxSteps] = useState(String(DEFAULT_AUTO_CAPS.max_steps));
  const [maxTokens, setMaxTokens] = useState(String(DEFAULT_AUTO_CAPS.max_tokens));
  const [maxActiveMin, setMaxActiveMin] = useState(
    String(DEFAULT_AUTO_CAPS.max_active_min),
  );
  const [maxSpendUsd, setMaxSpendUsd] = useState(
    DEFAULT_AUTO_CAPS.max_spend_usd != null
      ? String(DEFAULT_AUTO_CAPS.max_spend_usd)
      : "",
  );
  const [maxUnverified, setMaxUnverified] = useState(
    String(DEFAULT_AUTO_CAPS.max_unverified),
  );
  const [acceptNoSandbox, setAcceptNoSandbox] = useState(false);
  const [interruptCell, setInterruptCell] = useState(false);
  const [resumeSteps, setResumeSteps] = useState("");
  const [resumeSpend, setResumeSpend] = useState("");
  const [formError, setFormError] = useState<string | null>(null);
  const [showNewForm, setShowNewForm] = useState(false);

  useEffect(() => {
    void refreshAutoMode(sessionId);
  }, [sessionId]);

  const isActive = run !== null && ACTIVE_AUTO_STATES.has(run.state);
  const showStartForm = !isActive || showNewForm;

  const handleStart = async (ev: Event) => {
    ev.preventDefault();
    if (!goal.trim() || !doneWhen.trim()) {
      setFormError(autoModeT("autoMode.error.validation"));
      return;
    }
    setFormError(null);
    const caps = {
      max_steps: parsePositiveInt(maxSteps) ?? DEFAULT_AUTO_CAPS.max_steps,
      max_tokens: parsePositiveInt(maxTokens) ?? DEFAULT_AUTO_CAPS.max_tokens,
      max_active_min:
        parsePositiveInt(maxActiveMin) ?? DEFAULT_AUTO_CAPS.max_active_min,
      max_spend_usd: parsePositiveFloat(maxSpendUsd) ?? null,
      max_unverified:
        parseNonNegInt(maxUnverified) ?? DEFAULT_AUTO_CAPS.max_unverified,
    };
    const started = await startAutoRun(sessionId, {
      goal,
      done_when: doneWhen,
      caps,
      accept_no_sandbox: acceptNoSandbox,
      model: model.trim() ? model.trim() : null,
      effort: effort || null,
      thinking: thinking === "default" ? null : thinking === "on",
      speed: speed || null,
    });
    if (started) {
      setShowNewForm(false);
    }
  };

  const handleResume = async () => {
    if (!run) return;
    const caps: CapsPatch = {};
    const parsedSteps = parsePositiveInt(resumeSteps);
    if (parsedSteps !== undefined) caps.max_steps = parsedSteps;
    const parsedSpend = parsePositiveFloat(resumeSpend);
    if (parsedSpend !== undefined) caps.max_spend_usd = parsedSpend;
    await resumeAutoRun(run.id, Object.keys(caps).length ? caps : undefined);
  };

  return (
    <div class="am-panel" data-session-id={sessionId}>
      <header class="am-panel-head">
        <div>
          <h3 class="am-panel-title">{autoModeT("autoMode.title")}</h3>
          <p class="am-panel-sub">{autoModeT("autoMode.subtitle")}</p>
        </div>
        <div class="am-panel-head-actions">
          <button
            type="button"
            class="outline-btn small am-refresh-btn"
            disabled={loading || busy}
            onClick={() => void refreshAutoMode(sessionId)}
          >
            {autoModeT("autoMode.refresh")}
          </button>
          {onClose ? (
            <button
              type="button"
              class="outline-btn small am-close-btn"
              onClick={onClose}
            >
              {autoModeT("autoMode.close")}
            </button>
          ) : null}
        </div>
      </header>

      {err ? (
        <div
          class={`am-error-banner am-error-${err.kind}`}
          role="alert"
          data-error-kind={err.kind}
          data-error-code={err.code}
        >
          {formatAutoErrorMessage(err)}
        </div>
      ) : null}

      {formError ? (
        <div class="am-error-banner" role="alert">
          {formError}
        </div>
      ) : null}

      {loading && !run ? (
        <p class="am-loading">{autoModeT("autoMode.loading")}</p>
      ) : null}

      {run ? (
        <>
          <AutoRunSummary run={run} />
          <div class="am-run-controls">
            {(run.state === "running" || run.state === "waiting") && (
              <>
                <label class="am-checkbox">
                  <input
                    type="checkbox"
                    checked={interruptCell}
                    onChange={(e) =>
                      setInterruptCell((e.currentTarget as HTMLInputElement).checked)
                    }
                  />
                  <span>{autoModeT("autoMode.label.interruptCell")}</span>
                </label>
                <button
                  type="button"
                  class="outline-btn small am-pause-btn"
                  disabled={busy}
                  onClick={() => void pauseAutoRun(run.id, interruptCell)}
                >
                  {autoModeT("autoMode.action.pause")}
                </button>
                <button
                  type="button"
                  class="outline-btn small am-cancel-btn"
                  disabled={busy}
                  onClick={() => void cancelAutoRun(run.id)}
                >
                  {autoModeT("autoMode.action.cancel")}
                </button>
              </>
            )}
            {run.state === "paused" && (
              <>
                <div class="am-resume-caps">
                  <label class="am-field">
                    <span>{autoModeT("autoMode.label.maxSteps")}</span>
                    <input
                      type="number"
                      min={1}
                      max={100}
                      placeholder={String(run.max_steps)}
                      value={resumeSteps}
                      onInput={(e) =>
                        setResumeSteps((e.currentTarget as HTMLInputElement).value)
                      }
                    />
                  </label>
                  <label class="am-field">
                    <span>{autoModeT("autoMode.label.maxSpendUsd")}</span>
                    <input
                      type="number"
                      min={0.01}
                      step="0.5"
                      placeholder={
                        run.max_spend_uusd != null
                          ? formatUsd(run.max_spend_uusd)
                          : autoModeT("autoMode.placeholder.unlimited")
                      }
                      value={resumeSpend}
                      onInput={(e) =>
                        setResumeSpend((e.currentTarget as HTMLInputElement).value)
                      }
                    />
                  </label>
                </div>
                <button
                  type="button"
                  class="primary-btn small am-resume-btn"
                  disabled={busy}
                  onClick={() => void handleResume()}
                >
                  {autoModeT("autoMode.action.resume")}
                </button>
                <button
                  type="button"
                  class="outline-btn small am-cancel-btn"
                  disabled={busy}
                  onClick={() => void cancelAutoRun(run.id)}
                >
                  {autoModeT("autoMode.action.cancel")}
                </button>
              </>
            )}
            {(run.state === "done" || run.state === "cancelled") && !showNewForm && (
              <button
                type="button"
                class="outline-btn small am-new-btn"
                onClick={() => setShowNewForm(true)}
              >
                {autoModeT("autoMode.action.startNew")}
              </button>
            )}
          </div>
        </>
      ) : !loading ? (
        <p class="am-empty">{autoModeT("autoMode.empty")}</p>
      ) : null}

      {showStartForm ? (
        <form class="am-start-form" onSubmit={(e) => void handleStart(e)}>
          <label class="am-field am-field-wide">
            <span>{autoModeT("autoMode.label.goal")}</span>
            <textarea
              name="goal"
              rows={2}
              placeholder={autoModeT("autoMode.placeholder.goal")}
              value={goal}
              onInput={(e) => setGoal((e.currentTarget as HTMLTextAreaElement).value)}
            />
          </label>
          <label class="am-field am-field-wide">
            <span>{autoModeT("autoMode.label.doneWhen")}</span>
            <input
              name="done_when"
              type="text"
              placeholder={autoModeT("autoMode.placeholder.doneWhen")}
              value={doneWhen}
              onInput={(e) =>
                setDoneWhen((e.currentTarget as HTMLInputElement).value)
              }
            />
          </label>

          <div class="am-grid">
            <label class="am-field">
              <span>{autoModeT("autoMode.label.model")}</span>
              {modelOptions.length > 0 ? (
                <select
                  name="model"
                  value={model}
                  onChange={(e) =>
                    setModel((e.currentTarget as HTMLSelectElement).value)
                  }
                >
                  <option value="">{autoModeT("autoMode.placeholder.model")}</option>
                  {modelOptions.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              ) : (
                <input
                  name="model"
                  type="text"
                  placeholder={autoModeT("autoMode.placeholder.model")}
                  value={model}
                  onInput={(e) =>
                    setModel((e.currentTarget as HTMLInputElement).value)
                  }
                />
              )}
            </label>

            <label class="am-field">
              <span>{autoModeT("autoMode.label.effort")}</span>
              <select
                name="effort"
                value={effort}
                onChange={(e) =>
                  setEffort(
                    (e.currentTarget as HTMLSelectElement).value as EffortLevel | "",
                  )
                }
              >
                <option value="">{autoModeT("autoMode.option.default")}</option>
                {EFFORT_LEVELS.map((lvl) => (
                  <option key={lvl} value={lvl}>
                    {autoModeT(`autoMode.effort.${lvl}`)}
                  </option>
                ))}
              </select>
            </label>

            <label class="am-field">
              <span>{autoModeT("autoMode.label.thinking")}</span>
              <select
                name="thinking"
                value={thinking}
                onChange={(e) =>
                  setThinking(
                    (e.currentTarget as HTMLSelectElement).value as
                      | "default"
                      | "on"
                      | "off",
                  )
                }
              >
                <option value="default">{autoModeT("autoMode.option.default")}</option>
                <option value="on">{autoModeT("autoMode.option.thinkingOn")}</option>
                <option value="off">{autoModeT("autoMode.option.thinkingOff")}</option>
              </select>
            </label>

            <label class="am-field">
              <span>{autoModeT("autoMode.label.speed")}</span>
              <select
                name="speed"
                value={speed}
                onChange={(e) =>
                  setSpeed(
                    (e.currentTarget as HTMLSelectElement).value as SpeedTier | "",
                  )
                }
              >
                <option value="">{autoModeT("autoMode.option.default")}</option>
                {SPEED_TIERS.map((tier) => (
                  <option key={tier} value={tier}>
                    {autoModeT(`autoMode.speed.${tier}`)}
                  </option>
                ))}
              </select>
            </label>
          </div>

          <div class="am-grid">
            <label class="am-field">
              <span>{autoModeT("autoMode.label.maxSteps")}</span>
              <input
                name="max_steps"
                type="number"
                min={1}
                max={100}
                value={maxSteps}
                onInput={(e) =>
                  setMaxSteps((e.currentTarget as HTMLInputElement).value)
                }
              />
            </label>
            <label class="am-field">
              <span>{autoModeT("autoMode.label.maxTokens")}</span>
              <input
                name="max_tokens"
                type="number"
                min={1}
                value={maxTokens}
                onInput={(e) =>
                  setMaxTokens((e.currentTarget as HTMLInputElement).value)
                }
              />
            </label>
            <label class="am-field">
              <span>{autoModeT("autoMode.label.maxActiveMin")}</span>
              <input
                name="max_active_min"
                type="number"
                min={1}
                max={1440}
                value={maxActiveMin}
                onInput={(e) =>
                  setMaxActiveMin((e.currentTarget as HTMLInputElement).value)
                }
              />
            </label>
            <label class="am-field">
              <span>{autoModeT("autoMode.label.maxSpendUsd")}</span>
              <input
                name="max_spend_usd"
                type="number"
                min={0.01}
                step="0.5"
                placeholder={autoModeT("autoMode.placeholder.unlimited")}
                value={maxSpendUsd}
                onInput={(e) =>
                  setMaxSpendUsd((e.currentTarget as HTMLInputElement).value)
                }
              />
            </label>
            <label class="am-field">
              <span>{autoModeT("autoMode.label.maxUnverified")}</span>
              <input
                name="max_unverified"
                type="number"
                min={0}
                max={50}
                value={maxUnverified}
                onInput={(e) =>
                  setMaxUnverified((e.currentTarget as HTMLInputElement).value)
                }
              />
            </label>
          </div>

          <label class="am-checkbox">
            <input
              name="accept_no_sandbox"
              type="checkbox"
              checked={acceptNoSandbox}
              onChange={(e) =>
                setAcceptNoSandbox((e.currentTarget as HTMLInputElement).checked)
              }
            />
            <span>{autoModeT("autoMode.label.acceptNoSandbox")}</span>
          </label>

          <div class="am-form-actions">
            <button
              type="submit"
              class="primary-btn small am-start-btn"
              disabled={busy}
            >
              {busy
                ? autoModeT("autoMode.action.starting")
                : autoModeT("autoMode.action.start")}
            </button>
          </div>
        </form>
      ) : null}
    </div>
  );
}
