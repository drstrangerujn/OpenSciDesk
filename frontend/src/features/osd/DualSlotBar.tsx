import { signal } from "@preact/signals";
import { openCustomize } from "../customize";
import { currentId } from "../../stores/session";
import { osd, type ModelProfile, type ModelSlots, type ReviewMode, type SessionSpecialistPayload, type SlotResponse } from "./api";
import { plainCopy } from "./plain-copy";
import { useRead } from "./ui";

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

export function FastReviewPill() {
  const slots = useSlots();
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
  return (
    <button
      type="button"
      class="osd-pill"
      title={plainCopy("osd.slot.reviewTitle")}
      onClick={(event) => {
        event.stopPropagation();
        void openCustomize("review");
      }}
    >
      <span class="osd-pill-dot" data-state={dotState} aria-hidden="true" />
      {label}
    </button>
  );
}

const specialistRevision = signal(0);
const savedSpecialist = signal<SessionSpecialistPayload | null>(null);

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

export function DualSlotBar() {
  return (
    <div class="osd osd-dual-slot" onClick={(event) => event.stopPropagation()}>
      <SpecialistPill />
      <FastReviewPill />
    </div>
  );
}
