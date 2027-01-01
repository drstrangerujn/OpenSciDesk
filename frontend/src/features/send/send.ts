/**
 * Composer send chain. Port of app.js:7954-8317.
 *
 * Plan-mode payload goes through F-07 `planModePayload` (dictionary), not the
 * drifted Chinese literal. Admission id is minted HERE and stored BEFORE the
 * request goes out.
 *
 * The dispatch discipline below is the shipped app.js one: one preparation
 * owner per (frameId, projectId, openGen); a draft that belongs to the
 * composer that started this call; the shared first-session creation promise
 * that Attach and Send both adopt; and an upload barrier taken as the LAST
 * await before the POST. After that barrier every use of the frame id is the
 * pinned dispatch id, never whatever `currentId` happens to hold.
 */

import { ApiError, v2 } from "../../api/v2Client";
import type { EffortLevel, TurnCreateExtended, TurnRow } from "../../api/v2Types";
import { LANG, onLanguageChange, t } from "../../i18n/runtime";
import {
  _environmentStatusRefreshFailed,
  defaultModelName,
  standardProfileReadiness,
} from "../../stores/customize";
import {
  _openGen,
  beginHistorySubmission,
  annotations,
  currentId,
  project,
} from "../../stores/session";
import {
  exploreMode,
  pendingExecutionId,
  planMode,
  running,
} from "../../stores/stream";
import {
  UPLOAD_STATE,
  UPLOAD_WAIT_LIMIT_MS,
  createUploadSession,
  pendingUploadsFor,
  uploadFailureMatches,
  waitForPendingUploads,
  type UploadCreation,
  type UploadResult,
} from "../chrome/upload";
import { loadSkillsCatalog } from "../autocomplete/catalog";
import { acHoldSend, acPending } from "../autocomplete/composer";
import { effProject } from "../customize/host";
import {
  composerModelChoicePending,
  getOutgoingTurnOptions,
  modelT,
} from "../customize/models";
import {
  clearLocalAnnotationDrafts,
  foldAnnotationsIntoMessage,
} from "../messages/annotations";
import { $, el } from "../messages/dom";
import { down } from "../messages/scroll";
import { apiErrorText } from "../sessions/api";
import { hint } from "../sessions/chrome";
import { enableComposer, grow } from "../sessions/dom";
import { loadSessions } from "../sessions/load";
import { renderComposerRefChips } from "../sessions/transcript";
import { clearComposerStructuredRefs, serializeComposerStructuredRefs } from "./composer-context";
import { sub } from "../ws/connect";
import {
  isEnvironmentReadinessError,
  refreshEnvironmentStatus,
  renderEnvironmentReadinessBanner,
  unavailableReadinessSnapshot,
} from "./environment";
import { callLane, setCancelHidden } from "./host";
import { iconEl } from "./icon";
import {
  acceptTurnTicket,
  openTurnTicket,
  ownsTurnTicket,
  resumeWatch,
  retireTurnTicket,
} from "./ticket";
import { turnDone } from "./turn";
import { sendCopy } from "./copy";

type Annotation = {
  id?: string;
  annotation_id?: string;
  number?: unknown;
  artifact_name?: string;
  body?: string;
  status?: string;
};

let thinkingOverride: boolean | null = null;

/** Read optional extended-thinking flag for outgoing turns. */
export function composerThinkingForSend(): boolean | null {
  if (thinkingOverride !== null) return thinkingOverride;
  try {
    const raw =
      typeof localStorage !== "undefined" ? localStorage.getItem("osd-composer-thinking") : null;
    if (raw === "1" || raw === "true") return true;
    if (raw === "0" || raw === "false") return false;
  } catch {
    /* ignore storage errors */
  }
  return null;
}

/** Update the optional extended-thinking flag for outgoing turns. */
export function setComposerThinking(enabled: boolean | null): void {
  thinkingOverride = enabled;
  try {
    if (typeof localStorage !== "undefined") {
      if (enabled === null) localStorage.removeItem("osd-composer-thinking");
      else localStorage.setItem("osd-composer-thinking", enabled ? "1" : "0");
    }
  } catch {
    /* ignore storage errors */
  }
}

/** Mint a UUID idempotency key for an outgoing turn submission. */
export function mintTurnIdempotencyKey(): string {
  const cryptoObj =
    (globalThis as { crypto?: Crypto }).crypto ||
    (typeof window !== "undefined" ? window.crypto : undefined);
  if (cryptoObj && typeof cryptoObj.randomUUID === "function") {
    return cryptoObj.randomUUID();
  }
  if (cryptoObj && typeof cryptoObj.getRandomValues === "function") {
    const bytes = new Uint8Array(16);
    cryptoObj.getRandomValues(bytes);
    bytes[6] = (bytes[6]! & 0x0f) | 0x40;
    bytes[8] = (bytes[8]! & 0x3f) | 0x80;
    const hex = [...bytes].map((b) => b.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }
  return `turn-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

/** Send steering guidance to an actively running turn via `POST /v2/turns/{tid}/steer`. */
export async function steerTurn(
  turnId: string,
  text: string,
): Promise<{ steered: boolean; turn_id: string }> {
  const res = await v2<{ steered: boolean; turn_id: string }>(
    `/v2/turns/${encodeURIComponent(turnId)}/steer`,
    { method: "POST", body: { text } },
  );
  return res.data;
}

/** Surface an inline steer action button on a message bubble after `409 turn_active`. */
function renderSteerOption(
  bubbleWrap: HTMLElement,
  activeTurnId: string,
  steerText: string,
  onSteered: () => void,
): void {
  const bar = el("div", "steer-offer");
  const label = el(
    "span",
    "steer-offer-text",
    LANG === "zh" ? "当前轮次仍在运行，可改为中途引导：" : "A turn is currently running:",
  );
  const btn = el(
    "button",
    "steer-offer-btn outline-btn small",
    LANG === "zh" ? "作为引导发送" : "Send as steer",
  ) as HTMLButtonElement;
  btn.type = "button";
  btn.onclick = async () => {
    btn.disabled = true;
    try {
      await steerTurn(activeTurnId, steerText);
      bar.remove();
      bubbleWrap.classList.remove("cancelled");
      delete bubbleWrap.dataset.sendState;
      onSteered();
      hint(LANG === "zh" ? "已发送引导消息" : "Steering guidance sent");
    } catch (err) {
      btn.disabled = false;
      hint(t("toast.sendFailed", apiErrorText(err)), true);
    }
  };
  bar.appendChild(label);
  bar.appendChild(btn);
  bubbleWrap.appendChild(bar);
}

/**
 * The single preparation owner. app.js keeps this on `S._sendPreparing`; here
 * it is module state because nothing outside this chain may read or clear it.
 */
type SendPreparation = {
  frameId: string | null;
  projectId: string | null;
  openGen: number;
};

let sendPreparing: SendPreparation | null = null;

/** Barrier answer: `waitForPendingUploads`, or the stall timer's refusal. */
type UploadBarrierResult = {
  ok: boolean;
  frameId: string | null;
  failures: UploadResult[];
  stalled?: boolean;
};

function annotationId(an: Annotation | null | undefined): string {
  return String((an && (an.id || an.annotation_id)) || "");
}

function openAnnotations(): Annotation[] {
  const fn = callLane("openAnnotations");
  if (Array.isArray(fn)) return fn as Annotation[];
  return ((annotations.value || []) as Annotation[]).filter((x) => x.status === "open");
}

function setLocalAnnotationStatus(ids: string[], status: string): void {
  const wanted = new Set((ids || []).filter(Boolean));
  if (!wanted.size) return;
  annotations.value = ((annotations.value || []) as Annotation[]).map((an) =>
    wanted.has(annotationId(an)) ? { ...an, status } : an,
  );
}

/** Annotations are local drafts only in v1.0 (no server GET/POST/DELETE). */
async function loadAnnotationsLocal(_fid: string): Promise<boolean> {
  callLane("updateAnnotBadge");
  return true;
}

export function annotAttachment(anns: Annotation[]): HTMLElement {
  const box = el("div", "annot-attach");
  box.appendChild(iconEl("message-square", 13));
  box.appendChild(el("span", "annot-attach-t", t("annot.attachCount", anns.length)));
  const list = el("div", "annot-attach-list");
  anns.forEach((an) => {
    const r = el("div", "annot-attach-row");
    r.appendChild(el("span", "annot-attach-pin", String(an.number)));
    r.appendChild(el("span", "annot-attach-file", an.artifact_name || "artifact"));
    r.appendChild(el("span", "annot-attach-body", "· " + (an.body || "")));
    list.appendChild(r);
  });
  box.appendChild(list);
  return box;
}

function mintAdmissionId(): string {
  const bytes = new Uint8Array(16);
  const cryptoObj =
    (globalThis as { crypto?: Crypto }).crypto ||
    (typeof window !== "undefined" ? window.crypto : undefined);
  if (!cryptoObj || !cryptoObj.getRandomValues) {
    // app.js throws here rather than mint a non-CSPRNG id: 128 bits from the
    // platform CSPRNG is the requirement, because this keys a claim on the
    // user's own unpublished comments and has to survive collision across
    // sessions and restarts. A timestamp is neither random nor unique -- two
    // tabs in the same millisecond produce the same one.
    throw new Error("admission id requires crypto.getRandomValues");
  }
  cryptoObj.getRandomValues(bytes);
  return "resv-" + [...bytes].map((b) => b.toString(16).padStart(2, "0")).join("");
}

/** How long an unanswered POST /turns keeps its optimistic bubble protected. */
export const SUBMISSION_GRACE_MS = 5000;

export async function send(
  text?: string | null,
  opts?: { execute?: boolean; thinking?: boolean | null },
): Promise<void> {
  text = (text || "").trim();
  opts = opts || {};
  if (composerModelChoicePending()) {
    hint(modelT("model.session.pending"), false, true);
    return;
  }
  const anns = openAnnotations();
  const structuredRefs = serializeComposerStructuredRefs();
  if (!text && !anns.length && !structuredRefs.length) return;
  const composerAtStart = $("#composer") as HTMLTextAreaElement | null;
  const composerDraft = composerAtStart ? composerAtStart.value : "";
  const sourceFrameId = currentId.value || null;
  const sourceProjectId = effProject() || project.value || null;
  const sourceOpenGen = _openGen.value || 0;
  const activePreparation = sendPreparing;
  if (
    activePreparation &&
    activePreparation.frameId === sourceFrameId &&
    activePreparation.projectId === sourceProjectId &&
    activePreparation.openGen === sourceOpenGen
  ) {
    hint(t("upload.pendingSend"), false, true);
    return;
  }
  const preparation: SendPreparation = {
    frameId: sourceFrameId,
    projectId: sourceProjectId,
    openGen: sourceOpenGen,
  };
  sendPreparing = preparation;
  const sendProjectId = sourceProjectId;
  let skillDirective = "";
  const skillCandidates: string[] = [];
  text.replace(/(^|\s)\/([A-Za-z0-9][\w:-]*)/g, (m, _p, nm: string) => {
    if (!skillCandidates.includes(nm)) skillCandidates.push(nm);
    return m;
  });
  if (skillCandidates.length) {
    try {
      const cat = await loadSkillsCatalog();
      const names = new Set((cat || []).map((s) => String(s.name).toLowerCase()));
      const hits = skillCandidates.filter((nm) => names.has(nm.toLowerCase()));
      if (hits.length) {
        skillDirective = "\n\n" + hits.map((n) => t("skill.invokeDirective", n)).join("\n");
      }
    } catch {
      /* catalog is advisory */
    }
  }
  let dispatchFrameId = sourceFrameId;
  let dispatchCreation: UploadCreation | null = null;
  let dispatchOpenGen = sourceOpenGen;
  try {
    // Catalog preflight can be cold. A draft and its pinned annotations belong
    // to the composer that started this function, not whichever session is
    // visible after that await (including an A→B→A same-id ABA switch, which
    // is the whole reason the generation is captured alongside the id).
    if (
      currentId.value !== sourceFrameId ||
      (_openGen.value || 0) !== sourceOpenGen ||
      (effProject() || project.value || null) !== sourceProjectId
    ) {
      return;
    }
    // Upload and send share the same first-session creation promise. Without
    // that single flight, selecting a file and pressing Enter can create two
    // frames and bind the bytes and message to different workspaces.
    if (!dispatchFrameId) {
      // A failed initial upload has no frame to bind to because creating that
      // frame may itself have failed. Refuse THIS Enter so it cannot silently
      // create a clean frame and ask the agent to list files that never
      // arrived -- then consume the failure, the same policy as the bound path
      // below. Left latched, every later Enter in this project's empty
      // composer (plain text included) was refused with the stale upload
      // error until the user re-attached.
      const priorFailure = [...UPLOAD_STATE.failures].find((failure) =>
        uploadFailureMatches(failure, null, sendProjectId),
      );
      if (priorFailure) {
        const failed = priorFailure.results && priorFailure.results[0];
        hint(t("upload.failed", apiErrorText(failed && failed.error)), true);
        [...UPLOAD_STATE.failures].forEach((previous) => {
          if (uploadFailureMatches(previous, null, sendProjectId)) {
            UPLOAD_STATE.failures.delete(previous);
          }
        });
        return;
      }
      dispatchCreation = createUploadSession(sendProjectId);
      dispatchFrameId = await dispatchCreation;
      // The shared creation adopts the frame it created and opens it
      // (loadSessions + openConversation) AFTER publishing the id. Dispatching
      // before that finished let openConversation's reset -- closeTurnTicket,
      // enableComposer(true), a hidden Stop, a wiped #messages and a bumped
      // _openGen -- land in the middle of the turn this send had just
      // started; with an attachment in flight the bump made the guard below
      // drop the message silently. Wait for the opening, so the generation
      // captured next is the one the conversation will keep.
      await dispatchCreation.opened;
    }
    dispatchOpenGen = _openGen.value || 0;
    // This is the LAST await before the message POST. A FileReader/upload
    // batch that starts during any earlier preflight is therefore included;
    // after this barrier JavaScript runs synchronously through fetch().
    // Announce the wait before taking it. This barrier can span a real upload,
    // and an unexplained pause is indistinguishable from a broken Send.
    if (pendingUploadsFor(dispatchFrameId, sendProjectId, dispatchCreation).length) {
      hint(t("upload.pendingSend"), false, true);
    }
    let stallTimer: ReturnType<typeof setTimeout> | undefined;
    const uploadReady = await Promise.race<UploadBarrierResult>([
      waitForPendingUploads(dispatchFrameId, sendProjectId, dispatchCreation),
      // A hung /uploads must not pin the composer forever. Refusing rather
      // than proceeding keeps the barrier's guarantee -- bytes never silently
      // trail the turn that talks about them -- while `finally` below releases
      // the preparation latch so the next Enter is live again.
      new Promise<UploadBarrierResult>((resolve) => {
        stallTimer = setTimeout(
          () => resolve({ ok: false, stalled: true, frameId: dispatchFrameId, failures: [] }),
          UPLOAD_WAIT_LIMIT_MS,
        );
      }),
    ]);
    clearTimeout(stallTimer);
    if (uploadReady.stalled) {
      hint(t("upload.stalled"), true);
      return;
    }
    if (!uploadReady.ok) {
      const failure = uploadReady.failures[0];
      hint(t("upload.failed", apiErrorText(failure && failure.error)), true);
      // Reported once, then consumed. The refusal exists so this Enter cannot
      // ask the agent about bytes that never arrived -- it was never meant to
      // outlive the warning. Left latched, every later Enter in this
      // conversation returned here, so abandoning the attachment cost the user
      // their composer for the rest of the session.
      [...UPLOAD_STATE.failures].forEach((previous) => {
        if (uploadFailureMatches(previous, dispatchFrameId, sendProjectId)) {
          UPLOAD_STATE.failures.delete(previous);
        }
      });
      return;
    }
    // Navigation while preparation was in flight changes who owns the
    // composer. Never send the old draft into the newly opened conversation.
    if (
      !dispatchFrameId ||
      currentId.value !== dispatchFrameId ||
      (_openGen.value || 0) !== dispatchOpenGen
    ) {
      return;
    }
  } catch (error) {
    hint(t("toast.sendFailed", apiErrorText(error)), true);
    return;
  } finally {
    if (sendPreparing === preparation) sendPreparing = null;
  }
  // Unreachable: the guard closing the barrier above already returned when
  // there is no dispatch frame. It is here so the pinned id is a `string` for
  // every use below, where reading `currentId` again is the bug being fixed.
  if (!dispatchFrameId) return;
  // A choice may have started during the upload/catalog/session preflight.
  // Keep the draft and annotations until that configuration is saved.
  if (composerModelChoicePending()) {
    hint(modelT("model.session.pending"), false, true);
    return;
  }
  // Fold open local draft pins directly into outgoing message text (no server reservation).
  const annIds = anns.map((x) => annotationId(x)).filter(Boolean);
  const g = $(".generated");
  if (g) g.remove();
  const es = $(".empty-session");
  if (es) es.remove();
  const confirmHistorySubmission = beginHistorySubmission();
  const w = el("div", "msg user");
  const b = el("div", "bubble");
  b.textContent = text ||
    (anns.length
      ? t("send.imageAnnotationFallback")
      : structuredRefs.map((ref) => ref.filename || ref.artifact_id).join(", "));
  w.appendChild(b);
  if (anns.length) w.appendChild(annotAttachment(anns));
  const host = $("#messages");
  if (host) host.appendChild(w);
  down(true);
  let payload = foldAnnotationsIntoMessage(
    text,
    anns.map((an, idx) => ({
      number: Number(an.number) || idx + 1,
      artifact_name: an.artifact_name,
      body: an.body || "",
    })),
  );
  if (skillDirective) payload += skillDirective;
  const sawRunningAtDispatch = running.value;
  const turnTicketToken = sawRunningAtDispatch ? null : openTurnTicket();
  if (!sawRunningAtDispatch) {
    running.value = true;
    enableComposer(false);
    setCancelHidden(false);
    hint(t("toast.running"), false, true);
  }
  const composer = $("#composer") as HTMLTextAreaElement | null;
  if (composer && composer.value === composerDraft && composerDraft.trim() === text) composer.value = "";
  grow();
  const attachmentPaths = structuredRefs
    .map((ref) => ref.filename || "")
    .filter((p) => p.length > 0);
  if (structuredRefs.length) clearComposerStructuredRefs();
  renderComposerRefChips();
  if (annIds.length) {
    setLocalAnnotationStatus(annIds, "pending");
    callLane("refreshAllStages");
    callLane("updateAnnotBadge");
  }
  // Guarantee this client is subscribed BEFORE the POST spawns the turn.
  sub(dispatchFrameId);
  const model = typeof defaultModelName.value === "string" && defaultModelName.value.trim()
    ? defaultModelName.value.trim()
    : null;
  const turnOptions = getOutgoingTurnOptions();
  const effort = (turnOptions.effort ?? null) as EffortLevel | null;
  const localThinking = composerThinkingForSend();
  const thinking =
    opts.thinking !== undefined
      ? opts.thinking
      : localThinking !== null
        ? localThinking
        : (turnOptions.thinking ?? null);
  const speed = turnOptions.speed ?? null;
  const idempotencyKey = mintTurnIdempotencyKey();
  const turnBody: TurnCreateExtended = {
    text: payload,
    ...(attachmentPaths.length ? { attachments: attachmentPaths } : {}),
    ...(model ? { model } : {}),
    ...(effort ? { effort } : {}),
    ...(thinking !== null && thinking !== undefined ? { thinking } : {}),
    ...(speed ? { speed } : {}),
  };
  try {
    const res = await v2<TurnRow>(
      `/v2/sessions/${encodeURIComponent(dispatchFrameId)}/turns`,
      {
        method: "POST",
        idempotencyKey,
        body: turnBody,
      },
    );
    const turn = res.data;
    confirmHistorySubmission();
    if (turn?.id) w.dataset.executionId = String(turn.id);
    const accepted = {
      request_id: turn?.client_key || idempotencyKey,
      execution_id: turn?.id,
      queue_position: 0,
    };
    if (!acceptTurnTicket(turnTicketToken, accepted)) retireTurnTicket(turnTicketToken);
    if (annIds.length) {
      clearLocalAnnotationDrafts();
      void loadAnnotationsLocal(dispatchFrameId);
      callLane("refreshAllStages");
      callLane("updateAnnotBadge");
    }
    void (mintAdmissionId);
  } catch (e) {
    const status = e instanceof ApiError ? e.status : Number((e as { status?: number })?.status || 0);
    const code = e instanceof ApiError ? e.code : String((e as { code?: string })?.code || "");
    const refused = Number.isInteger(status) && status >= 400;
    const onDispatchFrame = (): boolean => currentId.value === dispatchFrameId;
    if (refused) confirmHistorySubmission();
    else {
      setTimeout(() => {
        confirmHistorySubmission();
        if (currentId.value === dispatchFrameId && (_openGen.value || 0) === dispatchOpenGen) {
          callLane("alignHistoryAfterTurn", dispatchFrameId, dispatchOpenGen);
        }
      }, SUBMISSION_GRACE_MS);
    }
    if (annIds.length) {
      setLocalAnnotationStatus(annIds, refused ? "open" : "pending");
      callLane("refreshAllStages");
      callLane("updateAnnotBadge");
    }
    if (status === 409 && code === "turn_active") {
      const detail = e instanceof ApiError ? e.detail : (e as { detail?: Record<string, unknown> })?.detail;
      const activeTurnId =
        (typeof detail?.active_turn_id === "string" && detail.active_turn_id) ||
        (pendingExecutionId.value ? String(pendingExecutionId.value) : "");
      if (ownsTurnTicket(turnTicketToken)) retireTurnTicket(turnTicketToken);
      if (activeTurnId) {
        renderSteerOption(w, activeTurnId, payload, () => {
          if (currentId.value === dispatchFrameId && (_openGen.value || 0) === dispatchOpenGen) {
            resumeWatch(dispatchFrameId, dispatchOpenGen);
          }
        });
        hint(
          LANG === "zh"
            ? "当前有进行中的轮次，点击“作为引导发送”可中途补充"
            : "A turn is active — choose Send as steer to guide it",
          false,
          true,
        );
      } else {
        if (onDispatchFrame()) settleRefusedBubble(w, text);
        hint(t("toast.sendFailed", apiErrorText(e)), true);
      }
      return;
    }
    if (isEnvironmentReadinessError(e)) {
      await refreshEnvironmentStatus();
      if (_environmentStatusRefreshFailed.value) {
        standardProfileReadiness.value = unavailableReadinessSnapshot();
        renderEnvironmentReadinessBanner();
      }
      if (onDispatchFrame()) settleRefusedBubble(w, text);
      if (ownsTurnTicket(turnTicketToken)) turnDone("failed");
      if (onDispatchFrame()) {
        callLane("openCust", "compute");
        hint(t("environment.readiness.sendBlocked"), true);
      }
      void loadSessions();
      return;
    }
    const notAdmitted = refused && status < 500;
    if (notAdmitted && onDispatchFrame()) settleRefusedBubble(w, text);
    const lasting = t("toast.sendFailed", apiErrorText(e));
    if (ownsTurnTicket(turnTicketToken)) turnDone("failed");
    else if (!notAdmitted) w.classList.add("cancelled");
    if (onDispatchFrame()) {
      hint(lasting, true);
      if (code === "model_profile_needs_key" || code === "model_profile_needs_active" || code === "no_provider") {
        callLane("openCust", "models");
      }
    }
    void loadSessions();
    return;
  }
  if (currentId.value === dispatchFrameId && (_openGen.value || 0) === dispatchOpenGen) {
    resumeWatch(dispatchFrameId, dispatchOpenGen);
  }
  void loadSessions();
}

/** Feature-local copy: `i18n/en.ts` / `zh.ts` are generated extracts of app.js. */
const REBIND_COPY: Record<"en" | "zh", Record<"unbound" | "backfilled", string>> = {
  en: {
    unbound: "No model profile is active: this session now runs on the daemon's global configuration",
    backfilled: "Re-bound to the saved model profile this session's model matches",
  },
  zh: {
    unbound: "当前没有启用的模型配置：该会话改为使用守护进程的全局配置运行",
    backfilled: "已改绑到与该会话模型匹配的已保存模型配置",
  },
};

type RebindReason = "moved" | "keyless" | "unreadable" | "ambiguous" | "unusable";

/** Feature-local copy: every refusal a re-bind answers, in its own words. */
const REBIND_CONFIRM_COPY: Record<"en" | "zh", Record<RebindReason, string>> = {
  en: {
    moved:
      "The model profile this session was pinned to now names a different provider or endpoint, so its key is not sent to the earlier configuration. Re-bind the session to the active configuration and continue?",
    keyless:
      "The model profile this session was pinned to has no usable API key. Re-bind the session to the active configuration and continue? (Cancel to add the key in Customize → Models instead.)",
    unreadable:
      "The model configuration this session was pinned to could not be read. Re-bind it to the active configuration and continue?",
    ambiguous:
      "More than one saved model profile matches the model this session used, so which one it ran under is unknown. Re-bind it to the active configuration and continue?",
    unusable:
      "The model configuration this session was pinned to is no longer usable. Re-bind it to the active configuration and continue?",
  },
  zh: {
    moved:
      "该会话固定的模型配置现在指向不同的提供商或端点，因此其密钥不会发往原先的配置。是否将该会话改绑到当前启用的配置以继续？",
    keyless:
      "该会话固定的模型配置没有可用的 API 密钥。是否将该会话改绑到当前启用的配置以继续？（取消后可在 自定义 → 模型 中添加密钥。）",
    unreadable: "无法读取该会话固定的模型配置。是否改绑到当前启用的配置以继续？",
    ambiguous:
      "有多个已保存的模型配置与该会话使用的模型匹配，无法确定它当时使用的是哪一个。是否改绑到当前启用的配置以继续？",
    unusable: "该会话固定的模型配置已不可用。是否改绑到当前启用的配置以继续？",
  },
};

/**
 * The re-bind prompt for a `model_revision_unavailable` /
 * `model_revision_ambiguous` refusal. One sentence -- "no longer exists" --
 * was shown for all of them, including a profile that still exists and only
 * moved to another provider or endpoint (the SEC-2 scope mismatch). The codes
 * are shared, so the server's message picks the reason; "no longer exists"
 * is kept for the refusal that says exactly that.
 */
export function rebindConfirmText(error: unknown): string {
  const rec = error && typeof error === "object" ? (error as { code?: unknown; message?: unknown }) : null;
  const code = String((rec && rec.code) || "");
  const message = String((rec && rec.message) || "").toLowerCase();
  const copy = REBIND_CONFIRM_COPY[LANG === "zh" ? "zh" : "en"];
  if (code === "model_revision_ambiguous") return copy.ambiguous;
  if (message.includes("different provider or endpoint")) return copy.moved;
  if (message.includes("credential is not available")) return copy.keyless;
  if (message.includes("could not be read")) return copy.unreadable;
  if (message.includes("no longer exists")) return t("model.rebind.confirm");
  return copy.unusable;
}

/**
 * What `POST /frames/{id}/model-binding` actually did. "Re-bound to the active
 * model configuration" was shown for every 200, including `{bound: false}`
 * from a daemon with no active profile -- a re-bind that bound nothing.
 */
export function rebindDoneText(answer: unknown): string {
  const raw = answer && typeof answer === "object" ? (answer as { binding?: unknown }).binding : null;
  const binding = raw && typeof raw === "object" ? (raw as Record<string, unknown>) : null;
  const copy = REBIND_COPY[LANG === "zh" ? "zh" : "en"];
  if (binding?.bound === false) return copy.unbound;
  if (binding?.backfilled === true) return copy.backfilled;
  return t("model.rebind.done");
}

/** Feature-local copy for a refused message the composer could not take back. */
const NOT_SENT_COPY: Record<"en" | "zh", string> = {
  en: "Not sent: the server refused this message and the composer already held new text, so it stays here to copy",
  zh: "未发送：服务器拒绝了这条消息，而输入框里已有新内容，因此原文保留在这里以便复制",
};

/**
 * Put a refused message's text back, unless something new was typed since.
 * True when nothing of the refused text is lost: it went back into an empty
 * composer, or there was no text to keep (an annotation-only send).
 */
function restoreDraft(text: string): boolean {
  if (!text) return true;
  const box = $("#composer") as HTMLTextAreaElement | null;
  if (!box) return false;
  const restored = !box.value.trim();
  if (restored) box.value = text;
  grow();
  renderComposerRefChips();
  return restored;
}

/**
 * A refusal stores nothing, so the refused text must survive somewhere the
 * user can reach. Only a text that went back into the composer lets the
 * optimistic bubble go; otherwise the bubble is the last copy and stays,
 * marked not sent (the pre-existing `.msg.user.cancelled` style).
 */
function settleRefusedBubble(w: HTMLElement, text: string): void {
  if (restoreDraft(text)) {
    w.remove();
    return;
  }
  w.classList.add("cancelled");
  w.dataset.sendState = "not-sent";
  w.title = NOT_SENT_COPY[LANG === "zh" ? "zh" : "en"];
}

type ComposerDispatch = (text: string) => unknown;

/**
 * Bind the composer keydown and the two mode toggles. `main.tsx` calls this
 * right after `render(<App/>)`, the same post-render slot as `bootChrome()`:
 * `installSend()` runs at module import, before Shell has rendered
 * `#composer`, so it stays DOM-free (the F-17 `bootArtifacts` /
 * `finishArtifactsBoot` split). Idempotent through the `data-send-bound`
 * markers; the Enter handler is delegated on the document root so a
 * re-created textarea needs no rebind. `dispatch` is a seam for tests;
 * production dispatches `send`.
 */
export function bindComposer(dispatch: ComposerDispatch = send): void {
  if (typeof document === "undefined") return;
  const planToggle = document.getElementById("plan-toggle");
  if (planToggle && !planToggle.dataset.sendBound) {
    planToggle.dataset.sendBound = "1";
    planToggle.onclick = () => {
      planMode.value = !planMode.value;
      if (planMode.value) {
        exploreMode.value = false;
        document.getElementById("explore-toggle")?.classList.remove("on");
      }
      planToggle.classList.toggle("on", planMode.value);
      hint(planMode.value ? t("plan.toggle.on") : "");
    };
  }
  const exploreToggle = document.getElementById("explore-toggle");
  if (exploreToggle && !exploreToggle.dataset.sendBound) {
    exploreToggle.dataset.sendBound = "1";
    exploreToggle.onclick = () => {
      exploreMode.value = !exploreMode.value;
      if (exploreMode.value) {
        planMode.value = false;
        document.getElementById("plan-toggle")?.classList.remove("on");
      }
      exploreToggle.classList.toggle("on", exploreMode.value);
      hint(exploreMode.value ? t("explore.toggle.on") : "");
    };
  }
  const sendBtn = document.getElementById("send-btn");
  if (sendBtn && !sendBtn.dataset.sendBound) {
    sendBtn.dataset.sendBound = "1";
    const label = () => {
      const text = sendCopy("send");
      sendBtn.title = text;
      sendBtn.setAttribute("aria-label", text);
    };
    label();
    onLanguageChange(label);
  }
  // Delegated on the document root, not on the node: a re-created #composer
  // (a keyed or conditional subtree, a second render()) keeps its Enter
  // handler with nothing to rebind. Bubble phase, so the autocomplete's
  // capture listener on the node still shields it with
  // stopImmediatePropagation while ac.open or a file search is in flight.
  const root = document.documentElement;
  if (root && !root.dataset.sendBound) {
    root.dataset.sendBound = "1";
    // One dispatch at a time, for Enter and the send button alike. send()
    // clears the composer only after its first awaits (POST /frames on a
    // fresh session, the skills catalog for a /skill token), so a held or
    // double Enter inside that window would create a second session and send
    // the same text twice.
    let inFlight: Promise<unknown> | null = null;
    const dispatchComposer = (text: string): void => {
      if (inFlight) {
        // Dropping the request is right -- one dispatch at a time -- but
        // dropping it SILENTLY is the "dead composer" this branch's own
        // preparation latch exists to explain. `send()`'s hint can never fire
        // from here because the dispatch it guards never happens, so say the
        // same thing at the point that actually swallowed it, and only when a
        // pending upload is the reason.
        if (pendingUploadsFor(currentId.value || null, effProject() || project.value || null, null).length) {
          hint(t("upload.pendingSend"), false, true);
        }
        return;
      }
      const pending = Promise.resolve(dispatch(text));
      inFlight = pending;
      void pending.finally(() => {
        if (inFlight === pending) inFlight = null;
      });
    };
    // Synthetic input on a replacement composer also reaches capture, even if
    // the caller used Event("input") without bubbling or the shell has rebound.
    root.addEventListener("input", (event) => {
      const target = event.target as HTMLTextAreaElement | null;
      if (target?.id !== "composer" || event.isTrusted) return;
      grow();
      renderComposerRefChips();
    }, true);
    root.addEventListener("keydown", (e) => {
      const c = e.target as HTMLTextAreaElement | null;
      if (!c || c.id !== "composer") return;
      if (e.isComposing || e.keyCode === 229) return;
      const ac = (globalThis as { ac?: { open?: boolean } }).ac;
      if ((ac && ac.open) || acPending()) return;
      if (e.key !== "Enter" || e.shiftKey) return;
      e.preventDefault();
      dispatchComposer(c.value);
    });
    // Keep focus in the composer on a send-button press. Its blur cancels an
    // in-flight @ search, and blur runs before click (mousedown -> blur -> click).
    root.addEventListener("mousedown", (e) => {
      const target = e.target as { closest?: (selector: string) => unknown } | null;
      if (target && typeof target.closest === "function" && target.closest("#send-btn")) e.preventDefault();
    });
    // The round send button beside the model picker (Shell.tsx #send-btn).
    root.addEventListener("click", (e) => {
      const target = e.target as { closest?: (selector: string) => unknown } | null;
      if (!target || typeof target.closest !== "function" || !target.closest("#send-btn")) return;
      const c = document.getElementById("composer") as HTMLTextAreaElement | null;
      if (!c) return;
      e.preventDefault();
      if (acHoldSend()) return;
      dispatchComposer(c.value);
      if (typeof c.focus === "function") c.focus();
    });
  }
}
