import { beginNavigation, resetSessionDirectory } from "../sessions/navigation";
/**
 * Generation-scoped history reads. Navigation isolates sessions; background
 * reloads retain confirmed content until an off-DOM, framed render is ready.
 * Recovery is GET-only and reports messages, steps and run state separately.
 */

import { isReady } from "../../compat/stub";
import { syncMessagesReadingNav } from "../md/reading-nav";
import { historyT as t } from "./copy";
import { _tbl, dockArtifact, _projArtFor, _editing } from "../../stores/artifacts";
import {
  _liveCell,
  cells,
  execSources,
  kernelFilter,
  kernels,
  lineage,
  liveCells,
  _lineageFor,
  variableInspector,
} from "../../stores/notebook";
import {
  _openGen,
  historyLoad,
  historyContent,
  historyMutation,
  historyUnconfirmed,
  openedFrameId,
  resetHistorySubmissions,
  type HistoryLoadResult,
  _msgEarlierLoading,
  _titleName,
  annotations,
  currentId,
  feedback,
  msgCursor,
  msgHasEarlier,
  project,
  sessions,
  sessionsLoading,
  foldersLoading,
} from "../../stores/session";
import {
  permCards,
  planPending,
  planPendingTurn,
  planReady,
  planStatus,
  running,
  stepEls,
  stream as liveStream,
  _resumeTimer,
  _seqSeen,
  _streamEpoch,
  _replayGap,
} from "../../stores/stream";
import {
  _branchActionLoading,
  _branchConversationTimer,
  _recoveryActionLoading,
  _timelineHistoryLoading,
  _timelineHistoryReq,
  _timelineRestoreFocusGroupId,
  _timelineView,
  _workbenchLoading,
  _workbenchReq,
  _workbenchTimer,
  actionTimeline,
  actionTimelineSelectedBranchId,
  actionTimelineSelectedGroupId,
  branchState,
  branchUndo,
  computeStatus,
  contextState,
  delegationState,
  executionIdentity,
  executionQueue,
  recoveryActions,
  recoveryState,
  securityState,
  workbenchErrors,
} from "../../stores/timeline";
import { activeTab, openTabs, provMode } from "../../stores/ui";
import {
  isRightDockCollapsed,
  renderDockTabs,
  resetDeferredDockLoads,
  showDockPane,
} from "../artifacts/ui";
import { resetNotebookCellCaches } from "../notebook/chrome";
import { invalidateKernelCache } from "../notebook/kernel";
import { renderPlanCard } from "../send/plan";
import { closeTurnTicket, resumeWatch } from "../send/ticket";
import { failureHint, lastTerminalFailure } from "../send/turn";
import {
  destroyActionTimelineView,
  renderActionTimeline,
  resetComputeTasks,
} from "../timeline/island";
import { hint } from "../sessions/chrome";
import { refreshComputeStatus } from "../sessions/compute";
import { showWorkspace } from "../sessions/dashboard";
import {
  enableComposer,
  framePath,
  isMobile,
  navURL,
  setSidebar,
  setTitle,
  showConv,
} from "../sessions/dom";
import { loadSessions, renderSessions } from "../sessions/load";
import { projName, renderProjMenu } from "../sessions/projects";
import { sub, unsub } from "../ws/connect";
import {
  apiGet,
  fetchRecentMessages,
  fetchRecentSteps,
  INITIAL_MESSAGE_PAGE_SIZE,
  INITIAL_STEP_PAGE_SIZE,
  uniqueMessages,
} from "./fetch";
import { clearHistoryHostForPendingOpen, isRichDomHost, removeHistorySkeleton } from "./skeleton";
import { ensureMessageDom, messagesHost } from "./dom";
import {
  cancelFramedRender,
  foldTurnProcessNodes,
  interleaveHistory,
  renderEmptySession,
  renderHistoryItem,
  scheduleFramedRender,
  type StoredMessage,
} from "./list";
import { ApiError } from "../sessions/api";
import {
  CHUNKED_RENDER_THRESHOLD,
  RENDER_CHUNK_SIZE,
  yieldToMain,
} from "../sessions/messages";
import { down, updateJumpPill } from "./scroll";
import { closeOpenResearchSources } from "./research";
import { flushRender, type LiveStream } from "./stream";

function callLane(name: string, ...args: unknown[]): unknown {
  const fn = (globalThis as Record<string, unknown>)[name];
  if (!isReady(fn)) return undefined;
  return (fn as (...a: unknown[]) => unknown)(...args);
}

function hideCancel(): void {
  try {
    const btn = document.getElementById("cancel-btn");
    if (btn) btn.classList.add("hidden");
  } catch {
    /* tests have no document */
  }
}

function resetSessionScoped(): void {
  // The overlay belongs to a message of the session being left; closing it
  // here replaces the old document.body MutationObserver sentinel.
  closeOpenResearchSources();
  liveStream.value = null;
  running.value = false;
  msgCursor.value = null;
  msgHasEarlier.value = false;
  _msgEarlierLoading.value = false;
  cells.value = [];
  kernels.value = [];
  liveCells.value = [];
  _liveCell.value = null;
  dockArtifact.value = null;
  callLane("resetViewerSessionUi");
  kernelFilter.value = null;
  actionTimeline.value = null;
  // C2: a session switch must not keep the previous session's remote tasks.
  resetComputeTasks();
  actionTimelineSelectedGroupId.value = null;
  actionTimelineSelectedBranchId.value = null;
  executionQueue.value = null;
  executionIdentity.value = null;
  recoveryState.value = null;
  recoveryActions.value = null;
  delegationState.value = null;
  execSources.value = null;
  branchState.value = null;
  branchUndo.value = null;
  contextState.value = null;
  securityState.value = null;
  workbenchErrors.value = {};
  _timelineHistoryReq.value = (_timelineHistoryReq.value || 0) + 1;
  _timelineHistoryLoading.value = null;
  _recoveryActionLoading.value = null;
  _branchActionLoading.value = null;
  _timelineRestoreFocusGroupId.value = null;
  variableInspector.value = {
    language: "python",
    results: {},
    loading: null,
    error: "",
    request: 0,
  };
  if (_workbenchTimer.value != null) {
    clearTimeout(_workbenchTimer.value as ReturnType<typeof setTimeout>);
  }
  _workbenchReq.value = (_workbenchReq.value || 0) + 1;
  _workbenchLoading.value = null;
  _tbl.value = {};
  openTabs.value = [];
  activeTab.value = "notebook";
  provMode.value = false;
  lineage.value = null;
  _lineageFor.value = null;
  stepEls.value = Object.create(null);
  permCards.value = Object.create(null);
  planReady.value = null;
  planStatus.value = null;
  planPending.value = false;
  planPendingTurn.value = null;
  computeStatus.value = null;
  annotations.value = [];
  _editing.value = null;
  // Destroyed before it is dropped: its document keydown listener and its
  // ResizeObserver can only be released through the view object itself.
  destroyActionTimelineView();
  _timelineView.value = null;
}

/**
 * A same-frame reset (branch activate/revert/undo) keeps the dock on the pane
 * the user was using and repaints it. The reset closes every artifact tab, so
 * only the built-in panes can be kept. Switching `activeTab` to the Notebook
 * without touching the DOM left the Timeline on screen frozen: its renders are
 * all gated on `activeTab === "timeline"`.
 */
function keepDockPane(tab: string): void {
  const pane = tab === "timeline" || tab === "files" ? tab : "notebook";
  activeTab.value = pane;
  renderDockTabs();
  showDockPane(pane);
  if (pane === "timeline") renderActionTimeline();
  else if (pane === "notebook") callLane("renderNotebook");
}

const incomplete = (): HistoryLoadResult => ({
  messagesLoaded: false, stepsLoaded: false, runStateLoaded: false, superseded: false,
});
const obsolete = (): HistoryLoadResult => ({ ...incomplete(), superseded: true });
const current = (fid: string, gen: number): boolean => currentId.value === fid && _openGen.value === gen;

const STEP_WINDOW_PAD_MS = 60_000;
const loadedStepWindowStart = new Map<string, number | null>();

export function getLoadedStepWindowStart(fid: string): number | null {
  return loadedStepWindowStart.get(fid) ?? null;
}

export function setLoadedStepWindowStart(fid: string, ts: number | null): void {
  if (ts == null) loadedStepWindowStart.delete(fid);
  else loadedStepWindowStart.set(fid, ts);
}

export function oldestMessageTimestampMs(msgs: Array<{ created_at?: unknown }>): number | null {
  let oldest = Infinity;
  for (const m of msgs) {
    const raw = m?.created_at;
    if (raw == null || raw === "") continue;
    const ts = typeof raw === "number" ? raw : new Date(String(raw)).getTime();
    if (Number.isFinite(ts) && ts > 0 && ts < oldest) oldest = ts;
  }
  return Number.isFinite(oldest) ? oldest : null;
}

async function fetchSteps(fid: string): Promise<Array<Record<string, unknown>>> {
  return fetchRecentSteps(fid, INITIAL_STEP_PAGE_SIZE);
}
async function fetchRunState(fid: string): Promise<{ running: boolean; status?: string }> {
  const raw = await apiGet(`/frames/${encodeURIComponent(fid)}/status`);
  if (!raw || typeof raw !== "object" || Array.isArray(raw) ||
      typeof (raw as { running?: unknown }).running !== "boolean" ||
      ("status" in raw && typeof raw.status !== "string")) {
    throw new ApiError({ error: "Invalid running state", code: "invalid_history_response" }, 200);
  }
  return raw as { running: boolean; status?: string };
}
function readError(error: unknown, fallback = "history.networkFailed"): string {
  const status = error instanceof ApiError ? error.status : 0;
  const key = status === 401 || status === 403 ? "history.authFailed"
    : status >= 500 ? "history.serviceUnavailable"
    : error instanceof ApiError ? "history.invalidResponse" : fallback;
  const detail = error instanceof Error && typeof error.message === "string"
    ? error.message.replace(/[\r\n]+/g, " ").slice(0, 180) : "";
  const id = error instanceof ApiError ? error.requestId.slice(0, 96) : "";
  return [t(key), detail, id ? `[${id}]` : ""].filter(Boolean).join(" ");
}

/** A previous successful empty read is not evidence for the new read. */
function removeEmptyHistoryDecoration(): void {
  messagesHost()?.querySelector?.(":scope > .empty-session")?.remove();
}

const SESSION_CACHE_MAX = 16;
type SessionHistorySnapshot = {
  messages: StoredMessage[];
  steps: Array<Record<string, unknown>>;
  feedback: Record<string, unknown>;
  cursor: unknown;
  hasEarlier: boolean;
  windowStartTs: number | null;
};
const sessionHistoryCache = new Map<string, SessionHistorySnapshot>();
let lastObservedOpenGen = 0;
let swrActivePaint: {
  fid: string;
  gen: number;
  snap: SessionHistorySnapshot;
  stagedSteps: Record<string, unknown>;
} | null = null;

function syncCacheGeneration(): void {
  const gen = _openGen.value;
  if (gen < lastObservedOpenGen) {
    sessionHistoryCache.clear();
    loadedStepWindowStart.clear();
    swrActivePaint = null;
  }
  lastObservedOpenGen = gen;
}

export function clearSessionHistoryCache(fid?: string): void {
  if (fid) {
    sessionHistoryCache.delete(fid);
    loadedStepWindowStart.delete(fid);
  } else {
    sessionHistoryCache.clear();
    loadedStepWindowStart.clear();
  }
  swrActivePaint = null;
}

function rememberSessionHistory(fid: string, snap: SessionHistorySnapshot): void {
  syncCacheGeneration();
  if (sessionHistoryCache.has(fid)) sessionHistoryCache.delete(fid);
  sessionHistoryCache.set(fid, snap);
  while (sessionHistoryCache.size > SESSION_CACHE_MAX) {
    const oldest = sessionHistoryCache.keys().next().value;
    if (oldest !== undefined) sessionHistoryCache.delete(oldest);
    else break;
  }
}

function sameField(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (typeof a === "string" || typeof b === "string" || a == null || b == null) {
    return false;
  }
  return JSON.stringify(a) === JSON.stringify(b);
}

function sameSnapshot(
  cached: SessionHistorySnapshot,
  nextMsgs: StoredMessage[],
  nextSteps: Array<Record<string, unknown>>,
  nextFeedback: Record<string, unknown>,
): boolean {
  if (cached.messages.length !== nextMsgs.length || cached.steps.length !== nextSteps.length) {
    return false;
  }
  for (let i = 0; i < nextMsgs.length; i++) {
    const a = cached.messages[i];
    const b = nextMsgs[i];
    if (
      a?.seq !== b?.seq ||
      a?.message_id !== b?.message_id ||
      !sameField(a?.review_status ?? null, b?.review_status ?? null) ||
      !sameField(a?.content ?? null, b?.content ?? null) ||
      !sameField(a?.research_trace ?? null, b?.research_trace ?? null) ||
      !sameField(a?.failure ?? null, b?.failure ?? null) ||
      !sameField(a?.cancelled ?? null, b?.cancelled ?? null) ||
      !sameField(a?.artifact_refs ?? null, b?.artifact_refs ?? null)
    ) {
      return false;
    }
  }
  for (let i = 0; i < nextSteps.length; i++) {
    const a = cached.steps[i];
    const b = nextSteps[i];
    if (a?.step_id !== b?.step_id || a?.seq !== b?.seq || a?.status !== b?.status) {
      return false;
    }
  }
  const aKeys = Object.keys(cached.feedback);
  const bKeys = Object.keys(nextFeedback);
  if (aKeys.length !== bKeys.length) return false;
  for (const k of aKeys) {
    if (cached.feedback[k] !== nextFeedback[k]) return false;
  }
  return true;
}

type RecoverOptions = { feedbackRead?: Promise<unknown>; rescoping?: boolean };

/** Prepare away from the live transcript; commit only a quiet, current read. */
async function loadHistory(
  fid: string,
  gen: number,
  opts?: RecoverOptions,
): Promise<HistoryLoadResult> {
  if (!current(fid, gen)) return obsolete();
  removeEmptyHistoryDecoration();
  const previous = historyLoad.value;
  const wasDeferred = previous?.fid === fid && previous.deferred;
  historyLoad.value = { ...incomplete(), fid, generation: gen, status: "loading", errors: {}, deferred: !!wasDeferred };
  const mutation = historyMutation.value;
  const seen = _seqSeen.value[fid];
  const epoch = _streamEpoch.value;
  const unchanged = (): boolean => current(fid, gen) && historyMutation.value === mutation &&
    _seqSeen.value[fid] === seen && _streamEpoch.value === epoch;
  const streamAtRead = liveStream.value;
  // Live notebook state at read time. A stopped read that still finds any of
  // it has missed the turn's terminal events, so it must finish their work.
  const liveAtRead = !!streamAtRead || (liveCells.value as unknown[]).length > 0 || !!_liveCell.value;
  const runStateRead = fetchRunState(fid);
  // A residual stream may have missed its terminal event. Read its status
  // first, then fetch a fresh transcript after the authoritative stopped
  // response; a parallel transcript could still precede the final write.
  const historyReady = streamAtRead ? runStateRead.then(() => {}, () => {}) : null;
  const [page, steps, runState, fbSettled] = await Promise.allSettled([
    historyReady ? historyReady.then(() => fetchRecentMessages(fid, INITIAL_MESSAGE_PAGE_SIZE)) : fetchRecentMessages(fid, INITIAL_MESSAGE_PAGE_SIZE),
    historyReady ? historyReady.then(() => fetchSteps(fid)) : fetchSteps(fid),
    runStateRead,
    opts?.feedbackRead ?? Promise.resolve(undefined),
  ]);
  if (!current(fid, gen)) return obsolete();
  if (opts?.feedbackRead) {
    if (fbSettled.status === "fulfilled") {
      const fb = fbSettled.value as { feedback?: Record<string, unknown> } | null;
      feedback.value = fb?.feedback || Object.create(null);
    } else if (opts.rescoping) {
      feedback.value = Object.create(null);
    }
  }
  const result = {
    messagesLoaded: page.status === "fulfilled",
    stepsLoaded: steps.status === "fulfilled",
    runStateLoaded: runState.status === "fulfilled",
    superseded: false,
  };
  const errors: Record<string, string> = {};
  if (page.status === "rejected") errors.messages = readError(page.reason);
  if (steps.status === "rejected") errors.steps = readError(steps.reason);
  if (runState.status === "rejected") errors.runState = readError(runState.reason);
  const cached = historyContent.value?.fid === fid ? historyContent.value : null;
  // Without identities ordinary WS text cannot be joined to a REST tail.
  // Keep the confirmed DOM and the live stream until a stopped, unchanged GET.
  const stopped = runState.status === "fulfilled" && runState.value.running === false;
  const orphanedStream = (): boolean => !!streamAtRead && liveStream.value === streamAtRead && stopped;
  const busy = (): boolean => historyUnconfirmed.value > 0 || (!!liveStream.value && !orphanedStream());
  // A previously deferred transcript stays deferred while the turn it waited
  // for is still running. When the run state could not be read at all, the
  // client's own belief decides: with nothing running, the successful page
  // is the best evidence there is and must not be discarded.
  const runUnknown = runState.status !== "fulfilled" && !running.value;
  let deferred = !unchanged() || busy() || (!!wasDeferred && !stopped && !runUnknown);
  const retireOrphanedStream = (): void => {
    if (orphanedStream() && unchanged()) {
      flushRender(streamAtRead as LiveStream, true);
      liveStream.value = null;
    }
  };
  if (page.status === "fulfilled" && !deferred) {
    const newest = uniqueMessages(page.value.messages);
    const lower = Math.min(...newest.map((row) => typeof row.seq === "number" ? row.seq : Infinity));
    const cachedBelow = page.value.has_earlier !== false && Number.isFinite(lower)
      ? cached?.messages.filter((row) => typeof row.seq === "number" && row.seq < lower) || [] : [];
    // Reuse loaded earlier pages only when they reach the newest page: they
    // overlap it, or (seq is dense per frame) end exactly one row below it.
    // A cached window that stops short would be spliced under a hole.
    const overlap = cachedBelow.length > 0 && !!cached?.messages.some((row) => typeof row.seq === "number" && row.seq >= lower);
    const abuts = cachedBelow.length > 0 && Math.max(...cachedBelow.map((row) => row.seq as number)) + 1 === lower;
    const prefix = overlap || abuts ? cachedBelow : [];
    const messages = [...prefix, ...newest];
    const earlierCursor = prefix.length ? msgCursor.value : page.value.next_before_seq ?? null;
    const hasEarlier = prefix.length ? msgHasEarlier.value : !!page.value.has_earlier;
    const oldestTs = oldestMessageTimestampMs(messages as StoredMessage[]);
    const nextWindowStart = hasEarlier && oldestTs != null ? oldestTs - STEP_WINDOW_PAD_MS : null;
    let stepRows: Array<Record<string, unknown>>;
    if (steps.status === "fulfilled") {
      const freshSteps = steps.value;
      const freshWindowSteps =
        hasEarlier && nextWindowStart != null
          ? freshSteps.filter((s) => Number(s.created_at || 0) >= nextWindowStart)
          : freshSteps;
      if (prefix.length > 0 && cached?.steps?.length) {
        const minFreshSeq = Math.min(
          ...freshSteps.map((s) => (typeof s.seq === "number" ? s.seq : Infinity)),
        );
        const priorSteps = cached.steps.filter((s) => {
          const seqNum = typeof s.seq === "number" ? s.seq : -1;
          return (
            seqNum < minFreshSeq &&
            (nextWindowStart == null || Number(s.created_at || 0) >= nextWindowStart)
          );
        });
        const seenStepIds = new Set<string>();
        stepRows = [];
        for (const s of [...priorSteps, ...freshWindowSteps]) {
          const sid = typeof s.step_id === "string" ? s.step_id : "";
          if (sid && seenStepIds.has(sid)) continue;
          if (sid) seenStepIds.add(sid);
          stepRows.push(s);
        }
      } else {
        stepRows = freshWindowSteps;
      }
      setLoadedStepWindowStart(fid, nextWindowStart);
    } else {
      stepRows = cached?.steps || [];
    }
    const host = messagesHost();
    const swr =
      swrActivePaint &&
      swrActivePaint.fid === fid &&
      swrActivePaint.gen === gen &&
      isRichDomHost(host) &&
      host.dataset.swrPreview === fid
        ? swrActivePaint
        : null;
    const fbMap = (feedback.value as Record<string, unknown>) || Object.create(null);
    const canReuseSwr = !!swr && sameSnapshot(swr.snap, messages as StoredMessage[], stepRows, fbMap);
    if (canReuseSwr && swr) {
      swrActivePaint = null;
      delete (host as HTMLElement).dataset.swrPreview;
      retireOrphanedStream();
      stepEls.value = swr.stagedSteps;
      historyContent.value = { fid, messages, steps: stepRows };
      msgCursor.value = earlierCursor;
      msgHasEarlier.value = hasEarlier;
      setLoadedStepWindowStart(fid, swr.snap.windowStartTs ?? nextWindowStart);
      callLane("paintEarlierControl");
      if (!messages.length && result.stepsLoaded && result.runStateLoaded && stopped) {
        removeHistorySkeleton(host);
        renderEmptySession();
      }
      syncMessagesReadingNav(host as ParentNode);
      down(!cached);
    } else {
      const stage = typeof document !== "undefined" ? document.createDocumentFragment() : null;
      const stagedSteps: Record<string, unknown> = Object.create(null);
      const historyItems = interleaveHistory(messages as StoredMessage[], stepRows);
      await new Promise<void>((resolve, reject) => {
        scheduleFramedRender(historyItems, {
          host: stage,
          batch: historyItems.length <= 80 ? 80 : undefined,
          stillCurrent: unchanged,
          onCancel: resolve,
          onDone: resolve,
          onError: reject,
          renderItem: (item, target) => {
            // The step renderer's compatibility registry must keep pointing at
            // live cards while an off-DOM batch is being prepared.
            const liveSteps = stepEls.value;
            stepEls.value = stagedSteps;
            try { renderHistoryItem(item, target); }
            finally { stepEls.value = liveSteps; }
          },
        });
      });
      if (!current(fid, gen)) return obsolete();
      deferred = !unchanged() || busy();
      if (!deferred) {
        retireOrphanedStream();
        if (host && stage) {
          closeOpenResearchSources();
          // Only history items and the retired stream are replaced. Artifact
          // tile strips, plan cards and other transcript-hosted UI keep their
          // nodes: the GET-only paths (turn end, replay gap, Retry) never
          // repaint them, unlike a full openConversation.
          const keep = (host.children ? Array.from(host.children) : []).filter((node) =>
            !node.classList?.contains("msg") && !node.classList?.contains("step") &&
            !node.classList?.contains("turn-process-fold") &&
            !node.classList?.contains("osd-history-skeleton") &&
            node.id !== "msgs-earlier" && !node.classList?.contains("empty-session") &&
            node !== (streamAtRead as LiveStream | null)?.wrap);
          host.replaceChildren(stage, ...keep);
          if ((host as HTMLElement).dataset?.swrPreview) delete (host as HTMLElement).dataset.swrPreview;
          // The staged step registry must be live before folding: the fold
          // summary reads each review card's findings from it.
          stepEls.value = stagedSteps;
          // One collapsed group per turn keeps the reloaded transcript at the
          // same cleanliness the live turn settled into.
          foldTurnProcessNodes(host);
          syncMessagesReadingNav(host);
        }
        if (swrActivePaint?.gen === gen) swrActivePaint = null;
        historyContent.value = { fid, messages, steps: stepRows };
        msgCursor.value = earlierCursor;
        msgHasEarlier.value = hasEarlier;
        callLane("paintEarlierControl");
        // Failed auxiliary history is not evidence for a truly empty session.
        if (!messages.length && result.stepsLoaded && result.runStateLoaded && stopped) {
          removeHistorySkeleton(host);
          renderEmptySession();
        }
        // A transcript with nothing confirmed before it (an open, a branch
        // reset) starts at its newest message, as app.js's down(true) did.
        // Unforced, the updateJumpPill() below measured the emptied host at
        // the top in the same frame and a long session opened at its oldest
        // loaded row. A re-read of the transcript on screen leaves a reader
        // who scrolled up where they are.
        down(!cached);
      }
    }
    if (!deferred && result.stepsLoaded && result.runStateLoaded && stopped && !liveAtRead && isRichDomHost(host)) {
      rememberSessionHistory(fid, {
        messages: messages as StoredMessage[],
        steps: stepRows,
        feedback: { ...fbMap },
        cursor: earlierCursor,
        hasEarlier,
        windowStartTs: nextWindowStart,
      });
    } else if (stopped === false) {
      sessionHistoryCache.delete(fid);
    }
  } else if (page.status !== "fulfilled" && !cached) {
    const host = messagesHost();
    removeHistorySkeleton(host);
    if (isRichDomHost(host) && host.dataset.swrPreview === fid) {
      closeOpenResearchSources();
      delete host.dataset.swrPreview;
      host.replaceChildren();
    }
    if (swrActivePaint?.fid === fid && swrActivePaint?.gen === gen) swrActivePaint = null;
  }
  if (deferred) {
    result.messagesLoaded = false;
    errors.messages = t(historyUnconfirmed.value > 0 ? "history.submissionPending" : "history.livePending");
  } else if (page.status !== "fulfilled") {
    // The transcript could not be re-read, but the run is over: the stream
    // it belonged to still gets its cursor removed and message actions.
    retireOrphanedStream();
  }
  if (!current(fid, gen)) return obsolete();
  // Status failure never implies task completion or unlocks a running composer.
  if (runState.status === "fulfilled" && unchanged() && (runState.value.running || !busy())) {
    running.value = runState.value.running;
    enableComposer(!runState.value.running);
    if (runState.value.running) {
      const btn = typeof document !== "undefined" && document.getElementById("cancel-btn");
      if (btn) btn.classList.remove("hidden");
      hint(t("conv.resuming.hint"), false, true);
      resumeWatch(fid, gen);
    } else {
      closeTurnTicket(); hideCancel();
      // Mirrors turnDone: the "Stopping…"/"Resuming…" spinner belongs to the
      // turn this read just found finished, whichever path reached here.
      const last = runState.value.status === "failed" ? lastTerminalFailure() : null;
      hint(last ? failureHint(last) : "", !!last);
      if (liveAtRead) {
        // The terminal events were missed (replay gap, watchdog): finish
        // what they would have done for the Notebook and the Files pane.
        liveCells.value = [];
        _liveCell.value = null;
        callLane("loadExecutionLog", fid);
        callLane("loadArtifacts", fid);
      }
    }
  }
  const complete = result.messagesLoaded && result.stepsLoaded && result.runStateLoaded;
  historyLoad.value = { ...result, fid, generation: gen,
    // A deferred read failed nothing; it is waiting, which is "partial".
    status: complete ? "loaded" : deferred || result.messagesLoaded || cached ? "partial" : "error",
    errors, deferred };
  if (complete && _replayGap.value === fid) _replayGap.value = null;
  updateJumpPill();
  return result;
}

let recovery: { fid: string; gen: number; promise: Promise<HistoryLoadResult> } | null = null;
let terminalAlignment: { fid: string; gen: number } | null = null;
/** Automatic re-reads left for a conversation deferred while nothing is running. */
let idleRetries: { fid: string; gen: number; left: number } | null = null;
const IDLE_RETRIES = 2;

const idle = (): boolean => !liveStream.value && historyUnconfirmed.value === 0 && !running.value;

/** One terminal event can request one fresh read after an in-flight GET settles. */
export function alignHistoryAfterTurn(fid: string, gen = _openGen.value): void {
  if (!current(fid, gen) || !(historyLoad.value?.deferred || historyLoad.value?.status === "loading")) return;
  if (recovery?.fid === fid && recovery.gen === gen) terminalAlignment = { fid, gen };
  else void recoverConversation(fid, gen);
}

/** GET-only retry, coalesced for one conversation/opening generation. */
export function recoverConversation(
  fid: string,
  gen = _openGen.value,
  opts?: RecoverOptions,
): Promise<HistoryLoadResult> {
  if (!current(fid, gen)) return Promise.resolve(obsolete());
  if (recovery?.fid === fid && recovery.gen === gen) return recovery.promise;
  const promise = loadHistory(fid, gen, opts).catch((error: unknown) => {
    if (!current(fid, gen)) return obsolete();
    const result = incomplete();
    historyLoad.value = { ...result, fid, generation: gen,
      status: historyContent.value?.fid === fid ? "partial" : "error",
      errors: { messages: readError(error, "history.renderFailed") }, deferred: false };
    return result;
  });
  const own = { fid, gen, promise };
  recovery = own;
  void promise.then(() => {
    if (recovery !== own) return;
    recovery = null;
    const stillDeferred = current(fid, gen) && !!historyLoad.value?.deferred && idle();
    if (!historyLoad.value?.deferred) idleRetries = null;
    if (terminalAlignment?.fid === fid && terminalAlignment.gen === gen) {
      terminalAlignment = null;
      if (stillDeferred) void recoverConversation(fid, gen);
      return;
    }
    // Every frame event carries a seq (kernel status, queue, background
    // artifacts), so a read can be deferred on a session where no turn will
    // ever end to realign it. Re-read a bounded number of times; the banner
    // and its Retry button remain for anything that keeps moving.
    if (stillDeferred) {
      if (idleRetries?.fid !== fid || idleRetries.gen !== gen) idleRetries = { fid, gen, left: IDLE_RETRIES };
      if (idleRetries.left > 0) {
        idleRetries.left -= 1;
        void recoverConversation(fid, gen);
      }
    }
  });
  return promise;
}

/**
 * Open another conversation, or reload this one while preserving confirmed
 * content. `replaceUrl` is for routing: the address being resolved is
 * replaced rather than stacked under the one it resolves to.
 */
export async function openConversation(
  fid: string,
  pid?: string | null,
  options?: {
    resetHistory?: boolean;
    replaceUrl?: boolean;
    initialTitle?: string;
    parallelDirectory?: boolean | "external";
  },
): Promise<HistoryLoadResult> {
  if (_branchConversationTimer.value != null) clearTimeout(_branchConversationTimer.value as ReturnType<typeof setTimeout>);
  const previousFid = currentId.value;
  const switching = previousFid !== fid;
  // What is on screen can belong to another session even when `currentId`
  // already names this one: a new session is published before it is opened
  // (adoptCreatedFrame), so it looked like its own predecessor and kept the
  // previous session's Notebook cells, merged with its own. Home clears
  // `currentId` without clearing that state either.
  const shownFid = openedFrameId.value;
  const rescoping = switching || shownFid !== fid;
  if (previousFid && switching) unsub(previousFid);
  // With no current conversation, the one still shown (Home, a delete that
  // emptied the list) is released the same way, even when it is the one being
  // reopened: this read must not race its live events, and the `sub` at the
  // end then replays what arrived since, exactly as after a switch.
  else if (!previousFid && shownFid) unsub(shownFid);
  if (rescoping) resetNotebookCellCaches(switching ? previousFid : shownFid, fid);
  if (pid && pid !== project.value) {
    // The sidebar is now scoped to another project, so its confirmed rows are
    // for the old one. Clear them, or the `!sessions.value.length` test below
    // keeps them and never re-reads for this project.
    project.value = pid; _projArtFor.value = null; resetSessionDirectory();
  }
  const found = (sessions.value as Array<{ id?: string; name?: string; task_summary?: string; project_id?: string }>).find((x) => x?.id === fid);
  const immediateTitle = options?.initialTitle || found?.name || found?.task_summary || null;
  navURL(framePath(fid, pid || project.value || found?.project_id), !!options?.replaceUrl);
  ensureMessageDom();
  currentId.value = fid;
  if (immediateTitle) {
    _titleName.value = immediateTitle;
    setTitle(immediateTitle);
  } else if (rescoping) {
    const scopeId = pid || project.value;
    const placeholderTitle = scopeId ? projName(scopeId) : t("conv.title.default");
    _titleName.value = placeholderTitle;
    setTitle(placeholderTitle);
  }
  cancelFramedRender();
  const directoryPending = sessionsLoading.value || foldersLoading.value;
  const gen = beginNavigation();
  // The previous generation's paging request can no longer publish or clear
  // its loading flag, including a background reopen of this same session.
  _msgEarlierLoading.value = false;
  removeEmptyHistoryDecoration();
  historyLoad.value = { ...incomplete(), fid, generation: gen, status: "loading", errors: {},
    deferred: !rescoping && !options?.resetHistory && !!historyLoad.value?.deferred };
  if (options?.resetHistory) {
    clearSessionHistoryCache(fid);
  } else {
    syncCacheGeneration();
  }
  if (options?.resetHistory && !rescoping) {
    // Branch activation/revert changes which records are visible within the
    // same frame: messages, but also cells, artifacts, plan and dock state.
    // Its previous transcript cannot seed the replacement page, and the
    // execution-log merge keeps any local cell the server no longer lists.
    const host = messagesHost();
    if (host) {
      closeOpenResearchSources();
      host.replaceChildren();
      syncMessagesReadingNav(host);
    }
    if (liveStream.value) flushRender(liveStream.value as LiveStream, true);
    const tab = activeTab.value;
    resetSessionScoped();
    historyContent.value = null;
    historyMutation.value += 1;
    keepDockPane(tab);
  }
  if (rescoping) {
    // The view is emptied, so this session's resume cursor no longer
    // describes what is on screen: text a running turn streamed before the
    // switch (or the trip Home) is gone, and resubscribing from that cursor
    // would not send it again. From zero the daemon replays the running
    // turn's live buffer, as for a fresh page load; an idle session's replay
    // is empty.
    delete _seqSeen.value[fid];
    closeTurnTicket(); resetSessionScoped();
    historyContent.value = null; historyMutation.value = 0; resetHistorySubmissions();
    enableComposer(true); hideCancel(); hint("");
    if (_resumeTimer.value != null) clearTimeout(_resumeTimer.value as ReturnType<typeof setTimeout>);
    showDockPane("notebook"); invalidateKernelCache();
    if (typeof document !== "undefined") {
      document.getElementById("compute-badge")?.remove();
      document.getElementById("compute-lost")?.remove();
      const viewer = document.getElementById("dock-viewer");
      if (viewer) viewer.replaceChildren();
    }
    callLane("closeAnnotDraft"); callLane("closeAnnotPop"); callLane("updateAnnotBadge");
    callLane("edacTeardown"); callLane("_molTeardown"); renderDockTabs();
    const host = messagesHost();
    let paintedSwr = false;
    if (host && !options?.resetHistory && isRichDomHost(host)) {
      const cachedSnap = sessionHistoryCache.get(fid);
      if (cachedSnap && cachedSnap.messages.length > 0) {
        feedback.value = { ...cachedSnap.feedback };
        const stage = document.createDocumentFragment();
        const stagedSteps: Record<string, unknown> = Object.create(null);
        const items = interleaveHistory(cachedSnap.messages, cachedSnap.steps);
        const renderChunk = (chunk: typeof items): void => {
          const liveSteps = stepEls.value;
          stepEls.value = stagedSteps;
          try {
            for (const item of chunk) renderHistoryItem(item, stage);
          } finally {
            stepEls.value = liveSteps;
          }
        };
        if (items.length <= CHUNKED_RENDER_THRESHOLD) {
          renderChunk(items);
        } else {
          // Clear stale interactive transcript before yielding between SWR chunks.
          clearHistoryHostForPendingOpen(host);
          syncMessagesReadingNav(host);
          for (let i = 0; i < items.length; i += RENDER_CHUNK_SIZE) {
            if (!current(fid, gen)) return obsolete();
            renderChunk(items.slice(i, i + RENDER_CHUNK_SIZE));
            if (i + RENDER_CHUNK_SIZE < items.length) {
              await yieldToMain();
              if (!current(fid, gen)) return obsolete();
            }
          }
        }
        if (!current(fid, gen)) return obsolete();
        closeOpenResearchSources();
        host.replaceChildren(stage);
        host.dataset.swrPreview = fid;
        foldTurnProcessNodes(host);
        syncMessagesReadingNav(host);
        msgCursor.value = cachedSnap.cursor;
        msgHasEarlier.value = cachedSnap.hasEarlier;
        setLoadedStepWindowStart(fid, cachedSnap.windowStartTs ?? null);
        swrActivePaint = { fid, gen, snap: cachedSnap, stagedSteps };
        paintedSwr = true;
        down(true);
      }
    }
    if (host && !paintedSwr) {
      if (isRichDomHost(host)) {
        clearHistoryHostForPendingOpen(host);
      } else {
        const plainHost = host as HTMLElement;
        if (plainHost.dataset?.swrPreview) delete plainHost.dataset.swrPreview;
        plainHost.replaceChildren();
      }
      syncMessagesReadingNav(host);
    }
  }
  // Reveal workspace only after the new title + cleared/SWR transcript are in place.
  showWorkspace(); showConv(); renderProjMenu();
  if (isMobile()) setSidebar(true);
  openedFrameId.value = fid;
  if (options?.parallelDirectory === "external") {
    renderSessions();
  } else if (options?.parallelDirectory) {
    if (!sessions.value.length || directoryPending) {
      void loadSessions().catch(() => undefined);
    } else {
      renderSessions();
    }
  } else {
    if (!sessions.value.length || directoryPending) {
      try { await loadSessions(); } catch { /* history has its own independently reported reads */ }
      if (!current(fid, gen)) return obsolete();
    } else renderSessions();
  }
  const row = (sessions.value as Array<{ id?: string; name?: string; task_summary?: string }>).find((x) => x?.id === fid);
  const resolvedTitle = row?.name || row?.task_summary || immediateTitle || t("conv.title.default");
  _titleName.value = resolvedTitle;
  setTitle(resolvedTitle);
  const feedbackRead = apiGet(`/frames/${encodeURIComponent(fid)}/feedback`);
  feedbackRead.catch(() => {});
  const result = await recoverConversation(fid, gen, { feedbackRead, rescoping });
  if (!current(fid, gen)) return obsolete();
  // Deliberately not awaited: run after initial history lands so HTTP/1.1 slots aren't contended.
  void refreshComputeStatus(fid);
  const planRead = apiGet(`/frames/${encodeURIComponent(fid)}/plan`).catch(() => null);
  callLane("loadArtifacts", fid);
  const dockCollapsed = typeof isRightDockCollapsed === "function" && isRightDockCollapsed();
  if (typeof resetDeferredDockLoads === "function") {
    resetDeferredDockLoads(fid, dockCollapsed);
  }
  if (dockCollapsed) {
    callLane("loadWorkbenchState", fid, false, ["branches"]);
  } else {
    callLane("loadExecutionLog", fid);
    callLane("loadWorkbenchState", fid);
  }
  void (async () => {
    try {
      await Promise.resolve(callLane("loadAnnotations", fid));
      if (current(fid, gen)) await Promise.resolve(callLane("reconcileLastAdmission", fid));
    } catch { /* annotation restoration is optional */ }
  })();
  try {
    const pj = (await planRead) as { plan?: unknown; status?: string } | null;
    if (!current(fid, gen)) return obsolete();
    if (pj?.plan && pj.status && pj.status !== "discarded") renderPlanCard(pj.plan, pj.status);
  } catch {
    if (!current(fid, gen)) return obsolete();
  }
  if (!current(fid, gen)) return obsolete();
  try { sub(fid); } catch { /* no socket yet */ }
  return result;
}
