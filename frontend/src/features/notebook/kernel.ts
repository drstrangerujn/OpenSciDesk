/**
 * Kernel cache, chips-side fetch, stop/start/restart, env switch, REPL execute.
 *
 * `_kc` lives in the F-05 notebook store. Invalidate timings (verbatim):
 * kernel_status, turnDone, nbSwitchEnv (app.js:5352, 5854, 10060).
 */

import { computed } from "@preact/signals";
import { isReady } from "../../compat/stub";
import {
  _kc,
  artifactWorkbench,
  pendingReplIdentity,
  type KernelCache,
} from "../../stores/notebook";
import { currentId, project } from "../../stores/session";
import { field } from "../../stores/signal-field";
import { running } from "../../stores/stream";
import { activeTab, dock } from "../../stores/ui";
import { t } from "../../i18n/runtime";
import { copyFailedText, copyText } from "../chrome/clipboard";
import { publicText } from "../scrub/scrub";
import type { WsMessage } from "../ws/types";
import {
  loadExecutionLog,
  nbCellKey,
  notebookDisplayEntries,
  notebookFetch,
  notifyLoadArtifacts,
} from "./cells";
import { nbRender } from "./scroll";
import type { KernelEnvRow, KernelStatus, NotebookCell } from "./types";

export { kernelIdFromEnv, kernelLabel } from "./labels";

/**
 * The kernel facts last read for a session, one immutable value the dock
 * renders from. It replaces paintKernel()'s writes into element refs and the
 * kernelEpoch counter that told Preact about in-place `_kc` edits.
 * Invalidation clears the `_kc` read cache, not this: what was last read
 * stays on screen until the next read replaces it, so the status line does
 * not flash "…" and the REPL panel does not unmount after every turn.
 */
export type KernelView = {
  sid: string;
  st: KernelStatus | null;
  envs: KernelEnvRow[] | null;
  cur: string | null;
};

export const kernelView = field<KernelView | null>(() => null);

/** The environment picked in the select, shown until a read for that session answers. */
export const envChoice = field<{ sid: string; name: string; posting: boolean } | null>(() => null);

function viewFor(sid: string | null | undefined): KernelView | null {
  const view = kernelView.value;
  return view && sid && view.sid === sid ? view : null;
}

/** The open session's last-read kernel status, or null before its first read. */
export function currentKernelStatus(): KernelStatus | null {
  const view = viewFor(currentId.value);
  return view ? view.st : null;
}

/** The open session's last-read environments. */
export function currentKernelEnvs(): { envs: KernelEnvRow[] | null; cur: string | null } {
  const view = viewFor(currentId.value);
  return { envs: view ? view.envs : null, cur: view ? view.cur : null };
}

/** `_kc` is replaced, never edited in place, so a reader of the signal hears about it. */
function writeKc(patch: Partial<KernelCache>): void {
  _kc.value = { ..._kc.value, ...patch };
}

function dockIsNotebook(): boolean {
  const d = dock.value as { open?: boolean } | null;
  return !!(d && d.open && activeTab.value === "notebook");
}

function hint(msg: string, err?: boolean): void {
  const fn = (globalThis as unknown as { hint?: unknown }).hint;
  if (isReady(fn)) (fn as (m: string, e?: boolean) => void)(msg, err);
}

function apiErrorText(e: unknown): string {
  const err = e as { message?: string; requestId?: string } | null;
  const msg = err && err.message ? String(err.message) : String(e);
  return err && err.requestId ? `${msg} [${err.requestId}]` : msg;
}

/**
 * The kernel reads in flight, one per session. The `_kc` busy flags these
 * replace were single flags that neither a session switch nor an invalidation reset:
 * B's read was skipped while A's was still out, A's answer was then dropped
 * as another session's, and B's status line stayed at "…".
 */
let statusRead: { sid: string } | null = null;
let envRead: { sid: string } | null = null;
/** Bumped by every invalidation; an answer from before one is shown but read again. */
let invalidations = 0;

/** app.js:9955. */
export function invalidateKernelCache(): void {
  writeKc({ id: null, st: null, stAt: 0, envs: null, cur: null, envAt: 0 });
  invalidations += 1;
}

/**
 * Notebook slice of turnDone (app.js:5854). F-11 must call this from turnDone;
 * this lane must not register a second `frame_update` handler.
 */
export function notebookOnTurnDone(): void {
  invalidateKernelCache();
  if (dockIsNotebook()) nbRender();
}

export function kernelStatusOf(value: unknown): KernelStatus {
  return value && typeof value === "object" ? (value as KernelStatus) : {};
}

export function replEnabledNow(): boolean {
  const st = kernelStatusOf(currentKernelStatus());
  return !!(st.repl_enabled && !(st.view_only && st.trust_state === "quarantined"));
}

/**
 * The REPL-or-status-strip choice, for the dock. A computed boolean only
 * notifies when it flips; reading the view directly re-rendered the whole
 * dock after every kernel read.
 */
export const replEnabled = computed(replEnabledNow);

/**
 * The dock's kernel reads, run after a dock render: only while the Notebook
 * is on screen, and each read still skips while fresh. They ran from layout
 * effects after every render of the status strip or REPL panel, shown or
 * not, so a Notebook opened once kept reading /kernel and /environments from
 * behind the Files tab.
 */
export function syncKernel(envs: boolean): void {
  if (!dockIsNotebook() || !currentId.value) return;
  void refreshKernelState();
  if (envs) void refreshKernelEnvs();
}

type Identity = { execution_id: string; owner: { kind: string; id: string } };

/** app.js:3006-3009, enough for REPL busy + owner chips. */
export function identityForOwner(queue: unknown, ownerKind: string | null): Identity | null {
  const safe = (queue && typeof queue === "object" ? queue : {}) as {
    owner?: { execution_id?: string; owner?: { kind?: string; id?: string } };
    queue?: Array<{ execution_id?: string; owner?: { kind?: string; id?: string } }>;
  };
  const candidates = [safe.owner].concat(safe.queue || []).filter(Boolean);
  const ticket = ownerKind
    ? candidates.find((item) => item && item.owner && item.owner.kind === ownerKind)
    : safe.owner;
  return ticket &&
    ticket.execution_id &&
    ticket.owner &&
    ticket.owner.kind &&
    ticket.owner.id
    ? {
        execution_id: ticket.execution_id,
        owner: { kind: ticket.owner.kind, id: ticket.owner.id },
      }
    : null;
}

function latestCellForLanguage(entries: NotebookCell[], language: string): NotebookCell | null {
  const list = entries.filter((cell) =>
    String(cell.language || cell.kernel_id || "python")
      .toLowerCase()
      .startsWith(language),
  );
  return list[list.length - 1] || null;
}

function shortRuntime(value: unknown): string {
  const text = publicText(value, 96);
  return text ? (text.length > 12 ? text.slice(0, 8) + "…" : text) : t("runtime.none");
}

/** The runtime badge's mode: runtimeSummary().status without the rest. */
export function runtimeStatus(): string {
  const kcSt = kernelStatusOf(currentKernelStatus());
  if (running.value || kcSt.turn_running) return "busy";
  if (kcSt.alive) return "live";
  return "ended";
}

/** Compact runtime projection for the notebook badge. */
export function runtimeSummary(): {
  status: string;
  branch: string;
  python: string;
  r: string;
  viewOnly: boolean;
  trustState: string;
  revision: number | null;
  owner: string;
  ownerId: string;
  queue: number;
} {
  const kcSt = kernelStatusOf(currentKernelStatus());
  const trustState = publicText(kcSt.trust_state, 32);
  const viewOnly = kcSt.explicit_recovery_required === true || kcSt.view_only === true;
  const status = runtimeStatus();
  const entries = notebookDisplayEntries();
  const pythonCell = latestCellForLanguage(entries, "python");
  const rCell = latestCellForLanguage(entries, "r");
  const stateRevision = Math.max(0, ...entries.map((cell) => Number(cell.state_revision) || 0));
  const pyGeneration =
    kcSt.python_generation_id ||
    kcSt.generation_id ||
    (pythonCell && pythonCell.generation_id);
  const rGeneration = rCell && rCell.generation_id;
  return {
    status,
    branch: publicText(currentId.value, 96),
    python: publicText(pyGeneration, 96),
    r: publicText(rGeneration, 96),
    viewOnly: !!viewOnly,
    trustState,
    revision: stateRevision || null,
    owner: running.value ? "agent" : "",
    ownerId: "",
    queue: 0,
  };
}

export { shortRuntime };

export function branchCapability(name: string): boolean {
  return name === "promote";
}

export const runtimeBadge = computed(runtimeStatus);
export const canForkFromCell = computed(() => branchCapability("fork_from_cell"));
export const canPromote = computed(() => branchCapability("promote"));
export const canRerun = computed(() => !!kernelStatusOf(currentKernelStatus()).repl_enabled);

/**
 * A REPL execution for the open session is being submitted, queued or
 * running: the REPL runs one at a time. `pendingReplIdentity` is set before
 * the POST goes out, so a second click of Rerun or Run finds it.
 */
export const replBusy = computed(() => {
  const pending = pendingReplIdentity.value as { frame_id?: string } | null;
  return !!(pending && pending.frame_id === currentId.value);
});

/** The session a fork from a cell is in flight for. */
export const forkPending = field<string | null>(() => null);
export const forkBusy = computed(() => !!forkPending.value && forkPending.value === currentId.value);

export async function kernelCtl(action: string): Promise<void> {
  if (!currentId.value) return;
  if (action === "restart" && !globalThis.confirm(t("nb.kernel.restartConfirm"))) return;
  if (action === "stop" && !globalThis.confirm(t("nb.kernel.stopConfirm"))) return;
  const routeAction = action === "restart" ? "restart" : "interrupt";
  try {
    await notebookFetch(`/v2/sessions/${encodeURIComponent(currentId.value)}/kernel/${routeAction}`, {
      method: "POST",
      body: JSON.stringify({ lang: "python" }),
    });
  } catch (e) {
    hint(t("nb.kernel.opFailed", apiErrorText(e)), true);
  }
  invalidateKernelCache();
  if (dockIsNotebook()) nbRender();
}

export async function executeNotebookCode(code: string, language: string): Promise<boolean> {
  code = String(code || "");
  language = String(language || "python").toLowerCase() === "r" ? "r" : "python";
  if (!code.trim() || !currentId.value || replBusy.value) return false;
  const cryptoObj = globalThis.crypto;
  const randomId =
    cryptoObj && typeof cryptoObj.randomUUID === "function"
      ? cryptoObj.randomUUID()
      : Date.now().toString(36) + "-" + Math.random().toString(36).slice(2);
  const executionId = "repl-" + randomId;
  const frameId = currentId.value;
  pendingReplIdentity.value = {
    frame_id: frameId,
    execution_id: executionId,
    owner: { kind: "user_repl", id: executionId },
  };
  let accepted = false;
  try {
    const response = await notebookFetch(`/v2/sessions/${encodeURIComponent(frameId)}/runs`, {
      method: "POST",
      body: JSON.stringify({ lang: language, code, title: "Cell" }),
    });
    accepted = !!(response && (response.status === "accepted" || response.status === "queued" || response.status === "running"));
    const pending = pendingReplIdentity.value as {
      execution_id?: string;
      owner?: { kind?: string; id?: string };
    } | null;
    if (accepted && pending && pending.execution_id === executionId) {
      const owner = response && (response.owner as { kind?: string; id?: string } | undefined);
      if (owner && owner.kind && owner.id) pendingReplIdentity.value = { ...pending, owner };
    }
    hint(t("nb.action.queued", language === "r" ? "R" : "Python"));
    if (!accepted && currentId.value === frameId) {
      invalidateKernelCache();
      await loadExecutionLog(frameId);
      notifyLoadArtifacts(frameId);
    }
    return true;
  } catch (error) {
    hint(t("nb.repl.execFailed", apiErrorText(error)), true);
    return false;
  } finally {
    const pending = pendingReplIdentity.value as { execution_id?: string } | null;
    if (!accepted && pending && pending.execution_id === executionId) {
      pendingReplIdentity.value = null;
    }
    if (currentId.value === frameId && dockIsNotebook()) nbRender();
  }
}

function runtimeKeyOf(st: KernelStatus | null): string {
  return st
    ? [st.state, st.alive, st.turn_running, st.generation_id, st.generation, st.view_only, st.trust_state].join(":")
    : "";
}

/** app.js:9993-10018. Reads /kernel when the cache is stale; the dock renders `kernelView`. */
export async function refreshKernelState(): Promise<void> {
  const sid = currentId.value;
  if (!sid) return;
  const kc = _kc.value;
  if (kc.id === sid && kc.st && Date.now() - kc.stAt < 800) return;
  if (statusRead && statusRead.sid === sid) return;
  const read = (statusRead = { sid });
  const generation = invalidations;
  let st: Record<string, unknown> | null;
  try {
    const runs = await notebookFetch(`/v2/sessions/${encodeURIComponent(sid)}/runs`);
    if (runs && typeof runs.alive === "boolean") {
      st = runs;
    } else {
      const items = Array.isArray(runs?.items) ? (runs.items as Array<Record<string, unknown>>) : [];
      const latest = items[items.length - 1];
      st = {
        alive: true,
        repl_enabled: true,
        artifact_workbench: true,
        state: latest && (latest.status === "running" || latest.status === "queued") ? "busy" : "idle",
        turn_running: Boolean(latest && (latest.status === "running" || latest.status === "queued")),
        generation: latest?.kernel_epoch ?? 0,
      };
    }
  } catch {
    return;
  } finally {
    if (statusRead === read) statusRead = null;
  }
  if (sid !== currentId.value) return;
  const held = _kc.value;
  const shown = viewFor(sid);
  const previousRuntimeKey = runtimeKeyOf(shown ? shown.st : null);
  const status = kernelStatusOf(st);
  writeKc({
    id: sid,
    envs: held.id === sid ? held.envs : null,
    st,
    // An invalidation while this read was out: show it, but read again.
    stAt: generation === invalidations ? Date.now() : 0,
  });
  kernelView.value = { sid, st: status, envs: shown ? shown.envs : null, cur: shown ? shown.cur : null };
  artifactWorkbench.value = !!(st && st.artifact_workbench);
  if (runtimeKeyOf(status) !== previousRuntimeKey && dockIsNotebook()) {
    const raf =
      typeof requestAnimationFrame === "function"
        ? requestAnimationFrame
        : (cb: () => void) => setTimeout(cb, 0);
    raf(() => nbRender());
  }
}

/** app.js:10020-10047. Reads /environments when stale; the select renders `kernelView`. */
export async function refreshKernelEnvs(): Promise<void> {
  const sid = currentId.value;
  if (!sid) return;
  const kc = _kc.value;
  if (kc.id === sid && kc.envs && Date.now() - kc.envAt < 8000) return;
  if (envRead && envRead.sid === sid) return;
  const read = (envRead = { sid });
  const generation = invalidations;
  let data: Record<string, unknown> | null;
  try {
    data = await notebookFetch("/osd/compute/local-host");
  } catch {
    return;
  } finally {
    if (envRead === read) envRead = null;
  }
  if (sid !== currentId.value) return;
  const held = _kc.value;
  const envs = ((data && data.environments) || []) as KernelEnvRow[];
  const cur = data ? data.current : null;
  writeKc({
    id: sid,
    st: held.id === sid ? held.st : null,
    envs,
    cur,
    envAt: generation === invalidations ? Date.now() : 0,
  });
  const shown = viewFor(sid);
  kernelView.value = { sid, st: shown ? shown.st : null, envs, cur: cur == null ? null : String(cur) };
  const choice = envChoice.value;
  if (choice && choice.sid === sid && !choice.posting) envChoice.value = null;
}

/** app.js:10049-10061 — third `_kc` invalidate site. */
export async function nbSwitchEnv(name: string): Promise<void> {
  const sid = currentId.value;
  if (!sid || !name) return;
  envChoice.value = { sid, name, posting: true };
  try {
    const r = await notebookFetch(`/v2/sessions/${encodeURIComponent(sid)}/kernel/restart`, {
      method: "POST",
      body: JSON.stringify({ lang: name.toLowerCase().includes("r") ? "r" : "python" }),
    });
    if (r && r.error) hint(t("nb.kernel.envSwitchFailed", r.error), true);
    else hint(t("nb.kernel.envSwitched", name));
  } catch (e) {
    hint(t("nb.kernel.envSwitchFailed", apiErrorText(e)), true);
  }
  const choice = envChoice.value;
  if (choice && choice.sid === sid && choice.name === name) envChoice.value = { ...choice, posting: false };
  invalidateKernelCache();
  if (dockIsNotebook()) nbRender();
}

/** kernel_status WS body. app.js:5347-5356 */
export function handleKernelStatus(m: WsMessage): void {
  if (m.status === "restarted") hint(t("kernel.restarted", m.generation || "?"));
  else if (m.status === "stopped") hint(t("kernel.stopped"));
  else if (m.status === "started") hint(t("kernel.started"));
  else if (m.status === "env_changed") {
    const env = m.env as { name?: string } | undefined;
    hint(t("kernel.envChanged", (env && env.name) || t("kernel.envChanged.default")));
  }
  invalidateKernelCache();
  scheduleWorkbenchRefresh();
  if (dockIsNotebook()) nbRender();
}

let scheduleWorkbenchRefreshFn: ((ms?: number) => void) | null = null;
export function setScheduleWorkbenchRefresh(fn: ((ms?: number) => void) | null): void {
  scheduleWorkbenchRefreshFn = fn;
}

export function scheduleWorkbenchRefresh(ms?: number): void {
  if (scheduleWorkbenchRefreshFn) scheduleWorkbenchRefreshFn(ms);
}

let scopedExecFn:
  | ((frameId: string, path: string, label: string, ownerKind?: string) => Promise<{ ok?: boolean } | null>)
  | null = null;

export function setScopedExecutionRequest(
  fn:
    | ((frameId: string, path: string, label: string, ownerKind?: string) => Promise<{ ok?: boolean } | null>)
    | null,
): void {
  scopedExecFn = fn;
}

export async function interruptRepl(): Promise<void> {
  if (!currentId.value) return;
  try {
    if (scopedExecFn) {
      const result = await scopedExecFn(currentId.value, "kernel/interrupt", "notebook interrupt", "user_repl");
      if (result && result.ok) hint(t("nb.repl.interruptSent"));
      return;
    }
    await notebookFetch(`/v2/sessions/${encodeURIComponent(currentId.value)}/kernel/interrupt`, {
      method: "POST",
      body: JSON.stringify({ lang: "python" }),
    });
    hint(t("nb.repl.interruptSent"));
  } catch (error) {
    hint(t("nb.action.failed", apiErrorText(error)), true);
  }
}

/**
 * Copy a cell's source, and say which way it went. Without a clipboard
 * (plain-http LAN deployments) or with the permission refused, this said
 * "Code copied" after putting the code in the REPL draft instead -- a draft
 * hidden unless the REPL is on, set by reassigning the same object, which no
 * reader hears about. The code is on screen to select when copying fails.
 */
export async function copyNotebookCell(source: string): Promise<void> {
  if (await copyText(String(source || ""))) hint(t("nb.action.copied"));
  else hint(copyFailedText(), true);
}

/**
 * Fork from a cell's checkpoint, once. Every click used to POST (each one a
 * new branch with its own copy of the workspace) and success said nothing.
 * `forkFromCell` sends one request and presents a refusal, the 409 for a
 * cell with no exact checkpoint included, with the server's own sentence.
 */
export async function forkNotebookCell(cell: NotebookCell): Promise<void> {
  const frameId = currentId.value;
  if (!frameId || forkBusy.value) return;
  const seq = Number(cell && (cell as { seq?: unknown }).seq);
  forkPending.value = frameId;
  try {
    await notebookFetch(`/v2/sessions/${encodeURIComponent(frameId)}/fork`, {
      method: "POST",
      body: JSON.stringify({
        through_seq: Number.isFinite(seq) && seq > 0 ? Math.floor(seq) : 0,
        plain_text: false,
      }),
    });
    if (currentId.value === frameId) {
      hint(t("branch.forked", shortRuntime(nbCellKey(cell))));
      scheduleWorkbenchRefresh();
    }
  } catch (error) {
    hint(t("nb.action.failed", apiErrorText(error)), true);
  } finally {
    if (forkPending.value === frameId) forkPending.value = null;
  }
}

export async function promoteNotebookCell(cell: NotebookCell): Promise<void> {
  const sid = currentId.value;
  const pid = project.value;
  if (!sid || !branchCapability("promote")) return;
  try {
    const lang = String(cell.language || "python").toLowerCase();
    const ext = lang === "r" ? "R" : "py";
    const art = pid
      ? await notebookFetch(`/v2/projects/${encodeURIComponent(pid)}/artifacts`, {
          method: "POST",
          body: JSON.stringify({
            path: `promoted_${nbCellKey(cell)}.${ext}`,
            kind: "code",
            title: `Cell ${nbCellKey(cell)}`,
            mime: "text/plain",
            content_text: String(cell.source || ""),
            session_id: sid,
            run_id: cell.producing_cell_id || undefined,
          }),
        })
      : null;
    notifyLoadArtifacts(sid);
    hint(t("nb.action.promoted", (art && (art.path || art.filename)) || ""));
  } catch (error) {
    hint(t("nb.action.failed", apiErrorText(error)), true);
  }
}
