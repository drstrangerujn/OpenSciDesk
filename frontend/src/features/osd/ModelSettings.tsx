import { useState } from "preact/hooks";
import { refreshCustTab } from "../customize/actions";
import { loadModels, refreshKeyBanner } from "../customize/host";
import { osd, type ChatGPTPlanStatus, type ModelResult, type SlotResponse } from "./api";
import { plainCopy } from "./plain-copy";
import { ProfileOptions, reviewerSelectionLabel, sameModel, SameModelNote, saveSlots, useSlots } from "./DualSlotBar";
import { Feedback, Section, useAction, useRead } from "./ui";

export function ModelSettings({ expert = true }: { expert?: boolean } = {}) {
  const slots = useSlots();
  const profiles = useRead(osd.models.profiles);
  const plan = useRead(osd.models.chatgptPlan);
  const [revocationUnconfirmed, setRevocationUnconfirmed] = useState(false);
  const [author, setAuthor] = useState<string>();
  const [reviewer, setReviewer] = useState<string>();
  const [prompt, setPrompt] = useState("");
  const save = useAction<SlotResponse>();
  const authAct = useAction<ChatGPTPlanStatus>();
  const compare = useAction<{ results: ModelResult[] }>();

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
            <p>{plainCopy("osd.model.loginRun")}</p>
            <p><code>openscidesk chatgpt-plan login</code></p>
            <p class="osd-muted">
              {plainCopy("osd.model.manualTunnel")} <code>openscidesk chatgpt-plan login --manual</code> {plainCopy("osd.model.manualPaste")}
            </p>
            <p>{plainCopy("osd.model.manualDataDir1")} <code>--data-dir</code> {plainCopy("osd.model.manualDataDir2")} <code>--reconsent</code> {plainCopy("osd.model.manualReconsent")}</p>
          </div>
        )}
        {planState === "team_disabled" && <p class="cust-sub">{plainCopy("osd.model.teamDisabled")}</p>}
        {planState === "unsupported_installation" && <p class="cust-sub">{plainCopy("osd.model.unsupported")}</p>}
        {planState === "dependency_missing" && <p class="cust-sub">{plainCopy("osd.model.dependencyMissing")}</p>}
        {planState === "authorization_unavailable" && <p class="cust-sub">{plainCopy("osd.model.authUnavailable")}</p>}
        {planState === "catalog_unavailable" && <p class="cust-sub">{plainCopy("osd.model.catalogUnavailable")}</p>}
        {planState && planState !== "team_disabled" && (
          <div class="osd-actions">
            <button type="button" class="outline-btn small" onClick={() => void refreshAllModels()} disabled={plan.busy || authAct.busy}>
              {plainCopy("osd.model.refreshAuth")}
            </button>
            {(planState === "ready" || planState === "catalog_unavailable") && (
              <button
                type="button"
                class="outline-btn small"
                disabled={authAct.busy}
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
        <Feedback busy={plan.busy || authAct.busy} error={plan.error || authAct.error} retry={plan.error ? plan.reload : undefined} />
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
