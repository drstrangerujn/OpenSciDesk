/** Session title, menus, import/export, cancel. app.js:7411-7793 (share dialog: share.ts). */

import { t } from "../../i18n";
import { openCustomize } from "../customize";
import { nestedEditor, type SkillSeed } from "../customize/state";
import { artifacts } from "../../stores/artifacts";
import { _openGen, _titleName, currentId, project, sessions } from "../../stores/session";
import { pendingExecutionId, running } from "../../stores/stream";
import { v2 } from "../../api/v2Client";
import type { PagedList, ReportedValueRow, SessionRow, TurnRow } from "../../api/v2Types";
import { apiErrorText } from "./api";
import { hint, openMenu, reportFailure, type MenuItem } from "./chrome";
import { consumeMenuToggle } from "./menuToggle";
import { composerCopy } from "./copy";
import { openConversation, resumeWatch } from "./conversation";
import { turnDone } from "../send/turn";
import { $, clearConversationChrome, enableComposer, setTitle } from "./dom";
import { callLane } from "./lane";
import { loadSessions, renderSessions } from "./load";
import { fetchAllMessages, fetchRecentMessages } from "./messages";
import type { SessionLike } from "./paging";

/** Search items across sessions via `GET /v2/search`. */
export async function searchSessions(
  q: string,
  opts: { pid?: string; limit?: number } = {},
): Promise<unknown> {
  const params = new URLSearchParams();
  params.set("q", q);
  if (opts.pid) params.set("pid", opts.pid);
  if (opts.limit != null) params.set("limit", String(opts.limit));
  const res = await v2(`/v2/search?${params.toString()}`);
  return res.data;
}

/** Redact sensitive text from specific session items via `POST /v2/sessions/{sid}/redact`. */
export async function redactSession(
  sid: string,
  body: { seqs: number[]; text: string; replacement?: string },
): Promise<unknown> {
  const res = await v2(`/v2/sessions/${encodeURIComponent(sid)}/redact`, {
    method: "POST",
    body,
  });
  return res.data;
}

/** List reported statistical values recorded in a session via `GET /v2/sessions/{sid}/values`. */
export async function listSessionValues(sid: string): Promise<ReportedValueRow[]> {
  const res = await v2<PagedList<ReportedValueRow>>(
    `/v2/sessions/${encodeURIComponent(sid)}/values`,
  );
  return Array.isArray(res.data?.items) ? res.data.items : [];
}

export async function commitTitle(): Promise<void> {
  if (!currentId.value) return;
  const name = (($("#conv-title") as HTMLInputElement | null)?.value || "").trim();
  if (!name || name === _titleName.value) {
    setTitle(_titleName.value);
    return;
  }
  try {
    await v2<SessionRow>(`/v2/sessions/${encodeURIComponent(currentId.value)}`, {
      method: "PATCH",
      body: { title: name },
    });
    _titleName.value = name;
    setTitle(name);
    void loadSessions();
  } catch (e) {
    setTitle(_titleName.value);
    hint(t("toast.renameFailed", apiErrorText(e)), true);
  }
}

export function addToMessageMenu(anchor: Element): void {
  openMenu(anchor, [
    { label: t("composer.menu.attachFiles"), icon: "plus", onClick: () => $("#file-input")?.click() },
    {
      label: t("composer.menu.yourFiles"),
      icon: "files",
      onClick: () => {
        callLane("setActiveTab", "files");
      },
    },
    { label: t("composer.menu.requestReview"), icon: "eye-context", onClick: () => void requestReview() },
    { label: t("composer.menu.saveAsSkill"), icon: "book", onClick: () => void saveCurrentAsSkill() },
    { sep: true },
    { label: t("composer.menu.contextUsage"), icon: "circle-dot", onClick: () => void showContextUsage() },
  ]);
}

export async function showContextUsage(): Promise<void> {
  if (!currentId.value) return;
  const sid = currentId.value;
  let turns: TurnRow[] = [];
  try {
    const res = await v2<PagedList<TurnRow>>(`/v2/sessions/${encodeURIComponent(sid)}/turns?limit=500`);
    turns = Array.isArray(res.data?.items) ? res.data.items : [];
  } catch (e) {
    hint((e as Error).message, true);
    return;
  }
  const input = turns.reduce((sum, turn) => sum + Number(turn.tokens_in || 0), 0);
  const output = turns.reduce((sum, turn) => sum + Number(turn.tokens_out || 0), 0);
  const reviewer = turns
    .filter((turn) => turn.origin === "review_fix")
    .reduce((sum, turn) => sum + Number(turn.tokens_in || 0) + Number(turn.tokens_out || 0), 0);
  const title = $("#modal-title");
  if (title) title.textContent = t("composer.menu.contextUsage");
  const dl = $("#modal-download");
  if (dl) dl.style.display = "none";
  const body = $("#modal-body");
  if (!body) return;
  body.replaceChildren();
  const card = document.createElement("div");
  card.className = "prov-card";
  const h = document.createElement("div");
  h.className = "prov-h";
  h.textContent = t("context.tokens", (input + output).toLocaleString());
  card.appendChild(h);
  const meta = document.createElement("div");
  meta.className = "prov-meta";
  meta.textContent = composerCopy("usage", input.toLocaleString(), output.toLocaleString(), reviewer.toLocaleString());
  card.appendChild(meta);
  body.appendChild(card);
  $("#modal")?.classList.remove("hidden");
}


/**
 * The new-skill editor of Customize → Skills, opened over that tab. app.js
 * drew a second copy of the skill form in #modal (`skillEditor`); this port
 * called that name, which nothing defines, so the menu entry did nothing. The
 * seed travels on the editor state for the form to start from.
 */
export async function openSkillEditor(seed?: SkillSeed): Promise<void> {
  // Settings is its own chunk: the editor can open only once it has mounted.
  try {
    await openCustomize("skills");
  } catch (error) {
    reportFailure(error);
    return;
  }
  nestedEditor.value = seed ? { kind: "skill", name: null, seed } : { kind: "skill", name: null };
}

export async function saveCurrentAsSkill(): Promise<void> {
  if (!currentId.value) {
    await openSkillEditor();
    return;
  }
  let messages: Array<{ role?: string; content?: unknown }> = [];
  try {
    const data = await fetchRecentMessages(currentId.value, 500);
    messages = data.messages || [];
  } catch {
    messages = [];
  }
  const latestUser = [...messages].reverse().find((m) => m.role === "user");
  const latestAssistant = [...messages].reverse().find((m) => m.role === "assistant");
  const title =
    (_titleName.value || "research-workflow")
      .toLowerCase()
      .replace(/[^a-z0-9一-龥]+/g, "-")
      .replace(/^-|-$/g, "")
      .slice(0, 48) || "research-workflow";
  const request = String((latestUser && latestUser.content) || "").trim();
  const result = String((latestAssistant && latestAssistant.content) || "").trim();
  await openSkillEditor({
    name: title,
    description: request.replace(/\s+/g, " ").slice(0, 180),
    body: `# Purpose\n\n${request || "Describe when this workflow should be used."}\n\n# Procedure\n\n1. Reproduce the evidence-gathering and analysis workflow.\n2. Preserve data provenance, code, and generated artifacts.\n3. State uncertainty and do not overclaim beyond the evidence.\n\n# Example outcome\n\n${result.slice(0, 6000)}`,
  });
}

export async function requestReview(): Promise<void> {
  if (!currentId.value || running.value) return;
  running.value = true;
  enableComposer(false);
  $("#cancel-btn")?.classList.remove("hidden");
  hint(composerCopy("reviewing"), false, true);
  try {
    await v2(`/v2/sessions/${encodeURIComponent(currentId.value)}/reviews`, {
      method: "POST",
      body: {},
    });
    resumeWatch(currentId.value, _openGen.value);
  } catch (e) {
    turnDone("failed");
    hint((e as Error).message, true);
  }
}

export async function sessionOptionsMenu(anchor: Element): Promise<void> {
  if (consumeMenuToggle(anchor)) return;
  if (!currentId.value) return;
  openMenu(anchor, [
    {
      label: "全局科研严谨性与设置…",
      icon: "sliders",
      onClick: () => callLane("openCust", "review"),
    },
  ]);
}

export function sessionMenu(anchor: Element, fid: string): void {
  if (consumeMenuToggle(anchor)) return;
  const frame = (sessions.value as SessionLike[]).find((x) => x.id === fid) || {};
  const items: MenuItem[] = [{ label: t("folder.menu.rename"), icon: "pencil", onClick: () => void renameFrame(fid) }];
  if (frame.running || (fid === currentId.value && running.value)) {
    items.push({
      label: t("sessionMenu.cancel"),
      icon: "stop",
      onClick: async () => {
        try {
          const result = await cancelActiveTurnForSession(fid);
          if (cancelNamedTheRunningTurn(result)) markTurnStopping(fid);
        } catch (error) {
          hint(t("nb.action.failed", apiErrorText(error)), true);
        }
        void loadSessions();
      },
    });
  }
  items.push(
    { label: t("sessionMenu.exportMarkdown"), icon: "download", onClick: () => void exportSession(fid) },
    {
      label: t("sessionMenu.downloadArtifacts"),
      icon: "files",
      onClick: () => {
        const pid = frame.project_id || project.value || "";
        if (!pid) return;
        void (async () => {
          try {
            const pre = await v2<{ preflight_sha256?: string }>("/v2/exports/preflight", {
              method: "POST",
              body: { project_id: pid, session_id: fid, formats: ["zip"] },
            });
            const exp = await v2<{ id: string }>("/v2/exports", {
              method: "POST",
              body: {
                spec: { project_id: pid, session_id: fid, formats: ["zip"] },
                preflight_sha256: pre.data?.preflight_sha256 ?? "",
                keep: [],
              },
            });
            if (exp.data?.id) {
              downloadArtifactBundle(
                `/v2/exports/${encodeURIComponent(exp.data.id)}/file`,
                `${frame.name || frame.task_summary || "session"}-artifacts.zip`,
              );
            }
          } catch (error) {
            hint(t("toast.exportFailed", apiErrorText(error)), true);
          }
        })();
      },
    },
    {
      label: t("sessionMenu.viewNotebook"),
      icon: "notebook",
      onClick: async () => {
        if (fid !== currentId.value) await openConversation(fid, frame.project_id);
        callLane("setActiveTab", "notebook");
      },
    },
    { sep: true },
    { label: t("sessionMenu.duplicate"), icon: "copy", onClick: () => void duplicateSession(fid) },
    {
      label: t("common.delete"),
      icon: "trash-2",
      danger: true,
      onClick: () => {
        if (confirm(t("confirm.deleteSession"))) void deleteSession(fid);
      },
    },
  );
  openMenu(anchor, items);
}

export function exportSessionPackage(fid: string, frame: SessionLike = {}): void {
  const label = frame.name || frame.task_summary || "session";
  void v2<{ id: string }>(`/v2/sessions/${encodeURIComponent(fid)}/export/bundle`, {
    method: "POST",
    body: {},
  })
    .then((res) => {
      if (res.data?.id) {
        downloadArtifactBundle(
          `/v2/exports/${encodeURIComponent(res.data.id)}/file`,
          label.replace(/[^\w一-龥-]+/g, "_") + ".openscidesk-session.zip",
        );
      }
    })
    .catch((e) => hint(t("toast.exportFailed", apiErrorText(e)), true));
}

export function chooseSessionPackage(): void {
  hint(t("toast.importFailed", "Session package import is not supported in v1.0"), true);
}

export async function importSessionPackage(_file: File | null | undefined): Promise<void> {
  hint(t("toast.importFailed", "Session package import is not supported in v1.0"), true);
}

export function downloadArtifactBundle(url: string, filename: string): void {
  const link = document.createElement("a");
  link.href = url;
  link.download = filename || "artifacts.zip";
  document.body.appendChild(link);
  link.click();
  link.remove();
}

export function moveToFolderAt(_anchor: Element, _fid: string): void {
  hint(t("folder.move.failed", "Session folders are not supported in v1.0"), true);
}

export async function exportSession(fid: string): Promise<void> {
  const frame = (sessions.value as SessionLike[]).find((x) => x.id === fid);
  const title = frame?.name || frame?.task_summary || t("conv.title.default");
  const pid = frame?.project_id || project.value || "";
  try {
    const [d, arts] = await Promise.all([
      fetchAllMessages(fid),
      pid
        ? v2<PagedList<{ path?: string; title?: string; mime?: string }>>(
            `/v2/projects/${encodeURIComponent(pid)}/artifacts`,
          )
            .then((res) => (Array.isArray(res.data?.items) ? res.data.items : []))
            .catch(() => [])
        : Promise.resolve([]),
    ]);
    let md = "# " + title + "\n\n";
    if (d.complete === false) md += "> " + t("conv.exportTruncated") + "\n\n";
    (d.messages || []).forEach((m) => {
      const who = m.role === "user" ? "🧑 User" : "🤖 Assistant";
      const txt = Array.isArray(m.content)
        ? (m.content as Array<{ text?: string }>).map((b) => b.text || "").join("")
        : (m.content as string) || "";
      md += `## ${who}\n\n${txt}\n\n`;
    });
    if (arts.length) {
      md += "## 产物 Artifacts\n\n";
      arts.forEach((a) => {
        md += `- ${a.title || a.path || "artifact"} (${a.mime || ""})\n`;
      });
    }
    const blob = new Blob([md], { type: "text/markdown" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = title.replace(/[^\w一-龥-]+/g, "_") + ".md";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
    hint(t("toast.exportedMarkdown"));
  } catch (e) {
    hint(t("toast.exportFailed", apiErrorText(e)), true);
  }
}

export async function renameFrame(fid: string): Promise<void> {
  const f = (sessions.value as SessionLike[]).find((x) => x.id === fid);
  if (fid !== currentId.value) await openConversation(fid, f && f.project_id);
  const ct = $("#conv-title") as HTMLInputElement | null;
  ct?.focus();
  ct?.select();
}

export async function deleteSession(fid: string, hard = false): Promise<void> {
  try {
    if (hard) {
      await v2(`/v2/sessions/${encodeURIComponent(fid)}`, { method: "DELETE" });
    } else {
      await v2(`/v2/sessions/${encodeURIComponent(fid)}`, {
        method: "PATCH",
        body: { trash: true },
      });
    }
  } catch (e) {
    hint(t("toast.deleteFailed", apiErrorText(e)), true);
    return;
  }
  const wasCurrent = fid === currentId.value;
  const read = await loadSessions();
  if (read.status !== "loaded") {
    // A failed or superseded refresh keeps the rows it had, the deleted one
    // among them, and that row usually sorts first. It is gone either way.
    sessions.value = (sessions.value as SessionLike[]).filter((f) => f.id !== fid);
    renderSessions();
  }
  if (wasCurrent) {
    let ss = (sessions.value as SessionLike[]).filter((f) => f.id !== fid);
    if (project.value) ss = ss.filter((f) => f.project_id === project.value);
    if (ss.length && ss[0]?.id) void openConversation(ss[0].id, ss[0].project_id);
    else {
      clearConversationChrome();
      artifacts.value = [];
      callLane("renderFilesGrid");
    }
  }
}

export async function restoreSession(fid: string): Promise<void> {
  await v2(`/v2/sessions/${encodeURIComponent(fid)}`, {
    method: "PATCH",
    body: { restore: true },
  });
  await loadSessions();
}

export async function duplicateSession(fid: string): Promise<void> {
  const f = (sessions.value as SessionLike[]).find((x) => x.id === fid) || {};
  try {
    const res = await v2<SessionRow>(`/v2/sessions/${encodeURIComponent(fid)}/fork`, {
      method: "POST",
      body: { through_seq: Number(f.last_seq ?? 0), plain_text: false },
    });
    const nf = res.data;
    const nm = (f.name || f.task_summary || t("conv.title.default")) + t("session.duplicateSuffix");
    try {
      await v2<SessionRow>(`/v2/sessions/${encodeURIComponent(nf.id)}`, {
        method: "PATCH",
        body: { title: nm },
      });
    } catch {
      /* title is best-effort */
    }
    await loadSessions();
    void openConversation(nf.id, f.project_id || nf.project_id);
  } catch (e) {
    hint(t("toast.duplicateFailed", apiErrorText(e)), true);
  }
}

async function cancelActiveTurnForSession(
  sid: string,
): Promise<{ ok: boolean; execution_id?: string }> {
  let turnId = sid === currentId.value && pendingExecutionId.value ? String(pendingExecutionId.value) : "";
  if (!turnId) {
    const res = await v2<PagedList<TurnRow>>(`/v2/sessions/${encodeURIComponent(sid)}/turns?limit=50`);
    const active = (res.data?.items || []).find(
      (turn) => turn.status === "running" || turn.status === "waiting",
    );
    if (!active) return { ok: false };
    turnId = active.id;
  }
  await v2(`/v2/turns/${encodeURIComponent(turnId)}/cancel`, {
    method: "POST",
    body: {},
  });
  return { ok: true, execution_id: turnId };
}

/**
 * A cancel that the server accepted is not a cancel that finished.
 * Port of app.js:7823-7830.
 */
export function markTurnStopping(fid: string | null | undefined): void {
  if (!fid || fid !== currentId.value) return;
  // resumeWatch's staleness test includes `!running`, so with no local running
  // episode its first tick exits and nothing would ever clear the spinner. That
  // state is reachable: the sidebar row can still report `frame.running` after a
  // reconnect while this client already saw the turn end.
  if (!running.value) {
    turnDone("cancelled");
    return;
  }
  // Accepted is not terminal. Keep the authoritative running episode open
  // until frame_update (or the status watchdog) confirms the owner was
  // released; otherwise a reload can resurrect "Running" immediately after
  // this client claimed the turn had stopped.
  $("#cancel-btn")?.classList.add("hidden");
  hint(t("turn.stopping"), false, true);
  resumeWatch(fid, _openGen.value);
}

/**
 * An accepted cancel names the execution it stopped. Apply "Stopping…" only
 * when that is still the execution this client is running: the WebSocket can
 * deliver cancelled(A) and processing(B) -- a queued follow-up -- before the
 * HTTP response returns, and marking then would hide Stop and pin the spinner
 * on B, which nobody cancelled.
 */
export function cancelNamedTheRunningTurn(
  result: { ok?: boolean; execution_id?: unknown } | null | undefined,
): boolean {
  if (!result || !result.ok) return false;
  const named = result.execution_id == null ? "" : String(result.execution_id);
  const current = pendingExecutionId.value;
  return !named || !current || named === current;
}

export async function cancelTurn(): Promise<void> {
  // `currentId` can move while the request is in flight; the turn this cancel
  // was aimed at is the one markTurnStopping has to be told about.
  const fid = currentId.value;
  if (!fid) return;
  try {
    const result = await cancelActiveTurnForSession(fid);
    if (cancelNamedTheRunningTurn(result)) markTurnStopping(fid);
  } catch (error) {
    hint(t("nb.action.failed", apiErrorText(error)), true);
  }
}
