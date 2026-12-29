import { useEffect, useRef, useState } from "preact/hooks";
import { refreshCustTab } from "../customize/actions";
import { customizeRefresh } from "../customize/state";
import { loadModels, refreshKeyBanner } from "../customize/host";
import {
  osd,
  type ChatGPTPlanLoginStart,
  type ChatGPTPlanLoginStatus,
  type ChatGPTPlanStatus,
  type ModelResult,
  type SlotResponse,
} from "./api";
import { plainCopy } from "./plain-copy";
import { ProfileOptions, reviewerSelectionLabel, sameModel, SameModelNote, saveSlots, useSlots } from "./DualSlotBar";
import { Feedback, Section, useAction, useRead } from "./ui";

export function ModelSettings({ expert = true }: { expert?: boolean } = {}) {
  const slots = useSlots();
  const profiles = useRead(osd.models.profiles);
  const plan = useRead(osd.models.chatgptPlan);
  const [revocationUnconfirmed, setRevocationUnconfirmed] = useState(false);
  const [loginAttempt, setLoginAttempt] = useState<ChatGPTPlanLoginStart | null>(null);
  const [loginStatus, setLoginStatus] = useState<ChatGPTPlanLoginStatus | null>(null);
  const [callbackInput, setCallbackInput] = useState("");
  const [showManualPaste, setShowManualPaste] = useState(false);
  const [author, setAuthor] = useState<string>();
  const [reviewer, setReviewer] = useState<string>();
  const [prompt, setPrompt] = useState("");
  const save = useAction<SlotResponse>();
  const authAct = useAction<ChatGPTPlanStatus>();
  const startLoginAct = useAction<ChatGPTPlanLoginStart>();
  const cancelLoginAct = useAction<ChatGPTPlanLoginStatus>();
  const authBusy = authAct.busy || startLoginAct.busy || cancelLoginAct.busy;
  const authError = plan.error || authAct.error || startLoginAct.error || cancelLoginAct.error;
  const compare = useAction<{ results: ModelResult[] }>();
  const modelsRefresh = customizeRefresh.value.models ?? 0;
  const prevRefreshRef = useRef(modelsRefresh);
  useEffect(() => {
    if (prevRefreshRef.current !== modelsRefresh) {
      prevRefreshRef.current = modelsRefresh;
      profiles.reload();
      slots.reload();
    }
  }, [modelsRefresh]);

  const bound = slots.data?.slots;
  const authorId = author ?? bound?.author_profile_id ?? "";
  const reviewerId = reviewer ?? bound?.reviewer_profile_id ?? "";
  const configuredRows = [...(profiles.data?.profiles ?? [])];
  for (const row of [slots.data?.author, slots.data?.reviewer]) {
    if (row && !configuredRows.some((profile) => profile.id === row.id)) {
      configuredRows.push(row);
    }
  }
  const authorProfile = configuredRows.find((row) => row.id === authorId);
  const reviewerProfile = configuredRows.find((row) => row.id === reviewerId);
  // Informative reviewer resolution from the backend: which profile actually
  // runs L2 and whether it was explicit, automatic, or absent.
  const effectiveReviewerId = slots.data?.effective_reviewer_profile_id ?? "";
  const boundReviewer = slots.data?.reviewer ?? undefined;
  const effectiveReviewer = effectiveReviewerId
    ? configuredRows.find((row) => row.id === effectiveReviewerId)
    : boundReviewer;
  const selectionLabel = reviewerSelectionLabel(slots.data?.reviewer_selection);
  const sameModelBinding = sameModel(authorProfile, reviewerProfile, bound?.review_mode);
  const reviewerStatus = (() => {
    if (!slots.data) return null;
    if (bound?.review_mode === "off") {
      return plainCopy("osd.model.reviewOff");
    }
    if (effectiveReviewerId || boundReviewer) {
      const name = effectiveReviewer?.model ?? effectiveReviewerId;
      return plainCopy("osd.model.reviewerActive", name, selectionLabel || plainCopy("osd.model.bound"));
    }
    return plainCopy("osd.model.reviewerNone");
  })();

  const refreshAllModels = async () => {
    plan.reload();
    profiles.reload();
    slots.reload();
    await loadModels();
    await refreshKeyBanner();
    refreshCustTab("models");
  };
  const planState = plan.data?.state;
  const needsAuthorization = planState === "login_required" || planState === "reauthorization_required";
  const legacyBinding = configuredRows.some((row) => row.availability_reason === "reauthorization_required");
  const isLoopbackOrigin = (() => {
    if (typeof window === "undefined") return true;
    const host = window.location.hostname.toLowerCase();
    return host === "127.0.0.1" || host === "localhost" || host === "::1" || host === "[::1]";
  })();

  useEffect(() => {
    if (
      !loginAttempt ||
      (loginStatus?.state !== "pending" && loginStatus?.state !== "completing") ||
      loginAttempt.mode !== "loopback"
    ) {
      return;
    }
    const controller = new AbortController();
    let cancelled = false;
    const poll = async () => {
      try {
        const next = await osd.models.chatGPTPlanLoginStatus(controller.signal);
        if (cancelled) return;
        setLoginStatus(next);
        if (next.state === "completed") {
          setLoginAttempt(null);
          setLoginStatus(null);
          setCallbackInput("");
          setShowManualPaste(false);
          await refreshAllModels();
        }
      } catch {
        // Transient poll error; next interval retries until timeout/cancel.
      }
    };
    const timer = window.setInterval(() => void poll(), 1500);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
      controller.abort();
    };
  }, [loginAttempt?.attempt_id, loginStatus?.state]);

  const startWebSignIn = async (modeOverride?: "loopback" | "manual") => {
    const mode = modeOverride ?? (isLoopbackOrigin ? "loopback" : "manual");
    const started = await startLoginAct.run(() =>
      osd.models.startChatGPTPlanLogin({
        mode,
        reconsent: planState === "reauthorization_required",
      }),
    );
    if (!started) return;
    setRevocationUnconfirmed(false);
    setLoginAttempt(started);
    setLoginStatus({
      active: true,
      attempt_id: started.attempt_id,
      mode: started.mode,
      state: "pending",
      error: null,
    });
    setCallbackInput("");
    setShowManualPaste(started.mode === "manual");
    const targetUrl =
      started.mode === "loopback" ? started.start_url || started.authorization_url : started.authorization_url;
    if (targetUrl && typeof window !== "undefined") {
      window.open(targetUrl, "_blank", "noopener,noreferrer");
    }
  };

  const cancelWebSignIn = async () => {
    await cancelLoginAct.run(osd.models.cancelChatGPTPlanLogin);
    setLoginAttempt(null);
    setLoginStatus(null);
    setCallbackInput("");
    setShowManualPaste(false);
  };

  return (
    <>
      <Section id="osd-chatgpt-plan" title="Continue with ChatGPT">
        {planState === "ready" && (
          <p class="cust-sub">
            {plan.data?.models.length
              ? plainCopy("osd.model.planReadyModels")
              : plainCopy("osd.model.planReadyNone")}
          </p>
        )}
        {needsAuthorization && (
          <div class="cust-sub">
            <p>{legacyBinding || planState === "reauthorization_required"
              ? plainCopy("osd.model.reauth")
              : plainCopy("osd.model.loginFirst")}</p>
            {loginAttempt && loginStatus?.state === "pending" && (
              <div class="osd-card" style={{ margin: "10px 0", padding: "10px 12px" }}>
                <p>
                  {loginAttempt.mode === "manual" || showManualPaste
                    ? plainCopy("osd.model.signingInManual")
                    : plainCopy("osd.model.signingInLoopback")}
                </p>
                <div class="osd-actions" style={{ marginTop: "8px" }}>
                  <button
                    type="button"
                    class="outline-btn small"
                    disabled={authBusy}
                    onClick={() => {
                      const target =
                        loginAttempt.mode === "loopback" && !showManualPaste
                          ? loginAttempt.start_url || loginAttempt.authorization_url
                          : loginAttempt.authorization_url;
                      if (target && typeof window !== "undefined") {
                        window.open(target, "_blank", "noopener,noreferrer");
                      }
                    }}
                  >
                    {plainCopy("osd.model.reopenSignIn")}
                  </button>
                  {loginAttempt.mode === "loopback" && !showManualPaste && (
                    <button
                      type="button"
                      class="outline-btn small"
                      disabled={authBusy}
                      onClick={() => setShowManualPaste(true)}
                    >
                      {plainCopy("osd.model.manualFallbackToggle")}
                    </button>
                  )}
                  <button
                    type="button"
                    class="outline-btn small"
                    disabled={authBusy}
                    onClick={() => void cancelWebSignIn()}
                  >
                    {plainCopy("osd.model.cancelSignIn")}
                  </button>
                </div>
                {(loginAttempt.mode === "manual" || showManualPaste) && (
                  <form
                    style={{ marginTop: "10px" }}
                    onSubmit={async (event) => {
                      event.preventDefault();
                      const pasted = callbackInput.trim();
                      if (!pasted) return;
                      const next = await authAct.run(() =>
                        osd.models.completeChatGPTPlanLogin(loginAttempt.attempt_id, pasted),
                      );
                      if (next) {
                        setLoginAttempt(null);
                        setLoginStatus(null);
                        setCallbackInput("");
                        setShowManualPaste(false);
                        await refreshAllModels();
                      }
                    }}
                  >
                    <label>
                      {plainCopy("osd.model.manualCallbackLabel")}
                      <input
                        type="url"
                        value={callbackInput}
                        placeholder={plainCopy("osd.model.manualCallbackPh")}
                        onInput={(event) => setCallbackInput(event.currentTarget.value)}
                        required
                      />
                    </label>
                    <div class="osd-actions" style={{ marginTop: "8px" }}>
                      <button
                        type="submit"
                        class="osd-primary"
                        disabled={authBusy || !callbackInput.trim()}
                      >
                        {plainCopy("osd.model.completeSignIn")}
                      </button>
                    </div>
                  </form>
                )}
              </div>
            )}
            {loginStatus && (loginStatus.state === "failed" || loginStatus.state === "expired") && loginStatus.error && (
              <p class="osd-muted" role="alert">{loginStatus.error}</p>
            )}
            <details style={{ marginTop: "8px" }}>
              <summary style={{ cursor: "pointer" }}>{plainCopy("osd.model.terminalFallback")}</summary>
              <div style={{ marginTop: "6px" }}>
                <p>{plainCopy("osd.model.loginRun")}</p>
                <p><code>openscidesk chatgpt-plan login</code></p>
                <p class="osd-muted">
                  {plainCopy("osd.model.manualTunnel")} <code>openscidesk chatgpt-plan login --manual</code> {plainCopy("osd.model.manualPaste")}
                </p>
                <p>{plainCopy("osd.model.manualDataDir1")} <code>--data-dir</code> {plainCopy("osd.model.manualDataDir2")} <code>--reconsent</code> {plainCopy("osd.model.manualReconsent")}</p>
              </div>
            </details>
          </div>
        )}
        {planState === "team_disabled" && <p class="cust-sub">{plainCopy("osd.model.teamDisabled")}</p>}
        {planState === "unsupported_installation" && <p class="cust-sub">{plainCopy("osd.model.unsupported")}</p>}
        {planState === "dependency_missing" && <p class="cust-sub">{plainCopy("osd.model.dependencyMissing")}</p>}
        {planState === "authorization_unavailable" && <p class="cust-sub">{plainCopy("osd.model.authUnavailable")}</p>}
        {planState === "catalog_unavailable" && <p class="cust-sub">{plainCopy("osd.model.catalogUnavailable")}</p>}
        {planState && planState !== "team_disabled" && (
          <div class="osd-actions">
            {needsAuthorization && (!loginAttempt || loginStatus?.state !== "pending") && (
              <button
                type="button"
                class="osd-primary"
                onClick={() => void startWebSignIn()}
                disabled={plan.busy || authBusy}
              >
                {planState === "reauthorization_required" || legacyBinding
                  ? plainCopy("osd.model.reauthButton")
                  : plainCopy("osd.model.signInButton")}
              </button>
            )}
            <button type="button" class="outline-btn small" onClick={() => void refreshAllModels()} disabled={plan.busy || authBusy}>
              {plainCopy("osd.model.refreshAuth")}
            </button>
            {(planState === "ready" || planState === "catalog_unavailable") && (
              <button
                type="button"
                class="outline-btn small"
                disabled={authBusy}
                onClick={async () => {
                  const next = await authAct.run(osd.models.disconnectChatGPTPlan);
                  if (next) {
                    setRevocationUnconfirmed(next.revocation_confirmed === false);
                    await refreshAllModels();
                  }
                }}
              >
                {plainCopy("osd.model.disconnect")}
              </button>
            )}
          </div>
        )}
        {revocationUnconfirmed && <p class="cust-sub">{plainCopy("osd.model.revokedLocal")}</p>}
        <Feedback busy={plan.busy || authBusy} error={authError} retry={plan.error ? plan.reload : undefined} />
      </Section>

      <Section id="osd-model-slots" title={plainCopy("osd.model.slotsSection")}>
        <div class="osd-columns">
          <label>
            {plainCopy("osd.model.authorLabel")}
            <select
              value={authorId}
              onChange={(event) => setAuthor(event.currentTarget.value)}
              disabled={save.busy}
            >
              <ProfileOptions profiles={configuredRows} />
              {authorId && !authorProfile && <option value={authorId} disabled>{authorId}</option>}
            </select>
          </label>
          <label>
            {plainCopy("osd.model.reviewerLabel")}
            <select
              value={reviewerId}
              onChange={(event) => setReviewer(event.currentTarget.value)}
              disabled={save.busy}
            >
              <ProfileOptions profiles={configuredRows} reviewer />
              {reviewerId && !reviewerProfile && <option value={reviewerId} disabled>{reviewerId}</option>}
            </select>
          </label>
        </div>
        {!configuredRows.length ? (
          <p class="osd-muted">{plainCopy("osd.model.noProfiles")}</p>
        ) : null}
        <p class="cust-sub">
          {plainCopy("osd.model.autoExplain")}
        </p>
        {reviewerStatus && <p class="osd-muted" role="status">{reviewerStatus}</p>}
        {slots.data?.plan_only && (
          <p class="osd-muted" role="note">
            {plainCopy("osd.model.planOnlyQuotaNote", String(slots.data.effective_max_repair_rounds ?? 2))}
          </p>
        )}
        {sameModelBinding && <SameModelNote />}
        <Feedback
          busy={slots.busy || profiles.busy || save.busy}
          error={save.error || slots.error || profiles.error}
          retry={
            slots.error || profiles.error
              ? () => {
                  slots.reload();
                  profiles.reload();
                }
              : undefined
          }
        />
        <div class="osd-actions">
          <button
            type="button"
            class="osd-primary"
            disabled={save.busy || !authorProfile || Boolean(reviewerId && !reviewerProfile) || !bound}
            onClick={async () => {
              if (
                await save.run(() =>
                  saveSlots({ author_profile_id: authorId, reviewer_profile_id: reviewerId }),
                )
              ) {
                setAuthor(undefined);
                setReviewer(undefined);
                await loadModels();
                refreshCustTab("models");
              }
            }}
          >
            {plainCopy("osd.model.saveBinding")}
          </button>
          {save.data && !save.error && <span role="status">{plainCopy("osd.model.bindingSaved")}</span>}
        </div>
      </Section>

      {expert ? (
        <details id="osd-model-compare" class="osd-section">
          <summary style={{ cursor: "pointer", fontWeight: 600 }}>{plainCopy("osd.model.compareTitle")}</summary>
          <form
            style={{ marginTop: "10px" }}
            onSubmit={(event) => {
              event.preventDefault();
              void compare.run(() => osd.models.compare([authorId, reviewerId], prompt.trim()));
            }}
          >
            <label>
              {plainCopy("osd.model.comparePrompt")}
              <textarea
                rows={2}
                value={prompt}
                onInput={(event) => setPrompt(event.currentTarget.value)}
                required
              />
            </label>
            <button disabled={compare.busy || !authorId || !reviewerId}>{plainCopy("osd.model.compareRun")}</button>
          </form>
          <Feedback busy={compare.busy} error={compare.error} />
          <div class="osd-columns">
            {compare.data?.results?.map((row, index) => (
              <article class="osd-card" key={row.profile_id ?? index}>
                <h4>{row.model ?? row.profile_id}</h4>
                {row.latency_ms != null && <span class="osd-badge">{row.latency_ms} ms</span>}
                <p class="osd-preline">{row.ok ? row.text ?? row.output : row.error}</p>
              </article>
            ))}
          </div>
        </details>
      ) : null}
    </>
  );
}
