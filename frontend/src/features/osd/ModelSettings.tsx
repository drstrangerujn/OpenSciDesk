import { useEffect, useMemo, useRef, useState } from "preact/hooks";
import { invalidateBootCaches } from "../../api/session";
import { LANG } from "../../i18n/runtime";
import { refreshCustTab } from "../customize/actions";
import { customizeRefresh } from "../customize/state";
import { loadModels, refreshKeyBanner } from "../customize/host";
import {
  buildSlotResponse,
  isPlanConnected,
  osd,
  type ChatGPTPlanLoginStart,
  type ChatGPTPlanLoginStatus,
  type ChatGPTPlanModel,
  type ChatGPTPlanStatus,
  type EffortLevel,
  type ModelProfile,
  type ModelResult,
  type ProviderKind,
  type ProviderPreset,
  type SlotResponse,
  type SpeedTier,
  type V2ProbeResponse,
} from "./api";
import { plainCopy } from "./plain-copy";
import {
  EFFORT_LEVEL_OPTIONS,
  ProfileOptions,
  reviewerSelectionLabel,
  sameModel,
  SameModelNote,
  saveSlots,
  slotsRevision,
  SPEED_TIER_OPTIONS,
  syncLlmOptionSignals,
} from "./DualSlotBar";
import { Feedback, Section, useAction, useRead } from "./ui";

function redactSecret(message: string, secret: string): string {
  if (!secret || secret.length < 4) return message;
  return message.split(secret).join("[REDACTED]");
}

function modelReasoningLevels(model: ChatGPTPlanModel): string[] {
  if (model.supported_reasoning_levels?.length) return model.supported_reasoning_levels;
  if (model.effort_levels?.length) return model.effort_levels;
  return [];
}

function modelServiceTiers(model: ChatGPTPlanModel): string[] {
  if (model.service_tiers?.length) return model.service_tiers;
  if (model.supports_speed) return ["standard", "priority"];
  return [];
}

export function ModelSettings({ expert = true }: { expert?: boolean } = {}) {
  const isEn = LANG === "en";
  const providersRead = useRead(osd.providers.list, slotsRevision.value);
  const credentialsRead = useRead(osd.credentials.list);
  const settingsRead = useRead(osd.settings.get, slotsRevision.value);
  const slotsData = useMemo(
    () =>
      providersRead.data && settingsRead.data
        ? buildSlotResponse(providersRead.data, settingsRead.data.settings ?? {})
        : undefined,
    [providersRead.data, settingsRead.data],
  );
  useEffect(() => {
    if (slotsData?.slots) syncLlmOptionSignals(slotsData);
  }, [slotsData]);
  const slots = {
    data: slotsData,
    busy: providersRead.busy || settingsRead.busy,
    error: providersRead.error || settingsRead.error,
  };
  const [planRefreshKey, setPlanRefreshKey] = useState(0);
  const plan = useRead(
    (signal) => osd.models.chatgptPlan(signal, planRefreshKey > 0),
    planRefreshKey,
  );
  const [revocationUnconfirmed, setRevocationUnconfirmed] = useState(false);
  const [loginAttempt, setLoginAttempt] = useState<ChatGPTPlanLoginStart | null>(null);
  const [loginStatus, setLoginStatus] = useState<ChatGPTPlanLoginStatus | null>(null);
  const [callbackInput, setCallbackInput] = useState("");
  const [showManualPaste, setShowManualPaste] = useState(false);

  // Author, Reviewer, Effort, Thinking & Speed drafts.
  const [author, setAuthor] = useState<string>();
  const [reviewer, setReviewer] = useState<string>();
  const [effortDraft, setEffortDraft] = useState<EffortLevel | "" | undefined>();
  const [thinkingDraft, setThinkingDraft] = useState<boolean | undefined>();
  const [speedDraft, setSpeedDraft] = useState<SpeedTier | undefined>();

  // V2 API Provider + Live Model Discovery + Write-Only Credential form state.
  // Secret input lives ONLY in an uncontrolled DOM ref and is cleared immediately after PUT or probe.
  const apiKeyRef = useRef<HTMLInputElement>(null);
  const [provName, setProvName] = useState("");
  const [provKind, setProvKind] = useState<ProviderKind>("openai_chat");
  const [provBaseUrl, setProvBaseUrl] = useState("");
  const [provCredName, setProvCredName] = useState("");
  const [provSelectedModels, setProvSelectedModels] = useState<string[]>([]);
  const [provManualModel, setProvManualModel] = useState("");
  const [probeResult, setProbeResult] = useState<V2ProbeResponse | null>(null);
  const [probeBusy, setProbeBusy] = useState(false);
  const [probeError, setProbeError] = useState("");
  const [credStatus, setCredStatus] = useState("");
  const [credBusy, setCredBusy] = useState(false);
  const [credError, setCredError] = useState("");
  const [providerSaveBusy, setProviderSaveBusy] = useState(false);
  const [providerSaveStatus, setProviderSaveStatus] = useState("");
  const [providerSaveError, setProviderSaveError] = useState("");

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
      providersRead.reload();
      credentialsRead.reload();
      settingsRead.reload();
    }
  }, [modelsRefresh]);

  const bound = slots.data?.slots;
  const authorId = author ?? bound?.author_profile_id ?? "";
  const reviewerId = reviewer ?? bound?.reviewer_profile_id ?? "";
  const currentEffort: EffortLevel | "" = effortDraft !== undefined ? effortDraft : (bound?.effort ?? "");
  const currentThinking: boolean = thinkingDraft !== undefined ? thinkingDraft : Boolean(bound?.thinking);
  const currentSpeed: SpeedTier = speedDraft !== undefined ? speedDraft : (bound?.speed ?? "standard");

  const effortLevels = providersRead.data?.effort_levels?.length
    ? providersRead.data.effort_levels
    : EFFORT_LEVEL_OPTIONS;
  const speedTiers = providersRead.data?.speed_tiers?.length
    ? providersRead.data.speed_tiers
    : SPEED_TIER_OPTIONS;

  // Build unified model profile options from /v2/providers + live ChatGPT-Plan catalog.
  const configuredRows: ModelProfile[] = [];
  const seenProfileIds = new Set<string>();
  const pushProfile = (profile: ModelProfile) => {
    if (!profile.id || seenProfileIds.has(profile.id)) return;
    seenProfileIds.add(profile.id);
    configuredRows.push(profile);
  };
  const presets = providersRead.data?.presets ?? [];
  const presetsById = new Map(presets.map((p) => [p.id, p]));
  for (const prov of providersRead.data?.providers ?? []) {
    const preset = presetsById.get(prov.name);
    const isPlan = prov.kind === "chatgpt_plan";
    const available = isPlan
      ? isPlanConnected(plan.data) || prov.has_credential
      : prov.has_credential || prov.is_local;
    const modelIds = prov.models?.length
      ? prov.models
      : [preset?.default_model, preset?.reviewer_model].filter((m): m is string => Boolean(m));
    for (const modelId of modelIds) {
      const id = modelId.includes("/") ? modelId : `${prov.name}/${modelId}`;
      pushProfile({
        id,
        provider: prov.name,
        model: modelId,
        base_url: prov.base_url,
        available,
        availability_reason: isPlan && !available ? "reauthorization_required" : undefined,
        display_name: modelId,
      });
    }
  }
  for (const pm of plan.data?.models ?? []) {
    pushProfile({
      id: `chatgpt_plan/${pm.slug}`,
      provider: "chatgpt_plan",
      model: pm.slug,
      available: isPlanConnected(plan.data),
      display_name: pm.display_name || pm.slug,
    });
  }
  for (const row of [slots.data?.author, slots.data?.reviewer]) {
    if (row) pushProfile(row);
  }

  const authorProfile = configuredRows.find((row) => row.id === authorId);
  const reviewerProfile = configuredRows.find((row) => row.id === reviewerId);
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

  const refreshAllModels = async (forcePlanRefresh = false) => {
    if (forcePlanRefresh) {
      setPlanRefreshKey((n) => n + 1);
    } else {
      plan.reload();
    }
    providersRead.reload();
    credentialsRead.reload();
    settingsRead.reload();
    await loadModels();
    await refreshKeyBanner();
    refreshCustTab("models");
  };

  const planConnected = isPlanConnected(plan.data);
  const planState = plan.data?.state;
  const needsAuthorization =
    !planConnected && (planState === "login_required" || planState === "reauthorization_required");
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
          invalidateBootCaches("/v2/auth/chatgpt-plan");
          await refreshAllModels(true);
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

  const applyPreset = (preset: ProviderPreset) => {
    setProvName(preset.id);
    setProvKind(preset.kind);
    setProvBaseUrl(preset.base_url);
    setProvCredName(preset.default_credential_name ?? "");
    setProvManualModel(preset.default_model || "");
    setProvSelectedModels(
      [preset.default_model, preset.reviewer_model].filter((m, idx, arr) => Boolean(m) && arr.indexOf(m) === idx),
    );
    setProbeResult(null);
    setProbeError("");
    setCredStatus("");
    setCredError("");
    setProviderSaveStatus("");
    setProviderSaveError("");
  };

  const saveCredential = async () => {
    const name = (provCredName.trim() || (provName.trim() ? `${provName.trim()}_api_key` : "")).trim();
    const rawKey = apiKeyRef.current?.value.trim() ?? "";
    if (!name) {
      setCredError(isEn ? "Enter a credential name first." : "请先填写密钥名称。");
      return;
    }
    if (!rawKey) {
      setCredError(isEn ? "Enter an API key to save." : "请输入要保存的 API Key。");
      return;
    }
    // Clear secret input immediately once read for PUT /v2/credentials/{name}.
    if (apiKeyRef.current) apiKeyRef.current.value = "";
    setCredBusy(true);
    setCredError("");
    setCredStatus("");
    try {
      await osd.credentials.put(name, rawKey);
      // Clear secret input immediately after PUT /v2/credentials/{name}.
      if (apiKeyRef.current) apiKeyRef.current.value = "";
      setProvCredName(name);
      setCredStatus(isEn ? `Saved credential "${name}".` : `已安全保存密钥「${name}」。`);
      credentialsRead.reload();
      providersRead.reload();
    } catch (err) {
      if (apiKeyRef.current) apiKeyRef.current.value = "";
      const rawMsg = err instanceof Error ? err.message : String(err);
      setCredError(redactSecret(rawMsg, rawKey));
    } finally {
      if (apiKeyRef.current) apiKeyRef.current.value = "";
      setCredBusy(false);
    }
  };

  const deleteCredential = async (name: string) => {
    setCredBusy(true);
    setCredError("");
    setCredStatus("");
    try {
      await osd.credentials.delete(name);
      setCredStatus(isEn ? `Deleted credential "${name}".` : `已删除密钥「${name}」。`);
      credentialsRead.reload();
      providersRead.reload();
    } catch (err) {
      setCredError(err instanceof Error ? err.message : String(err));
    } finally {
      setCredBusy(false);
    }
  };

  const runLiveProbe = async () => {
    const rawKey = apiKeyRef.current?.value.trim() ?? "";
    // Clear secret input immediately once read for transient probe — never persisted!
    if (apiKeyRef.current) apiKeyRef.current.value = "";
    setProbeBusy(true);
    setProbeError("");
    setProbeResult(null);
    try {
      const res = await osd.providers.probe({
        provider: provName.trim() || undefined,
        kind: provKind,
        base_url: provBaseUrl.trim() || undefined,
        credential_name: !rawKey && provCredName.trim() ? provCredName.trim() : undefined,
        api_key: rawKey || undefined,
      });
      setProbeResult(res);
      if (res.ok) {
        const discovered = res.model_ids?.length
          ? res.model_ids
          : (res.models ?? []).map((m) => m.id).filter(Boolean);
        if (discovered.length) {
          setProvSelectedModels(discovered.slice(0, 20));
          if (!provManualModel.trim()) setProvManualModel(discovered[0] ?? "");
        }
      } else {
        setProbeError(redactSecret(res.error || (isEn ? "Probe failed" : "连接测试失败"), rawKey));
      }
    } catch (err) {
      const rawMsg = err instanceof Error ? err.message : String(err);
      setProbeError(redactSecret(rawMsg, rawKey));
    } finally {
      if (apiKeyRef.current) apiKeyRef.current.value = "";
      setProbeBusy(false);
    }
  };

  const saveProviderConfig = async () => {
    const name = provName.trim();
    const baseUrl = provBaseUrl.trim();
    if (!name) {
      setProviderSaveError(isEn ? "Enter a provider name." : "请填写提供商名称。");
      return;
    }
    if (!baseUrl) {
      setProviderSaveError(isEn ? "Enter a base URL." : "请填写接口 Base URL。");
      return;
    }
    setProviderSaveBusy(true);
    setProviderSaveError("");
    setProviderSaveStatus("");
    try {
      // If user typed a key directly and clicked Save Provider, store it via /v2/credentials first and clear input immediately.
      let credName = provCredName.trim() || null;
      const rawKey = apiKeyRef.current?.value.trim() ?? "";
      if (apiKeyRef.current) apiKeyRef.current.value = "";
      if (rawKey) {
        const targetCred = credName || `${name}_api_key`;
        try {
          await osd.credentials.put(targetCred, rawKey);
          credName = targetCred;
          setProvCredName(targetCred);
        } finally {
          if (apiKeyRef.current) apiKeyRef.current.value = "";
        }
      }
      const modelsList = Array.from(
        new Set(
          [...provSelectedModels, ...(provManualModel.trim() ? [provManualModel.trim()] : [])]
            .map((m) => m.trim())
            .filter(Boolean),
        ),
      );
      const existingProviders =
        settingsRead.data?.settings?.providers &&
        typeof settingsRead.data.settings.providers === "object" &&
        !Array.isArray(settingsRead.data.settings.providers)
          ? (settingsRead.data.settings.providers as Record<string, unknown>)
          : {};
      // NEVER include api_key in /v2/settings — only credential_name reference.
      const nextProviders = {
        ...existingProviders,
        [name]: {
          kind: provKind,
          base_url: baseUrl,
          credential_name: provKind === "chatgpt_plan" ? null : credName,
          models: modelsList,
        },
      };
      await osd.settings.patch({ providers: nextProviders });
      setProviderSaveStatus(
        isEn
          ? `Saved provider "${name}" (${modelsList.length} models).`
          : `已保存提供商「${name}」（${modelsList.length} 个模型）。`,
      );
      await refreshAllModels();
    } catch (err) {
      setProviderSaveError(err instanceof Error ? err.message : String(err));
    } finally {
      if (apiKeyRef.current) apiKeyRef.current.value = "";
      setProviderSaveBusy(false);
    }
  };

  const quickUseModel = async (role: "author" | "reviewer", modelId: string) => {
    const patch =
      role === "author"
        ? { author_profile_id: modelId }
        : { reviewer_profile_id: modelId };
    if (await save.run(() => saveSlots(patch))) {
      if (role === "author") setAuthor(undefined);
      else setReviewer(undefined);
      await loadModels();
      refreshCustTab("models");
    }
  };

  const storedCredentials = credentialsRead.data?.names ?? [];

  return (
    <>
      <Section id="osd-chatgpt-plan" title="Continue with ChatGPT">
        {planConnected && (
          <div class="cust-sub">
            <p>
              {plan.data?.models?.length
                ? plainCopy("osd.model.planReadyModels")
                : plainCopy("osd.model.planReadyNone")}
              {plan.data?.account_id ? ` (${plan.data.account_id})` : ""}
            </p>
            {plan.data?.models?.length ? (
              <ul class="osd-list" data-chatgpt-plan-catalog="true" style={{ marginTop: "8px" }}>
                {plan.data.models.map((pm) => {
                  const reasoning = modelReasoningLevels(pm);
                  const tiers = modelServiceTiers(pm);
                  const qualified = `chatgpt_plan/${pm.slug}`;
                  return (
                    <li key={pm.slug} class="osd-row-between">
                      <div>
                        <strong>{pm.display_name || pm.slug}</strong>{" "}
                        <code>{pm.slug}</code>
                        {reasoning.length > 0 && (
                          <span class="osd-badge" style={{ marginLeft: "6px" }}>
                            {isEn ? "Effort" : "推理"}: {reasoning.join("/")}
                            {pm.default_reasoning_level ? ` (${pm.default_reasoning_level})` : ""}
                          </span>
                        )}
                        {tiers.length > 0 && (
                          <span class="osd-badge" style={{ marginLeft: "6px" }}>
                            {isEn ? "Tiers" : "档位"}: {tiers.join("/")}
                          </span>
                        )}
                      </div>
                      <div class="osd-actions">
                        <button
                          type="button"
                          class="outline-btn small"
                          disabled={save.busy}
                          onClick={() => void quickUseModel("author", qualified)}
                        >
                          {isEn ? "Use as Author" : "设为主模型"}
                        </button>
                        <button
                          type="button"
                          class="outline-btn small"
                          disabled={save.busy}
                          onClick={() => void quickUseModel("reviewer", qualified)}
                        >
                          {isEn ? "Use as Reviewer" : "设为审阅模型"}
                        </button>
                      </div>
                    </li>
                  );
                })}
              </ul>
            ) : null}
          </div>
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
                        await refreshAllModels(true);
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
            <button type="button" class="outline-btn small" onClick={() => void refreshAllModels(true)} disabled={plan.busy || authBusy}>
              {plainCopy("osd.model.refreshAuth")}
            </button>
            {(planConnected || planState === "catalog_unavailable") && (
              <button
                type="button"
                class="outline-btn small"
                disabled={authBusy}
                onClick={async () => {
                  const next = await authAct.run(() => osd.models.disconnectChatGPTPlan());
                  if (next) {
                    setRevocationUnconfirmed(next.revocation_confirmed === false);
                    await refreshAllModels(true);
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
              {authorId && !authorProfile && <option value={authorId}>{authorId}</option>}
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
              {reviewerId && !reviewerProfile && <option value={reviewerId}>{reviewerId}</option>}
            </select>
          </label>
        </div>

        <div class="osd-columns" style={{ marginTop: "10px" }}>
          <label>
            {isEn ? "Reasoning Effort" : "推理强度 (Effort)"}
            <select
              aria-label={isEn ? "Reasoning Effort" : "推理强度"}
              value={currentEffort}
              disabled={save.busy}
              onChange={(event) => setEffortDraft((event.currentTarget.value || "") as EffortLevel | "")}
            >
              <option value="">{isEn ? "Provider default" : "模型默认"}</option>
              {effortLevels.map((lvl) => (
                <option key={lvl} value={lvl}>{lvl}</option>
              ))}
            </select>
          </label>
          <label>
            {isEn ? "Speed Tier" : "响应速度档位 (Speed)"}
            <select
              aria-label={isEn ? "Speed Tier" : "响应速度档位"}
              value={currentSpeed}
              disabled={save.busy}
              onChange={(event) => setSpeedDraft(event.currentTarget.value as SpeedTier)}
            >
              {speedTiers.map((tier) => (
                <option key={tier} value={tier}>{tier}</option>
              ))}
            </select>
          </label>
          <label class="osd-check" style={{ alignSelf: "end" }}>
            <input
              type="checkbox"
              checked={currentThinking}
              disabled={save.busy}
              onChange={(event) => setThinkingDraft(event.currentTarget.checked)}
            />
            <span>{isEn ? "Enable Extended Thinking" : "开启深度思考 (Thinking)"}</span>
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
          busy={slots.busy || save.busy}
          error={save.error || providersRead.error || settingsRead.error}
          retry={
            providersRead.error || settingsRead.error
              ? () => {
                  providersRead.reload();
                  settingsRead.reload();
                }
              : undefined
          }
        />
        <div class="osd-actions">
          <button
            type="button"
            class="osd-primary"
            disabled={save.busy || settingsRead.busy || Boolean(settingsRead.error) || !bound || Boolean(reviewerId && !reviewerProfile)}
            onClick={async () => {
              if (
                await save.run(() =>
                  saveSlots({
                    author_profile_id: authorId,
                    reviewer_profile_id: reviewerId,
                    effort: currentEffort || null,
                    thinking: currentThinking,
                    speed: currentSpeed,
                  }),
                )
              ) {
                setAuthor(undefined);
                setReviewer(undefined);
                setEffortDraft(undefined);
                setThinkingDraft(undefined);
                setSpeedDraft(undefined);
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

      <Section
        id="osd-v2-providers"
        title={isEn ? "API Providers, Credentials & Live Model Probe" : "API 提供商、密钥管理与实时模型探测"}
      >
        {presets.length > 0 && (
          <div style={{ marginBottom: "10px" }}>
            <div class="osd-muted" style={{ marginBottom: "6px" }}>
              {isEn ? "Built-in presets (click to fill):" : "内置服务预设（点击快速填充）："}
            </div>
            <div class="osd-actions">
              {presets
                .filter((p) => p.kind !== "chatgpt_plan")
                .map((preset) => (
                  <button
                    key={preset.id}
                    type="button"
                    class="outline-btn small"
                    onClick={() => applyPreset(preset)}
                  >
                    {preset.label}
                  </button>
                ))}
            </div>
          </div>
        )}

        {(providersRead.data?.providers ?? []).length > 0 && (
          <div style={{ marginBottom: "12px" }}>
            <strong style={{ display: "block", marginBottom: "6px" }}>
              {isEn ? "Configured providers" : "已配置提供商"}
            </strong>
            <ul class="osd-list">
              {(providersRead.data?.providers ?? []).map((prov) => (
                <li key={prov.name} class="osd-row-between">
                  <div>
                    <strong>{prov.name}</strong>{" "}
                    <span class="osd-badge">{prov.kind}</span>{" "}
                    <span class="osd-muted">{prov.base_url}</span>{" "}
                    <span class="osd-badge">
                      {prov.has_credential
                        ? (prov.credential_name
                          ? (isEn ? `Key: ${prov.credential_name}` : `密钥：${prov.credential_name}`)
                          : (isEn ? "Authenticated" : "已认证"))
                        : prov.is_local
                          ? (isEn ? "Local (no key)" : "本地免密钥")
                          : (isEn ? "No key" : "未配置密钥")}
                    </span>
                    {prov.models.length > 0 && (
                      <div class="osd-muted">
                        {isEn ? "Models: " : "模型："}{prov.models.join(", ")}
                      </div>
                    )}
                  </div>
                  <button
                    type="button"
                    class="outline-btn small"
                    onClick={() => {
                      setProvName(prov.name);
                      setProvKind(prov.kind);
                      setProvBaseUrl(prov.base_url);
                      setProvCredName(prov.credential_name ?? "");
                      setProvSelectedModels(prov.models);
                      setProvManualModel(prov.models[0] ?? "");
                    }}
                  >
                    {isEn ? "Edit / Probe" : "编辑 / 探测"}
                  </button>
                </li>
              ))}
            </ul>
          </div>
        )}

        <div class="osd-card" style={{ padding: "10px 12px" }}>
          <div class="osd-columns">
            <label>
              {isEn ? "Provider Name" : "提供商名称"}
              <input
                type="text"
                value={provName}
                placeholder="openai / anthropic / deepseek / ollama"
                onInput={(e) => setProvName(e.currentTarget.value)}
              />
            </label>
            <label>
              {isEn ? "Protocol Kind" : "接口协议"}
              <select
                value={provKind}
                onChange={(e) => setProvKind(e.currentTarget.value as ProviderKind)}
              >
                <option value="openai_chat">OpenAI Chat Completions (openai_chat)</option>
                <option value="openai_responses">OpenAI Responses (openai_responses)</option>
                <option value="anthropic">Anthropic Messages (anthropic)</option>
                <option value="gemini">Google Gemini (gemini)</option>
              </select>
            </label>
          </div>
          <div class="osd-columns" style={{ marginTop: "8px" }}>
            <label>
              {isEn ? "Base URL" : "接口地址 (Base URL)"}
              <input
                type="url"
                value={provBaseUrl}
                placeholder="https://api.openai.com"
                onInput={(e) => setProvBaseUrl(e.currentTarget.value)}
              />
            </label>
            <label>
              {isEn ? "Credential Name" : "密钥引用名 (credential_name)"}
              <input
                type="text"
                value={provCredName}
                placeholder="openai_api_key"
                onInput={(e) => setProvCredName(e.currentTarget.value)}
              />
            </label>
          </div>
          <div class="osd-columns" style={{ marginTop: "8px" }}>
            <label>
              {isEn ? "API Key (write-only, cleared immediately)" : "API Key（仅写入，提交或探测后立即清空）"}
              <input
                ref={apiKeyRef}
                type="password"
                autocomplete="new-password"
                placeholder={isEn ? "Paste API key (never stored in browser)" : "粘贴 API Key（不会在浏览器留存）"}
              />
            </label>
            <label>
              {isEn ? "Manual Model ID (optional)" : "手动填写模型 ID（可选）"}
              <input
                type="text"
                value={provManualModel}
                placeholder="gpt-5.4 / claude-sonnet-4-6"
                onInput={(e) => setProvManualModel(e.currentTarget.value)}
              />
            </label>
          </div>

          <div class="osd-actions" style={{ marginTop: "10px" }}>
            <button
              type="button"
              class="outline-btn small"
              disabled={credBusy}
              onClick={() => void saveCredential()}
            >
              {credBusy
                ? (isEn ? "Saving key…" : "正在保存密钥…")
                : (isEn ? "Save API Key" : "仅保存密钥")}
            </button>
            <button
              type="button"
              class="outline-btn small"
              disabled={probeBusy}
              onClick={() => void runLiveProbe()}
            >
              {probeBusy
                ? (isEn ? "Probing endpoint…" : "正在探测模型…")
                : (isEn ? "Test & Discover Models" : "测试连接并拉取模型")}
            </button>
            <button
              type="button"
              class="osd-primary"
              disabled={providerSaveBusy || settingsRead.busy || Boolean(settingsRead.error)}
              onClick={() => void saveProviderConfig()}
            >
              {providerSaveBusy
                ? (isEn ? "Saving provider…" : "正在保存…")
                : (isEn ? "Save Provider" : "保存提供商配置")}
            </button>
          </div>

          {credStatus && <p class="osd-muted" role="status">{credStatus}</p>}
          {credError && <p class="osd-warning" role="alert">{credError}</p>}
          {probeError && <p class="osd-warning" role="alert">{probeError}</p>}
          {providerSaveStatus && <p class="osd-muted" role="status">{providerSaveStatus}</p>}
          {providerSaveError && <p class="osd-warning" role="alert">{providerSaveError}</p>}

          {probeResult && probeResult.ok && (
            <div style={{ marginTop: "10px" }} data-probe-models="true">
              <p class="osd-muted" role="status">
                {isEn
                  ? `Connected (${probeResult.latency_ms ?? 0} ms) · ${probeResult.model_ids.length} models discovered`
                  : `连接成功（${probeResult.latency_ms ?? 0} ms）· 发现 ${probeResult.model_ids.length} 个模型`}
              </p>
              {probeResult.model_ids.length > 0 && (
                <div style={{ maxHeight: "180px", overflowY: "auto", marginTop: "6px" }}>
                  {probeResult.model_ids.map((mid) => {
                    const checked = provSelectedModels.includes(mid);
                    return (
                      <label key={mid} class="osd-check" style={{ display: "flex", gap: "6px", marginBottom: "4px" }}>
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={(e) => {
                            const on = e.currentTarget.checked;
                            setProvSelectedModels((prev) =>
                              on ? Array.from(new Set([...prev, mid])) : prev.filter((x) => x !== mid),
                            );
                          }}
                        />
                        <span>{mid}</span>
                      </label>
                    );
                  })}
                </div>
              )}
            </div>
          )}
        </div>

        {storedCredentials.length > 0 && (
          <div style={{ marginTop: "12px" }}>
            <strong style={{ display: "block", marginBottom: "6px" }}>
              {isEn ? "Stored credentials (names only)" : "已存储密钥（仅显示名称）"}
            </strong>
            <ul class="osd-list">
              {storedCredentials.map((cred) => (
                <li key={cred} class="osd-row-between">
                  <code>{cred}</code>
                  <button
                    type="button"
                    class="outline-btn small"
                    disabled={credBusy}
                    onClick={() => void deleteCredential(cred)}
                  >
                    {isEn ? "Delete" : "删除"}
                  </button>
                </li>
              ))}
            </ul>
          </div>
        )}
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
