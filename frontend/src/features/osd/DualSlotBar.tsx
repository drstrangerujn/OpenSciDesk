import { signal } from "@preact/signals";
import { useEffect, useRef, useState } from "preact/hooks";
import { LANG } from "../../i18n/runtime";
import { openCustomize } from "../customize";
import { customizeExpertMode } from "../customize/state";
import { showToast } from "../chrome/toast";
import { asyncReviewEnabled } from "../../stores/capabilities";
import { currentId } from "../../stores/session";
import { running } from "../../stores/stream";
import {
  osd,
  type EffortLevel,
  type ModelProfile,
  type ModelSlots,
  type ReviewMode,
  type SessionSpecialistPayload,
  type SlotResponse,
  type SpeedTier,
} from "./api";
import { plainCopy } from "./plain-copy";
import { useRead } from "./ui";
import { UsagePill, type SessionUsagePayload } from "./UsagePanel";

export const EFFORT_LEVEL_OPTIONS: readonly EffortLevel[] = [
  "none",
  "minimal",
  "low",
  "medium",
  "high",
  "xhigh",
  "max",
];

export const SPEED_TIER_OPTIONS: readonly SpeedTier[] = [
  "standard",
  "fast",
  "priority",
  "flex",
];

/** Reactive turn execution preferences synced with `PATCH /v2/settings`. */
export const llmEffort = signal<EffortLevel | null>(null);
export const llmThinking = signal<boolean | null>(null);
export const llmSpeed = signal<SpeedTier | null>(null);

/** Cleanly expose current effort/thinking/speed preferences for outgoing `/v2/sessions/{sid}/turns`. */
export function getOutgoingTurnOptions(): {
  effort?: EffortLevel;
  thinking?: boolean;
  speed?: SpeedTier;
} {
  const out: { effort?: EffortLevel; thinking?: boolean; speed?: SpeedTier } = {};
  if (llmEffort.value) out.effort = llmEffort.value;
  if (typeof llmThinking.value === "boolean") out.thinking = llmThinking.value;
  if (llmSpeed.value) out.speed = llmSpeed.value;
  return out;
}

export function syncLlmOptionSignals(resp?: SlotResponse | null): void {
  const slots = resp?.slots;
  if (!slots) return;
  if (slots.effort !== undefined) llmEffort.value = slots.effort ?? null;
  if (slots.thinking !== undefined) llmThinking.value = slots.thinking ?? null;
  if (slots.speed !== undefined) llmSpeed.value = slots.speed ?? null;
}

/** Labels resolve through plainCopy at call time, so a language switch repaints them. */
export function reviewModeLabels(): Record<ReviewMode, string> {
  return {
    auto_fix: plainCopy("osd.reviewMode.auto_fix"),
    review_only: plainCopy("osd.reviewMode.review_only"),
    off: plainCopy("osd.reviewMode.off"),
  };
}
const revision = signal(0);
export const slotsRevision = revision;
const saved = signal<SlotResponse | null>(null);

export function reviewerSelectionLabel(selection?: string): string {
  if (!selection) return "";
  const label = plainCopy(`osd.reviewer.selection.${selection}`);
  return label === `osd.reviewer.selection.${selection}` ? selection : label;
}

export function useSlots() {
  const read = useRead(osd.models.slots, revision.value);
  const resolved = read.data?.slots ? read.data : saved.value ?? undefined;
  useEffect(() => {
    if (read.data?.slots) syncLlmOptionSignals(read.data);
  }, [read.data]);
  return { ...read, data: resolved };
}

type SlotsRead = ReturnType<typeof useSlots>;

export async function saveSlots(patch: Partial<ModelSlots>) {
  const result = await osd.models.setSlots(patch);
  saved.value = result;
  syncLlmOptionSignals(result);
  revision.value += 1;
  return result;
}

export function sameModel(author?: ModelProfile | null, reviewer?: ModelProfile | null, mode?: ReviewMode) {
  if (!author || !reviewer || mode === "off") return false;
  if (author.id === reviewer.id) return true;
  if (author.model_fingerprint && reviewer.model_fingerprint) {
    return author.model_fingerprint === reviewer.model_fingerprint;
  }
  return (
    author.model.trim().toLowerCase() === reviewer.model.trim().toLowerCase() &&
    author.provider === reviewer.provider &&
    (author.base_url ?? "").replace(/\/+$/, "") === (reviewer.base_url ?? "").replace(/\/+$/, "")
  );
}

export function SameModelNote() {
  return (
    <p class="osd-muted" role="note">
      {plainCopy("osd.slot.sameModelNote")}
    </p>
  );
}

export function ProfileOptions({ profiles, reviewer = false }: { profiles: ModelProfile[]; reviewer?: boolean }) {
  return (
    <>
      <option value="">
        {reviewer ? plainCopy("osd.slot.reviewerAuto") : plainCopy("osd.slot.authorAuto")}
      </option>
      {profiles.map((profile) => (
        <option key={profile.id} value={profile.id} disabled={profile.available === false}>
          {profile.display_name ?? profile.model} ({profile.provider === "chatgpt_plan" ? plainCopy("osd.slot.chatgptPlan") : profile.provider})
          {profile.availability_reason === "reauthorization_required" ? plainCopy("osd.slot.reauthRequired")
            : profile.available === false ? plainCopy("osd.slot.unavailable") : profile.is_fast_tier ? " · Fast" : ""}
        </option>
      ))}
    </>
  );
}

function effortLabel(level: string): string {
  switch (level) {
    case "none": return "None";
    case "minimal": return "Minimal";
    case "low": return "Low";
    case "medium": return "Medium";
    case "high": return "High";
    case "xhigh": return "XHigh";
    case "max": return "Max";
    default: return level;
  }
}

function speedLabel(tier: string): string {
  switch (tier) {
    case "standard": return LANG === "en" ? "Standard" : "标准";
    case "fast": return "Fast";
    case "priority": return "Priority";
    case "flex": return "Flex";
    default: return tier;
  }
}

/** Effort + Thinking + Speed bar pills synced to `PATCH /v2/settings` (`llm.*`). */
export function LlmOptionsControls({ slots }: { slots: SlotsRead }) {
  const [busy, setBusy] = useState(false);
  const effortLevels = slots.data?.effort_levels?.length
    ? slots.data.effort_levels
    : EFFORT_LEVEL_OPTIONS;
  const speedTiers = slots.data?.speed_tiers?.length
    ? slots.data.speed_tiers
    : SPEED_TIER_OPTIONS;
  const currentEffort = llmEffort.value ?? slots.data?.slots.effort ?? "";
  const currentThinking = llmThinking.value ?? slots.data?.slots.thinking ?? false;
  const currentSpeed = llmSpeed.value ?? slots.data?.slots.speed ?? "standard";

  async function updatePatch(patch: Partial<ModelSlots>) {
    if (busy) return;
    setBusy(true);
    try {
      await saveSlots(patch);
    } catch (error) {
      showToast(String((error as Error)?.message ?? error), true);
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <label
        class="osd-pill osd-effort-pill"
        title={LANG === "en" ? "Reasoning effort" : "推理强度"}
      >
        <span class="osd-pill-label">{LANG === "en" ? "Effort" : "推理"}</span>
        <select
          class="osd-effort-select"
          aria-label={LANG === "en" ? "Reasoning effort" : "推理强度"}
          value={currentEffort}
          disabled={busy}
          onClick={(e) => e.stopPropagation()}
          onChange={(e) => {
            const val = (e.currentTarget as HTMLSelectElement).value;
            const next = (val || null) as EffortLevel | null;
            llmEffort.value = next;
            void updatePatch({ effort: next });
          }}
        >
          <option value="">{LANG === "en" ? "Auto" : "默认"}</option>
          {effortLevels.map((level) => (
            <option key={level} value={level}>
              {effortLabel(level)}
            </option>
          ))}
        </select>
      </label>
      <button
        type="button"
        class="osd-pill osd-thinking-pill"
        aria-pressed={Boolean(currentThinking)}
        disabled={busy}
        title={LANG === "en" ? "Toggle extended thinking" : "切换深度思考"}
        onClick={(e) => {
          e.stopPropagation();
          const next = !currentThinking;
          llmThinking.value = next;
          void updatePatch({ thinking: next });
        }}
      >
        <span class="osd-pill-dot" data-state={currentThinking ? "active" : "off"} aria-hidden="true" />
        {LANG === "en" ? "Thinking" : "思考"}
      </button>
      <label
        class="osd-pill osd-speed-pill"
        title={LANG === "en" ? "Speed tier" : "响应速度档位"}
      >
        <span class="osd-pill-label">{LANG === "en" ? "Speed" : "速度"}</span>
        <select
          class="osd-speed-select"
          aria-label={LANG === "en" ? "Speed tier" : "响应速度"}
          value={currentSpeed}
          disabled={busy}
          onClick={(e) => e.stopPropagation()}
          onChange={(e) => {
            const next = (e.currentTarget as HTMLSelectElement).value as SpeedTier;
            llmSpeed.value = next;
            void updatePatch({ speed: next });
          }}
        >
          {speedTiers.map((tier) => (
            <option key={tier} value={tier}>
              {speedLabel(tier)}
            </option>
          ))}
        </select>
      </label>
    </>
  );
}

/** Whether the review summary card is currently shown (native popover or fallback). */
const reviewPopoverOpen = signal(false);
const REVIEW_POPOVER_ID = "osd-review-popover";

type PopoverElement = HTMLElement & {
  togglePopover?: () => void;
  showPopover?: () => void;
  hidePopover?: () => void;
};

function reviewPopoverNode(): PopoverElement | null {
  if (typeof document === "undefined" || typeof document.getElementById !== "function") return null;
  return document.getElementById(REVIEW_POPOVER_ID) as PopoverElement | null;
}

export function toggleReviewPopover(): void {
  const node = reviewPopoverNode();
  if (node && typeof node.togglePopover === "function") {
    try {
      node.togglePopover();
      return;
    } catch {
      /* fall back to signal state */
    }
  }
  reviewPopoverOpen.value = !reviewPopoverOpen.value;
}

export function closeReviewPopover(): void {
  reviewPopoverOpen.value = false;
  const node = reviewPopoverNode();
  if (node && typeof node.hidePopover === "function") {
    try {
      node.hidePopover();
    } catch {
      /* already hidden */
    }
  }
}

function FastReviewPillContent({ slots }: { slots: SlotsRead }) {
  const payload = slots.data;
  const mode = payload?.slots.review_mode;
  const effective = payload && "effective_reviewer_profile_id" in payload
    ? payload.effective_reviewer_profile_id
    : payload?.reviewer?.id || payload?.slots.reviewer_profile_id;
  const label = !payload
    ? plainCopy("osd.slot.reviewOn")
    : mode === "off"
      ? plainCopy("osd.slot.reviewOff")
      : effective
        ? plainCopy("osd.slot.reviewOn")
        : plainCopy("osd.slot.reviewTokenOnly");
  const dotState = !payload ? "active" : mode === "off" ? "off" : effective ? "active" : "l1";
  const open = reviewPopoverOpen.value;
  const authorName = payload?.author
    ? (payload.author.display_name ?? payload.author.model)
    : payload?.slots.author_profile_id || "";
  const reviewerName = payload?.reviewer
    ? (payload.reviewer.display_name ?? payload.reviewer.model)
    : (effective || "");
  const selection = reviewerSelectionLabel(payload?.reviewer_selection);
  useEffect(() => () => {
    reviewPopoverOpen.value = false;
  }, []);
  return (
    <div class="osd-fast">
      <button
        type="button"
        class="osd-pill"
        title={plainCopy("osd.slot.reviewTitle")}
        popovertarget={REVIEW_POPOVER_ID}
        aria-expanded={open}
        aria-haspopup="dialog"
        onClick={(event) => {
          event.stopPropagation();
          if (typeof reviewPopoverNode()?.togglePopover !== "function") {
            reviewPopoverOpen.value = !reviewPopoverOpen.value;
          }
        }}
      >
        <span class="osd-pill-dot" data-state={dotState} aria-hidden="true" />
        {label}
      </button>
      <div
        id={REVIEW_POPOVER_ID}
        popover="auto"
        role="dialog"
        aria-label={plainCopy("osd.slot.reviewTitle")}
        class="osd-review-popover"
        data-open={open ? "true" : "false"}
        onToggle={(event: Event) => {
          const state = (event as Event & { newState?: string }).newState;
          if (typeof state === "string") reviewPopoverOpen.value = state !== "closed";
        }}
      >
        {open && (
          <>
            <p class="osd-review-popover-title">{plainCopy("osd.slot.reviewTitle")}</p>
            <p class="osd-review-popover-row">
              <span>{plainCopy("osd.model.authorLabel")}</span>
              <strong>{authorName || "—"}</strong>
            </p>
            <p class="osd-review-popover-row">
              <span>{plainCopy("osd.model.reviewerLabel")}</span>
              <strong>
                {reviewerName || "—"}
                {selection ? `（${selection}）` : ""}
              </strong>
            </p>
            <p class="osd-review-popover-row">
              <span>{plainCopy("osd.style.modeLabel")}</span>
              <strong>{mode ? reviewModeLabels()[mode] : "—"}</strong>
            </p>
            <button
              type="button"
              class="osd-review-popover-settings"
              onClick={() => {
                closeReviewPopover();
                void openCustomize("review");
              }}
            >
              {LANG === "en" ? "Open review settings" : "打开审阅设置"}
            </button>
          </>
        )}
      </div>
    </div>
  );
}

export function FastReviewPill() {
  const slots = useSlots();
  return <FastReviewPillContent slots={slots} />;
}

const specialistRevision = signal(0);
const savedSpecialist = signal<SessionSpecialistPayload | null>(null);

const asyncConfigRevision = signal(0);
const asyncOptimistic = signal<boolean | null>(null);

export function AsyncReviewPill() {
  const read = useRead((sig) => osd.review.getAsyncConfig(sig), asyncConfigRevision.value);
  const server = read.data;
  const enabled =
    asyncOptimistic.value ??
    (typeof server?.enabled === "boolean" ? server.enabled : asyncReviewEnabled.value);
  async function toggle() {
    const next = !enabled;
    asyncOptimistic.value = next;
    try {
      const updated = await osd.review.setAsyncConfig({ enabled: next });
      asyncReviewEnabled.value = updated.enabled;
    } catch (error) {
      showToast(plainCopy("osd.asyncReview.failed", String((error as Error)?.message ?? error)));
    } finally {
      asyncOptimistic.value = null;
      asyncConfigRevision.value += 1;
    }
  }
  return (
    <button
      type="button"
      class="osd-pill osd-async-review-pill"
      title={plainCopy("osd.asyncReview.toggleTitle")}
      aria-pressed={enabled}
      onClick={(event) => {
        event.stopPropagation();
        void toggle();
      }}
    >
      <span class="osd-pill-dot" data-state={enabled ? "active" : "off"} aria-hidden="true" />
      {plainCopy(enabled ? "osd.asyncReview.toggleOn" : "osd.asyncReview.toggleOff")}
    </button>
  );
}

export function refreshSessionSpecialist() {
  specialistRevision.value += 1;
}

export function SpecialistPill() {
  const sessionId = currentId.value;
  const key = sessionId ? `${sessionId}:${specialistRevision.value}` : null;
  const read = useRead(
    (sig) => osd.specialists.session(sessionId!, sig),
    key,
  );
  const data =
    read.data?.session_id === sessionId
      ? read.data
      : savedSpecialist.value?.session_id === sessionId
        ? savedSpecialist.value
        : undefined;
  const activeName = data?.active?.name ?? "";
  const available = data?.available ?? [];

  async function onChange(nextName: string) {
    if (!sessionId) return;
    const updated = await osd.specialists.setSession(sessionId, nextName);
    savedSpecialist.value = updated;
    specialistRevision.value += 1;
  }

  return (
    <label class="osd-pill osd-specialist-pill" title={plainCopy("osd.slot.roleTitle")}>
      <span class="osd-pill-label">{plainCopy("osd.slot.role")}</span>
      <select
        class="osd-specialist-select"
        aria-label={plainCopy("osd.slot.roleAria")}
        value={activeName}
        disabled={!sessionId}
        onClick={(e) => e.stopPropagation()}
        onChange={(e) => void onChange((e.target as HTMLSelectElement).value)}
      >
        <option value="">{plainCopy("osd.slot.generalCollaborator")}</option>
        {available.map((item) => (
          <option key={item.name} value={item.name}>
            {item.source === "custom" ? `★ ${item.name}` : item.name}
          </option>
        ))}
      </select>
      <svg class="osd-pill-caret" viewBox="0 0 12 12" aria-hidden="true">
        <path
          d="M3 4.5 6 7.5 9 4.5"
          fill="none"
          stroke="currentColor"
          stroke-width="1.5"
          stroke-linecap="round"
          stroke-linejoin="round"
        />
      </svg>
    </label>
  );
}

async function loadSessionUsage(sessionId: string): Promise<SessionUsagePayload> {
  const payload = await osd.usage.session(sessionId);
  if (payload && typeof payload.total_tokens === "number") return payload;
  return {
    session_id: sessionId,
    input_tokens: 0,
    cached_tokens: 0,
    output_tokens: 0,
    total_tokens: 0,
    event_count: 0,
    estimated_cost_usd: null,
    unpriced_tokens: 0,
    by_model: {},
    by_role: {},
    by_billing_mode: {},
    daily_series: [],
  };
}

function useUsageRevision(sessionId: string | null | undefined): number {
  const [revision, setRevision] = useState(0);
  const busy = running.value;
  const wasBusy = useRef(busy);
  useEffect(() => {
    if (wasBusy.current && !busy) setRevision((value) => value + 1);
    wasBusy.current = busy;
  }, [busy]);
  useEffect(() => {
    if (!sessionId) return;
    const onReview = (event: Event) => {
      const detail = (event as CustomEvent<Record<string, unknown> | undefined>).detail;
      if ((detail?.session_id ?? detail?.root_frame_id) === sessionId) {
        setRevision((value) => value + 1);
      }
    };
    window.addEventListener("osd:review-updated", onReview);
    return () => window.removeEventListener("osd:review-updated", onReview);
  }, [sessionId]);
  return revision;
}

export function DualSlotBar() {
  const expert = customizeExpertMode.value;
  const slots = useSlots();
  const sessionId = currentId.value;
  const usageRevision = useUsageRevision(sessionId);
  const reviewerConfigured = Boolean(slots.data?.slots.reviewer_profile_id || slots.data?.reviewer);
  const showReviewControls = expert || reviewerConfigured;
  if (!showReviewControls && !sessionId) return null;
  return (
    <div class="osd osd-dual-slot" onClick={(event) => event.stopPropagation()}>
      <LlmOptionsControls slots={slots} />
      {showReviewControls ? (
        <>
          <SpecialistPill />
          <FastReviewPillContent slots={slots} />
          <AsyncReviewPill />
        </>
      ) : null}
      {sessionId ? (
        <UsagePill
          sessionId={sessionId}
          loadSession={loadSessionUsage}
          refreshKey={usageRevision}
          onOpenPanel={() => {
            if (typeof window !== "undefined") {
              window.dispatchEvent(new CustomEvent("osd:overlay", { detail: "usage" }));
            }
          }}
        />
      ) : null}
    </div>
  );
}
