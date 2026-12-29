import { signal } from "@preact/signals";
import { useEffect, useRef, useState } from "preact/hooks";
import { LANG } from "../../i18n/runtime";
import { openCustomize } from "../customize";
import { customizeExpertMode } from "../customize/state";
import { showToast } from "../chrome/toast";
import { asyncReviewEnabled } from "../../stores/capabilities";
import { currentId } from "../../stores/session";
import { running } from "../../stores/stream";
import { osd, type ModelProfile, type ModelSlots, type ReviewMode, type SessionSpecialistPayload, type SlotResponse } from "./api";
import { plainCopy } from "./plain-copy";
import { useRead } from "./ui";
import { UsagePill, type SessionUsagePayload } from "./UsagePanel";

/** Labels resolve through plainCopy at call time, so a language switch repaints them. */
export function reviewModeLabels(): Record<ReviewMode, string> {
  return {
    auto_fix: plainCopy("osd.reviewMode.auto_fix"),
    review_only: plainCopy("osd.reviewMode.review_only"),
    off: plainCopy("osd.reviewMode.off"),
  };
}
const revision = signal(0);
const saved = signal<SlotResponse | null>(null);

export function reviewerSelectionLabel(selection?: string): string {
  if (!selection) return "";
  const label = plainCopy(`osd.reviewer.selection.${selection}`);
  return label === `osd.reviewer.selection.${selection}` ? selection : label;
}

export function useSlots() {
  const read = useRead(osd.models.slots, revision.value);
  return { ...read, data: read.data?.slots ? read.data : saved.value ?? undefined };
}

type SlotsRead = ReturnType<typeof useSlots>;

export async function saveSlots(patch: Partial<ModelSlots>) {
  const result = await osd.models.setSlots(patch);
  saved.value = result;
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

/**
 * Toggle the review summary card. The button carries `popovertarget`, and its
 * click handler calls `togglePopover()` on the card (real browsers) with a
 * manual state flip as the fallback for engines without the Popover API
 * (jsdom, older browsers) where the card degrades to a plain positioned box.
 */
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
  // A reviewer the backend actually resolves: the informative effective ID when
  // present, otherwise the explicit binding (older payloads).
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
          // Native popovertarget toggles automatically when supported; run
          // fallback toggle only when Popover API is unavailable (e.g. jsdom).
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
/** In-flight click state; null once the server answer settles it. */
const asyncOptimistic = signal<boolean | null>(null);

/**
 * The one-click background-review toggle. Server config wins once its read
 * lands; until then the state is the capability seed (default ON), so a
 * delivery-first daemon never shows a stale OFF.
 */
export function AsyncReviewPill() {
  const read = useRead((sig) => osd.review.getAsyncConfig(sig), asyncConfigRevision.value);
  const server = read.data;
  // A config body without a real boolean (older daemon, empty mock) keeps the
  // capability seed rather than reading as off.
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

/** Goes up when a turn ends and when a background review of `sessionId` reports. */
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
