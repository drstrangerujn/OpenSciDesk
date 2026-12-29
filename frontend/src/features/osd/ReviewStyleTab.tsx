import { useEffect, useState } from "preact/hooks";
import { currentId } from "../../stores/session";
import { openAutoModeAudits } from "../automode/audits";
import { openCustomize } from "../customize";
import { closeCust } from "../customize/actions";
import { markCustomizeLoaded } from "../customize/load";
import { osd, type ReviewMode, type ReviewPromptConfig, type ReviewPromptPayload, type SlotResponse, type StyleViolation, type WritingProfile, type WritingProfilePayload } from "./api";
import { activePack, DomainPackSelect } from "./DomainPacks";
import { reviewModeLabels, sameModel, SameModelNote, saveSlots, useSlots } from "./DualSlotBar";
import { plainCopy } from "./plain-copy";
import { Feedback, Section, useAction, useRead } from "./ui";
import { LabProfileCard } from "./LabProfileCard";

/** Resolved at call time so a language switch repaints the hint under the select. */
function reviewModeHint(mode: ReviewMode): string {
  return plainCopy(`osd.reviewHint.${mode}`);
}

export function ReviewStyleTab({ expert = true }: { expert?: boolean } = {}) {
  useEffect(() => {
    markCustomizeLoaded();
  }, []);
  const slots = useSlots();
  const packId = activePack.value;
  const promptRead = useRead(
    (signal) => osd.review.getPrompt(packId, signal),
    packId ?? "",
  );
  const writingRead = useRead((signal) => osd.review.getWritingProfile(signal));
  const labPromptRead = useRead((signal) => osd.labProfile.systemPrompt(signal));
  const [draft, setDraft] = useState<ReviewMode>();
  const [capDraft, setCapDraft] = useState<number>();
  const [roundsDraft, setRoundsDraft] = useState<number>();
  const [shortMinDraft, setShortMinDraft] = useState<number>();
  const [promptDraft, setPromptDraft] = useState<Partial<ReviewPromptConfig>>({});
  const [promptSaved, setPromptSaved] = useState<ReviewPromptPayload>();
  useEffect(() => {
    setPromptSaved(undefined);
    setPromptDraft({});
  }, [packId]);
  const [writingDraft, setWritingDraft] = useState<Partial<WritingProfile> & { dont_use_text?: string; preferred_text?: string }>({});
  const [writingSaved, setWritingSaved] = useState<WritingProfilePayload>();
  const [text, setText] = useState("");
  const save = useAction<SlotResponse>();
  const savePrompt = useAction<ReviewPromptPayload>();
  const saveWriting = useAction<WritingProfilePayload>();
  const lint = useAction<{ violations: StyleViolation[]; passed?: boolean }>();
  const config = slots.data?.slots;
  const mode = draft ?? config?.review_mode ?? "auto_fix";
  const cap = capDraft ?? config?.reviewer_token_ratio_cap ?? 0.15;
  const rounds = roundsDraft ?? config?.max_repair_rounds ?? 5;
  const shortMin = shortMinDraft ?? config?.short_turn_min_tokens ?? 0;
  const slotDirty = Boolean(
    config && (
      mode !== config.review_mode ||
      cap !== config.reviewer_token_ratio_cap ||
      rounds !== config.max_repair_rounds ||
      shortMin !== (config.short_turn_min_tokens ?? 0)
    ),
  );
  const sameModelBinding = sameModel(slots.data?.author, slots.data?.reviewer, mode);
  const hasSession = Boolean(currentId.value);

  const serverPrompt = promptSaved ?? promptRead.data;
  const savedCfg = serverPrompt?.config;
  const rigorProfile = promptDraft.rigor_profile ?? savedCfg?.rigor_profile ?? "brutal_peer_review";
  const projectRedlines = promptDraft.project_redlines ?? savedCfg?.project_redlines ?? "";
  const customReviewerPrompt = promptDraft.custom_reviewer_prompt ?? savedCfg?.custom_reviewer_prompt ?? "";
  const enablePushback = promptDraft.enable_pushback_protocol ?? savedCfg?.enable_pushback_protocol ?? true;
  const promptDirty = Boolean(
    savedCfg && (
      rigorProfile !== savedCfg.rigor_profile ||
      projectRedlines !== savedCfg.project_redlines ||
      customReviewerPrompt !== savedCfg.custom_reviewer_prompt ||
      enablePushback !== savedCfg.enable_pushback_protocol
    ),
  );
  const activeProfileMeta = serverPrompt?.profiles?.find((item) => item.id === rigorProfile);
  const activePackInfo = serverPrompt?.active_domain_pack;

  const serverWriting = writingSaved ?? writingRead.data;
  const savedWriting = serverWriting?.profile;
  const defaultTone = writingDraft.default_tone ?? savedWriting?.default_tone ?? "lab_notebook";
  const defaultSurface = writingDraft.default_surface ?? savedWriting?.default_surface ?? "analysis_report";
  const voiceRules = writingDraft.voice_rules ?? savedWriting?.voice_rules ?? "";
  const dontUseText = writingDraft.dont_use_text ?? (savedWriting?.dont_use_words ?? []).join("\n");
  const preferredText = writingDraft.preferred_text ?? (savedWriting?.preferred_terms ?? []).join("\n");
  const writingDirty = Boolean(
    savedWriting && (
      defaultTone !== savedWriting.default_tone ||
      defaultSurface !== savedWriting.default_surface ||
      voiceRules !== savedWriting.voice_rules ||
      dontUseText !== savedWriting.dont_use_words.join("\n") ||
      preferredText !== savedWriting.preferred_terms.join("\n")
    ),
  );
  const splitLines = (raw: string) => raw.split(/[\n,，]+/).map((s) => s.trim()).filter(Boolean);

  return (
    <>
      <Section id="osd-review-policy" title={plainCopy("osd.style.section")}>
        <p class="cust-sub">
          {plainCopy("osd.style.intro")}
        </p>
        <ul class="osd-list" style={{ marginBottom: "12px" }}>
          <li>{plainCopy("osd.style.checklist.citations")}</li>
          <li>{plainCopy("osd.style.checklist.tables")}</li>
          <li>{plainCopy("osd.style.checklist.wordFields")}</li>
          <li>{plainCopy("osd.style.checklist.reviewer")}<button type="button" class="outline-btn small" onClick={() => void openCustomize("models")}>{plainCopy("osd.style.chooseReviewer")}</button></li>
        </ul>
        <div class="osd-columns">
          <label>
            {plainCopy("osd.style.modeLabel")}
            <select
              value={mode}
              disabled={!config || save.busy}
              onChange={(event) => setDraft(event.currentTarget.value as ReviewMode)}
            >
              {Object.entries(reviewModeLabels()).map(([id, label]) => (
                <option key={id} value={id}>
                  {label}
                </option>
              ))}
            </select>
            <span class="osd-field-hint">{reviewModeHint(mode)}</span>
          </label>
          <label>
            {plainCopy("osd.style.packLabel")}
            <div style={{ marginTop: "4px" }}>
              <DomainPackSelect />
            </div>
          </label>
        </div>
        {expert && (
          <div class="osd-columns" style={{ marginTop: "8px" }}>
            <label>
              {plainCopy("osd.style.capLabel")}
              <select
                value={String(cap)}
                disabled={!config || save.busy}
                onChange={(event) => setCapDraft(Number(event.currentTarget.value))}
              >
                <option value="0.05">5%</option>
                <option value="0.1">10%</option>
                <option value="0.15">{plainCopy("osd.style.capDefault")}</option>
              </select>
            </label>
            <label>
              {plainCopy("osd.style.roundsLabel")}
              <select
                value={String(rounds)}
                disabled={!config || save.busy}
                onChange={(event) => setRoundsDraft(Number(event.currentTarget.value))}
              >
                <option value="0">{plainCopy("osd.style.roundsReport")}</option>
                <option value="1">{plainCopy("osd.style.roundsOne")}</option>
                <option value="2">{plainCopy("osd.style.roundsTwo")}</option>
                <option value="3">{plainCopy("osd.style.roundsThree")}</option>
                <option value="4">{plainCopy("osd.style.roundsFour")}</option>
                <option value="5">{plainCopy("osd.style.roundsDefault")}</option>
              </select>
            </label>
            <label>
              {plainCopy("osd.style.shortMinLabel")}
              <select
                aria-label={plainCopy("osd.style.shortMinLabel")}
                value={String(shortMin)}
                disabled={!config || save.busy}
                onChange={(event) => setShortMinDraft(Number(event.currentTarget.value))}
              >
                <option value="0">{plainCopy("osd.style.shortMinRatio")}</option>
                <option value="256">256 tokens</option>
                <option value="384">{plainCopy("osd.style.shortMinRecommended")}</option>
                <option value="512">512 tokens</option>
              </select>
            </label>
          </div>
        )}
        {sameModelBinding && <SameModelNote />}
        <Feedback
          busy={slots.busy || save.busy}
          error={save.error || slots.error}
          retry={slots.error ? slots.reload : undefined}
        />
        <div class="osd-actions">
          <button
            type="button"
            class="osd-primary"
            disabled={!config || save.busy || !slotDirty}
            onClick={async () => {
              if (await save.run(() => saveSlots({
                review_mode: mode,
                reviewer_token_ratio_cap: cap,
                max_repair_rounds: rounds,
                short_turn_min_tokens: shortMin,
              }))) {
                setDraft(undefined);
                setCapDraft(undefined);
                setRoundsDraft(undefined);
                setShortMinDraft(undefined);
              }
            }}
          >
            {plainCopy("osd.style.savePolicy")}
          </button>
          {hasSession ? (
            <button
              type="button"
              class="outline-btn small"
              onClick={() => {
                closeCust();
                void openAutoModeAudits();
              }}
            >
              {plainCopy("osd.style.viewAudits")}
            </button>
          ) : null}
          {save.data && !save.error && <span role="status">{plainCopy("osd.style.policySaved")}</span>}
        </div>
      </Section>

      <Section id="osd-review-prompt" title={plainCopy("osd.prompt.section")}>
        <Feedback
          busy={promptRead.busy || savePrompt.busy}
          error={savePrompt.error || promptRead.error}
          retry={promptRead.error ? promptRead.reload : undefined}
        />
        <div class="osd-columns">
          <label>
            {plainCopy("osd.prompt.rigorLabel")}
            <select
              value={rigorProfile}
              disabled={!savedCfg || savePrompt.busy}
              onChange={(event) =>
                setPromptDraft((prev) => ({ ...prev, rigor_profile: event.currentTarget.value }))
              }
            >
              {(serverPrompt?.profiles ?? []).map((item) => (
                <option key={item.id} value={item.id}>
                  {item.label_zh}
                </option>
              ))}
            </select>
            {activeProfileMeta?.description_zh && (
              <span class="osd-field-hint">{activeProfileMeta.description_zh}</span>
            )}
          </label>
        </div>
        <label>
          {plainCopy("osd.prompt.redlinesLabel")}
          <textarea
            rows={3}
            value={projectRedlines}
            disabled={!savedCfg || savePrompt.busy}
            placeholder={plainCopy("osd.prompt.redlinesPh")}
            onInput={(event) =>
              setPromptDraft((prev) => ({ ...prev, project_redlines: event.currentTarget.value }))
            }
          />
        </label>
        <label>
          {plainCopy("osd.prompt.notesLabel")}
          <textarea
            rows={3}
            value={customReviewerPrompt}
            disabled={!savedCfg || savePrompt.busy}
            placeholder={plainCopy("osd.prompt.notesPh")}
            onInput={(event) =>
              setPromptDraft((prev) => ({
                ...prev,
                custom_reviewer_prompt: event.currentTarget.value,
              }))
            }
          />
        </label>
        <label class="osd-check">
          <input
            type="checkbox"
            checked={enablePushback}
            disabled={!savedCfg || savePrompt.busy}
            onChange={(event) =>
              setPromptDraft((prev) => ({
                ...prev,
                enable_pushback_protocol: event.currentTarget.checked,
              }))
            }
          />
          <span>{plainCopy("osd.prompt.pushbackLabel")}</span>
        </label>
        <div class="osd-actions">
          <button
            type="button"
            class="osd-primary"
            disabled={!savedCfg || savePrompt.busy || !promptDirty}
            onClick={async () => {
              const updated = await savePrompt.run(() =>
                osd.review.setPrompt({
                  rigor_profile: rigorProfile,
                  project_redlines: projectRedlines,
                  custom_reviewer_prompt: customReviewerPrompt,
                  enable_pushback_protocol: enablePushback,
                  ...(packId ? { domain_pack: packId } : {}),
                }),
              );
              if (updated) {
                setPromptSaved(updated);
                setPromptDraft({});
              }
            }}
          >
            {plainCopy("osd.prompt.save")}
          </button>
          {savePrompt.data && !savePrompt.error && <span role="status">{plainCopy("osd.prompt.saved")}</span>}
        </div>
        {serverPrompt && (
          <details>
            <summary>{plainCopy("osd.prompt.viewEffective")}</summary>
            {activePackInfo?.review_checklist?.length ? (
              <div style={{ marginBlock: "8px" }}>
                <strong>{plainCopy("osd.prompt.domainChecklist", activePackInfo.name_zh || activePackInfo.id)}</strong>
                <ul class="osd-list">
                  {activePackInfo.review_checklist.map((item, idx) => (
                    <li key={idx}>{item}</li>
                  ))}
                </ul>
              </div>
            ) : null}
            <strong style={{ display: "block", marginTop: "8px" }}>{plainCopy("osd.prompt.systemPrompt")}</strong>
            <pre class="osd-data">{serverPrompt.effective_system_prompt}</pre>
            <strong style={{ display: "block", marginTop: "8px" }}>{plainCopy("osd.prompt.repairPrompt")}</strong>
            <pre class="osd-data">{serverPrompt.effective_repair_prompt}</pre>
          </details>
        )}
      </Section>

      <Section id="osd-writing-profile" title={plainCopy("osd.writing.section")}>
        <details>
          <summary>{plainCopy("osd.writing.openDetails")}</summary>
          <Feedback
            busy={writingRead.busy || saveWriting.busy}
            error={saveWriting.error || writingRead.error}
            retry={writingRead.error ? writingRead.reload : undefined}
          />
          <div class="osd-columns" style={{ marginTop: "8px" }}>
            <label>
              {plainCopy("osd.writing.toneLabel")}
              <select
                value={defaultTone}
                disabled={!savedWriting || saveWriting.busy}
                onChange={(event) =>
                  setWritingDraft((prev) => ({ ...prev, default_tone: event.currentTarget.value }))
                }
              >
                {(serverWriting?.tones ?? []).map((item) => (
                  <option key={item.id} value={item.id}>{item.label_zh}</option>
                ))}
              </select>
            </label>
            <label>
              {plainCopy("osd.writing.surfaceLabel")}
              <select
                value={defaultSurface}
                disabled={!savedWriting || saveWriting.busy}
                onChange={(event) =>
                  setWritingDraft((prev) => ({ ...prev, default_surface: event.currentTarget.value }))
                }
              >
                {(serverWriting?.surfaces ?? []).map((item) => (
                  <option key={item.id} value={item.id}>{item.label_zh}</option>
                ))}
              </select>
            </label>
          </div>
          <label>
            {plainCopy("osd.writing.voiceLabel")}
            <textarea
              rows={2}
              value={voiceRules}
              disabled={!savedWriting || saveWriting.busy}
              placeholder={plainCopy("osd.writing.voicePh")}
              onInput={(event) =>
                setWritingDraft((prev) => ({ ...prev, voice_rules: event.currentTarget.value }))
              }
            />
          </label>
          <div class="osd-columns">
            <label>
              {plainCopy("osd.writing.dontUseLabel")}
              <textarea
                rows={3}
                value={dontUseText}
                disabled={!savedWriting || saveWriting.busy}
                placeholder={plainCopy("osd.writing.dontUsePh")}
                onInput={(event) =>
                  setWritingDraft((prev) => ({ ...prev, dont_use_text: event.currentTarget.value }))
                }
              />
            </label>
            <label>
              {plainCopy("osd.writing.preferredLabel")}
              <textarea
                rows={3}
                value={preferredText}
                disabled={!savedWriting || saveWriting.busy}
                placeholder={plainCopy("osd.writing.preferredPh")}
                onInput={(event) =>
                  setWritingDraft((prev) => ({ ...prev, preferred_text: event.currentTarget.value }))
                }
              />
            </label>
          </div>
          <div class="osd-actions">
            <button
              type="button"
              class="osd-primary"
              disabled={!savedWriting || saveWriting.busy || !writingDirty}
              onClick={async () => {
                const updated = await saveWriting.run(() =>
                  osd.review.saveWritingProfile({
                    default_tone: defaultTone,
                    default_surface: defaultSurface,
                    voice_rules: voiceRules,
                    dont_use_words: splitLines(dontUseText),
                    preferred_terms: splitLines(preferredText),
                  }),
                );
                if (updated) {
                  setWritingSaved(updated);
                  setWritingDraft({});
                }
              }}
            >
              {plainCopy("osd.writing.save")}
            </button>
            {saveWriting.data && !saveWriting.error && <span role="status">{plainCopy("osd.writing.saved")}</span>}
          </div>
        </details>
      </Section>

      <LabProfileCard
        onExport={() => osd.labProfile.exportProfile()}
        onImport={async (payload, options) => {
          const result = await osd.labProfile.importProfile({
            ...payload,
            apply_writing: options.applyWriting,
          });
          if (result.ok) {
            writingRead.reload();
            labPromptRead.reload();
            setWritingSaved(undefined);
            setWritingDraft({});
          }
          return result;
        }}
        installedPrompt={labPromptRead.data?.custom_system_prompt}
        onRemovePrompt={async () => {
          await osd.labProfile.removeSystemPrompt();
          labPromptRead.reload();
        }}
        onApplyWritingPreset={async (force) => {
          const res = await osd.labProfile.applyWritingPreset(force);
          writingRead.reload();
          setWritingSaved(undefined);
          setWritingDraft({});
          return res;
        }}
      />

      {expert ? (
        <Section id="osd-style-test" title={plainCopy("osd.lint.section")}>
          <form
            onSubmit={(event) => {
              event.preventDefault();
              void lint.run(() => osd.review.lintStyle(text));
            }}
          >
            <label>
              {plainCopy("osd.lint.textLabel")}
              <textarea
                rows={5}
                value={text}
                required
                onInput={(event) => setText(event.currentTarget.value)}
              />
            </label>
            <button disabled={lint.busy}>{plainCopy("osd.lint.check")}</button>
          </form>
          <Feedback busy={lint.busy} error={lint.error} />
          {lint.data && <ViolationList violations={lint.data.violations ?? []} />}
        </Section>
      ) : null}
    </>
  );
}

export function ViolationList({ violations }: { violations: StyleViolation[] }) {
  if (!violations.length) return <p role="status">{plainCopy("osd.lint.clean")}</p>;
  return (
    <ul class="osd-list">
      {violations.map((item, index) => (
        <li key={index}>
          {item.line == null ? "" : plainCopy("osd.lint.line", item.line)}
          {item.phrase ?? item.pattern ?? item.message}
          {item.suggestion && <p>{item.suggestion}</p>}
        </li>
      ))}
    </ul>
  );
}
