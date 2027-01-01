import { signal } from "@preact/signals";
import { _openGen, currentId } from "../../stores/session";
import {
  cancelAuto,
  classifyAutoError,
  getAuto,
  getSessionAuto,
  pauseAuto,
  resumeAuto,
  setAutoState,
  startAuto,
  type AutoApiOptions,
} from "./api";
import type {
  AutoErrorState,
  AutoRunRow,
  AutoSet,
  AutoStartFormValues,
  CapsPatch,
} from "./types";

export const autoRun = signal<AutoRunRow | null>(null);
export const autoSessionId = signal<string | null>(null);
export const autoLoading = signal(false);
export const autoMutating = signal(false);
export const autoError = signal<AutoErrorState | null>(null);
export const autoPanelVisible = signal(false);

let contextKey = "";
let epoch = 0;
let requestSeq = 0;

function keyFor(sid: string | null): string {
  return `${sid || ""}\u0000${_openGen.value}`;
}

export function syncAutoModeContext(): boolean {
  const sid = currentId.value;
  const next = keyFor(sid);
  if (next === contextKey) return false;
  contextKey = next;
  epoch += 1;
  autoSessionId.value = sid;
  autoRun.value = null;
  autoError.value = null;
  autoLoading.value = false;
  autoMutating.value = false;
  return true;
}

export async function refreshAutoMode(
  sessionId?: string | null,
  opts: AutoApiOptions = {},
): Promise<AutoRunRow | null> {
  syncAutoModeContext();
  const sid = sessionId ?? currentId.value;
  if (!sid) {
    autoRun.value = null;
    autoSessionId.value = null;
    return null;
  }
  const ownEpoch = epoch;
  const ownSeq = ++requestSeq;
  autoSessionId.value = sid;
  autoLoading.value = true;
  try {
    const row = await getSessionAuto(sid, opts);
    if (ownEpoch !== epoch || ownSeq !== requestSeq) return autoRun.value;
    autoRun.value = row;
    autoError.value = null;
    return row;
  } catch (err) {
    if (ownEpoch !== epoch || ownSeq !== requestSeq) return autoRun.value;
    autoError.value = classifyAutoError(err);
    return null;
  } finally {
    if (ownEpoch === epoch && ownSeq === requestSeq) {
      autoLoading.value = false;
    }
  }
}

export async function refreshAutoRunById(
  aid: string,
  opts: AutoApiOptions = {},
): Promise<AutoRunRow | null> {
  const ownEpoch = epoch;
  const ownSeq = ++requestSeq;
  autoLoading.value = true;
  try {
    const row = await getAuto(aid, opts);
    if (ownEpoch !== epoch || ownSeq !== requestSeq) return autoRun.value;
    autoRun.value = row;
    autoSessionId.value = row.session_id;
    autoError.value = null;
    return row;
  } catch (err) {
    if (ownEpoch !== epoch || ownSeq !== requestSeq) return autoRun.value;
    autoError.value = classifyAutoError(err);
    return null;
  } finally {
    if (ownEpoch === epoch && ownSeq === requestSeq) {
      autoLoading.value = false;
    }
  }
}

async function runMutation(
  fn: () => Promise<AutoRunRow>,
): Promise<AutoRunRow | null> {
  const ownEpoch = epoch;
  autoMutating.value = true;
  autoError.value = null;
  try {
    const row = await fn();
    if (ownEpoch !== epoch) return null;
    autoRun.value = row;
    autoSessionId.value = row.session_id;
    return row;
  } catch (err) {
    // No automatic retry for 409 budget_exhausted / auto_cancelled / turn_active.
    if (ownEpoch === epoch) {
      autoError.value = classifyAutoError(err);
    }
    return null;
  } finally {
    if (ownEpoch === epoch) {
      autoMutating.value = false;
    }
  }
}

export function startAutoRun(
  sid: string,
  body: AutoStartFormValues,
  opts: AutoApiOptions = {},
): Promise<AutoRunRow | null> {
  return runMutation(() => startAuto(sid, body, opts));
}

export function pauseAutoRun(
  aid: string,
  interruptCell = false,
  opts: AutoApiOptions = {},
): Promise<AutoRunRow | null> {
  return runMutation(() => pauseAuto(aid, { interrupt_cell: interruptCell }, opts));
}

export function resumeAutoRun(
  aid: string,
  caps?: CapsPatch,
  opts: AutoApiOptions = {},
): Promise<AutoRunRow | null> {
  return runMutation(() => resumeAuto(aid, caps, opts));
}

export function cancelAutoRun(
  aid: string,
  opts: AutoApiOptions = {},
): Promise<AutoRunRow | null> {
  return runMutation(() => cancelAuto(aid, opts));
}

export function transitionAutoState(
  aid: string,
  body: AutoSet,
  opts: AutoApiOptions = {},
): Promise<AutoRunRow | null> {
  return runMutation(() => setAutoState(aid, body, opts));
}

export function clearAutoError(): void {
  autoError.value = null;
}

export function resetAutoModeStore(): void {
  contextKey = "";
  epoch += 1;
  requestSeq = 0;
  autoRun.value = null;
  autoSessionId.value = null;
  autoLoading.value = false;
  autoMutating.value = false;
  autoError.value = null;
  autoPanelVisible.value = false;
}
