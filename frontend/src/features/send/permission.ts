/**
 * Permission gate cards. Port of app.js:6460-6614.
 *
 * DOM class names (`.perm-card`, `.perm-card.resolved`, `.allowed`, `.denied`)
 * are frozen — they are in the E2E contract. Registry is null-proto so keys
 * like `__proto__` cannot pollute.
 */

import { ApiError, v2 } from "../../api/v2Client";
import type { ApprovalRow, Decide, PagedList } from "../../api/v2Types";
import { LANG, t } from "../../i18n/runtime";
import { currentId } from "../../stores/session";
import { permCards, running } from "../../stores/stream";
import { el } from "../messages/dom";
import { down } from "../messages/scroll";
import { ensure } from "../messages/stream";
import { apiErrorText } from "../sessions/api";
import { hint } from "../sessions/chrome";
import { callLane } from "./host";
import { iconEl } from "./icon";

const PERM_SCOPE_KEYS: Record<string, string> = {
  once: "perm.scope.once",
  conversation: "perm.scope.conversation",
  session: "perm.scope.conversation",
  project: "perm.scope.project",
};

export function permScopeCn(s: string): string {
  return PERM_SCOPE_KEYS[s] ? t(PERM_SCOPE_KEYS[s]) : s;
}

type PermEvent = {
  decision_id?: string;
  approval_id?: string;
  frame_id?: string;
  session_id?: string;
  tool?: string;
  trigger?: string;
  title?: string;
  summary?: string;
  target?: string;
  action_sha256?: string;
  input?: Record<string, unknown>;
  sub_agent?: unknown;
  dangerous?: unknown;
  policy_review_kind?: string;
  resolved_file_path?: string;
  scopes?: string[];
  suggested_patterns?: string[];
  /** Pick-one options: the chosen id is sent as `answer`. */
  choices?: Array<{ id?: string; label?: string }>;
  allow?: unknown;
  decision?: string;
  scope?: string;
};

type PermHandle = {
  card: HTMLElement;
  allow: HTMLButtonElement;
  deny: HTMLButtonElement;
  resolved: boolean;
  resolution?: unknown;
};

function rec(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" ? (value as Record<string, unknown>) : {};
}

export function permActionLine(m: PermEvent): { mono: boolean; text: string } {
  const inp = rec(m.input);
  const tool = m.tool;
  if (tool === "bash") return { mono: true, text: String(inp.command || m.target || "") };
  if (
    tool === "write_file" ||
    tool === "edit_file" ||
    tool === "read_file" ||
    tool === "save_artifact"
  ) {
    return { mono: true, text: String(inp.path || inp.filename || m.target || "") };
  }
  if (tool === "web_fetch") return { mono: true, text: String(inp.url || m.target || "") };
  if (tool === "web_search" || tool === SEARCH_FALLBACK) {
    return { mono: false, text: "“" + String(inp.query || m.target || "") + "”" };
  }
  if (tool === "env_setup") {
    const packages = Array.isArray(inp.packages) ? inp.packages : [];
    return {
      mono: true,
      text: packages.length ? packages.join(" ") : String(inp.name || m.target || ""),
    };
  }
  if (tool === "mcp_call") {
    return { mono: true, text: String(inp.server || "") + "/" + String(inp.tool || "") };
  }
  if (tool === "delegate") {
    return { mono: false, text: String(inp.specialist || m.target || "") };
  }
  return { mono: true, text: String(m.target || "") };
}

export function defaultRememberScope(m: PermEvent): string {
  return m && m.dangerous ? "once" : "conversation";
}

/** Feature-local copy: `i18n/en.ts` / `zh.ts` are generated extracts of app.js. */
const RESOLVING_COPY: Record<"en" | "zh", string> = {
  en: "Decision received; it is still being recorded.",
  zh: "已收到决定，正在记录。",
};

/** Search fallback prompt for a quota-limited backend (`openai4s/host/search.py`). */
const SEARCH_FALLBACK = "web_search_fallback";
const CHOICE_COPY: Record<"en" | "zh", Record<string, string>> = {
  en: {
    title: "Search quota reached",
    sub: "Finish this search with another engine? Pick one and allow; deny and this search returns the quota error.",
    choose: "Use instead",
  },
  zh: {
    title: "搜索配额已用尽",
    sub: "要换用其他搜索引擎完成这次搜索吗？选一个引擎后允许；拒绝则这次搜索直接返回配额错误。",
    choose: "换用",
  },
};

function choiceCopy(key: string): string {
  return CHOICE_COPY[LANG === "zh" ? "zh" : "en"][key] || key;
}

function statusLine(card: HTMLElement): HTMLElement {
  let st = card.querySelector(".perm-status") as HTMLElement | null;
  if (!st) {
    st = el("div", "perm-status");
    card.appendChild(st);
  }
  return st;
}

/** Accepted, commit in flight: the buttons stay down until permission_resolved. */
function showResolving(card: HTMLElement): void {
  statusLine(card).textContent = RESOLVING_COPY[LANG === "zh" ? "zh" : "en"];
}

function registry(): Record<string, PermHandle> {
  let reg = permCards.value as Record<string, PermHandle> | null;
  if (!reg) {
    reg = Object.create(null) as Record<string, PermHandle>;
    permCards.value = reg;
  }
  return reg;
}

export function markPermCard(
  id: string,
  allowed: boolean,
  scope: string | null,
  resolution: unknown,
): void {
  const reg = registry();
  if (!Object.prototype.hasOwnProperty.call(reg, id)) return;
  const h = reg[id];
  if (!h) return;
  h.resolved = true;
  h.resolution = resolution || null;
  if (h.allow) h.allow.disabled = true;
  if (h.deny) h.deny.disabled = true;
  h.card.classList.add("resolved", allowed ? "allowed" : "denied");
  const st = statusLine(h.card);
  const res = rec(resolution);
  const afterRestart = res.resolution_context === "after_restart";
  st.textContent = afterRestart
    ? allowed
      ? t("perm.status.afterRestartAllowed")
      : t("perm.status.afterRestartDenied")
    : allowed
      ? scope && scope !== "once"
        ? t("perm.status.allowedScope", permScopeCn(scope))
        : t("perm.status.allowed")
      : t("perm.status.denied");
  const oldContinue = h.card.querySelector(".perm-continue");
  if (oldContinue) oldContinue.remove();
  if (allowed && res.requires_continue === true) {
    const cont = el("button", "perm-continue", t("perm.btn.continueReplan")) as HTMLButtonElement;
    cont.onclick = async () => {
      if (running.value) {
        hint(t("toast.running"), false, true);
        return;
      }
      cont.disabled = true;
      try {
        await callLane("send", t("perm.continuePrompt"));
      } finally {
        if (cont.isConnected && !running.value) cont.disabled = false;
      }
    };
    h.card.appendChild(cont);
  }
}

export function renderPermissionCard(m: PermEvent): void {
  const id = String(m.decision_id || "");
  if (!id) return;
  const reg = registry();
  const prev = Object.prototype.hasOwnProperty.call(reg, id) ? reg[id] : undefined;
  if (prev && prev.card && prev.card.isConnected) return;
  let host: HTMLElement | null = null;
  try {
    const st = ensure();
    host = st && st.wrap ? st.wrap : null;
  } catch {
    host = null;
  }
  if (!host && typeof document !== "undefined") {
    host = document.getElementById("messages");
  }
  if (!host) return;
  const card = el("div", "perm-card");
  const head = el("div", "perm-head");
  head.appendChild(iconEl("lock", 15, "perm-ic"));
  const fallback = m.tool === SEARCH_FALLBACK;
  head.appendChild(
    el(
      "span",
      "perm-title",
      fallback ? choiceCopy("title") : m.title || t("perm.title.run", m.tool),
    ),
  );
  if (m.sub_agent) head.appendChild(el("span", "perm-badge", t("perm.badge.subAgent")));
  if (m.dangerous) head.appendChild(el("span", "perm-badge danger", t("perm.badge.dangerous")));
  card.appendChild(head);
  card.appendChild(
    el("div", "perm-sub", fallback ? choiceCopy("sub") : t("perm.sub.approvalNeeded")),
  );
  const act = permActionLine(m);
  if (act.text) card.appendChild(el("div", "perm-detail" + (act.mono ? " mono" : ""), act.text));
  const fileReviewKeys: Record<string, string> = {
    credential_path: "perm.review.credential_path",
    dynamic_file_search: "perm.review.dynamic_file_search",
    unreviewable_path: "perm.review.unreviewable_path",
    verification_failed: "perm.review.verification_failed",
  };
  const fileReviewKey = m.policy_review_kind ? fileReviewKeys[m.policy_review_kind] : undefined;
  if (fileReviewKey) {
    card.appendChild(el("div", "perm-sub", t(fileReviewKey)));
    if (m.resolved_file_path) {
      card.appendChild(
        el("div", "perm-detail mono", t("perm.lbl.resolvedPath", m.resolved_file_path)),
      );
    }
  }

  const choices = (m.choices || []).filter((c) => c && c.id);
  let choice = choices.length ? String(choices[0]?.id) : "";
  if (choices.length) {
    card.appendChild(el("div", "perm-lbl", choiceCopy("choose")));
    const choiceRow = el("div", "perm-scope perm-choices");
    const choiceSegs: HTMLElement[] = [];
    choices.forEach((c) => {
      const id = String(c.id);
      const b = el("button", "perm-seg" + (id === choice ? " active" : ""), c.label || id);
      b.setAttribute("data-choice", id);
      b.onclick = () => {
        choice = id;
        choiceSegs.forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
      };
      choiceSegs.push(b);
      choiceRow.appendChild(b);
    });
    card.appendChild(choiceRow);
  }

  let scope = defaultRememberScope(m);
  if (scope === "global") scope = "project";
  card.appendChild(el("div", "perm-lbl", t("perm.lbl.rememberScope")));
  const scRow = el("div", "perm-scope");
  const segs: Record<string, HTMLElement> = {};
  const allowedScopes = (m.scopes || ["once", "conversation", "project"]).filter(
    (s) => s !== "global",
  );
  const scopeList = allowedScopes.length ? allowedScopes : ["once", "conversation", "project"];
  if (!scopeList.includes(scope)) scope = scopeList[0] || "once";
  scopeList.forEach((s) => {
    const b = el("button", "perm-seg" + (s === scope ? " active" : ""), permScopeCn(s));
    b.onclick = () => {
      scope = s;
      Object.values(segs).forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
    };
    segs[s] = b;
    scRow.appendChild(b);
  });
  card.appendChild(scRow);

  const fb = el("input", "perm-fb") as HTMLInputElement;
  fb.type = "text";
  fb.placeholder = t("perm.placeholder.denyReason");
  card.appendChild(fb);

  const btns = el("div", "perm-btns");
  const allow = el("button", "perm-allow", t("perm.btn.allow")) as HTMLButtonElement;
  const deny = el("button", "perm-deny", t("perm.btn.deny")) as HTMLButtonElement;
  const actionSha = String(m.action_sha256 || "");
  const sid = String(m.session_id || m.frame_id || currentId.value || "");
  const submit = async (ok: boolean): Promise<void> => {
    allow.disabled = deny.disabled = true;
    const wireScope: Decide["scope"] =
      scope === "conversation" || scope === "session"
        ? "session"
        : scope === "project"
          ? "project"
          : "once";
    const body: Decide = {
      decision: ok ? "approved" : "denied",
      action_sha256: actionSha,
      scope: wireScope,
      ...(choices.length
        ? { answer: choice }
        : !ok && fb.value.trim()
          ? { answer: fb.value.trim() }
          : {}),
    };
    let resolution: unknown;
    try {
      const res = await v2<Record<string, unknown>>(
        `/v2/approvals/${encodeURIComponent(id)}/decide`,
        { method: "POST", body },
      );
      resolution = res.data;
      const recRes = rec(resolution);
      if (res.status === 202 || recRes.code === "decision_resolving") {
        showResolving(card);
        return;
      }
      if (!resolution) {
        throw new Error("permission decision was not accepted");
      }
    } catch (e) {
      if (e instanceof ApiError && e.status === 409 && e.code === "action_changed") {
        // Refetch the approval so the card displays the updated action & sha256.
        try {
          const query = sid ? `?sid=${encodeURIComponent(sid)}` : "";
          const fresh = await v2<PagedList<ApprovalRow>>(`/v2/approvals${query}`);
          const updated = (fresh.data?.items || []).find((a) => a.id === id);
          if (updated && updated.status === "pending") {
            card.remove();
            delete reg[id];
            renderPermissionCard({
              decision_id: updated.id,
              approval_id: updated.id,
              frame_id: updated.session_id ?? sid,
              session_id: updated.session_id ?? sid,
              tool: updated.trigger,
              trigger: updated.trigger,
              title: updated.summary,
              summary: updated.summary,
              target:
                typeof updated.action === "string"
                  ? updated.action
                  : JSON.stringify(updated.action),
              action_sha256: updated.action_sha256,
              scope: updated.scope,
            });
            hint(t("toast.submitFailed", apiErrorText(e)), true);
            return;
          }
        } catch {
          /* fall through to re-enabling buttons */
        }
      }
      if (e instanceof ApiError && e.status === 409 && e.code === "approval_already_decided") {
        try {
          const query = sid ? `?sid=${encodeURIComponent(sid)}` : "";
          const fresh = await v2<PagedList<ApprovalRow>>(`/v2/approvals${query}`);
          const updated = (fresh.data?.items || []).find((a) => a.id === id);
          markPermCard(
            id,
            updated ? updated.status === "approved" : ok,
            updated?.scope ?? wireScope,
            updated ?? null,
          );
          return;
        } catch {
          markPermCard(id, ok, wireScope, null);
          return;
        }
      }
      const err = e as { body?: { output_committed?: unknown } } | null;
      const committed = !!(err && err.body && err.body.output_committed);
      if (!committed) allow.disabled = deny.disabled = false;
      hint(t("toast.submitFailed", apiErrorText(e)), true);
      return;
    }
    markPermCard(id, ok, wireScope, resolution);
  };
  allow.onclick = () => void submit(true);
  deny.onclick = () => void submit(false);
  btns.appendChild(allow);
  btns.appendChild(deny);
  card.appendChild(btns);

  host.appendChild(card);
  reg[id] = { card, allow, deny, resolved: false };
  down();
}

export function resolvePermissionCard(m: PermEvent): void {
  const id = String(m.decision_id || "");
  const reg = registry();
  if (!Object.prototype.hasOwnProperty.call(reg, id)) return;
  const h = reg[id];
  if (h && !h.resolved) markPermCard(id, !!m.allow, m.scope || null, m);
}
