import { useState } from "preact/hooks";
import { LANG, t } from "../../i18n";
import { api, apiErrorText } from "../../features/customize/api";
import { refreshCustTab } from "../../features/customize/actions";
import { confirmAction, hint } from "../../features/customize/host";
import { currentId } from "../../stores/session";
import { useTabRead } from "./hooks";
import { Hdr, IconGhost, Note } from "./ui";

type ApprovalItem = {
  id: string;
  project_id?: string | null;
  session_id?: string | null;
  trigger?: string;
  rule?: string;
  summary?: string;
  status?: string;
  scope?: string;
  action_sha256?: string;
  revoked_at?: number | null;
};

function isPending(item: ApprovalItem): boolean {
  return item.status === "pending";
}

function isActiveGrant(item: ApprovalItem): boolean {
  return (
    item.status === "approved" &&
    (item.scope === "session" || item.scope === "project") &&
    !item.revoked_at
  );
}

function parseApprovals(data: unknown): ApprovalItem[] {
  if (!data || typeof data !== "object") return [];
  const items = (data as { items?: unknown }).items;
  if (!Array.isArray(items)) return [];
  return items.filter(
    (entry): entry is ApprovalItem =>
      !!entry && typeof entry === "object" && typeof (entry as ApprovalItem).id === "string",
  );
}

function ResetRow({ grants }: { grants: ApprovalItem[] }) {
  const [busy, setBusy] = useState(false);
  return (
    <div class="cust-row">
      <div class="info">
        <div class="nm">{t("cust.perm.resetName")}</div>
        <div class="ds">{t("cust.perm.resetDesc")}</div>
      </div>
      <button
        type="button"
        class="outline-btn small"
        disabled={busy || !grants.length}
        onClick={async () => {
          if (!grants.length || !confirmAction(t("cust.perm.resetConfirm"))) return;
          setBusy(true);
          try {
            const results = await Promise.allSettled(
              grants.map((g) => api(`/v2/grants/${encodeURIComponent(g.id)}`, { method: "DELETE" })),
            );
            const failed = results.find((r): r is PromiseRejectedResult => r.status === "rejected");
            refreshCustTab("permissions");
            if (failed) {
              hint(t("toast.failed", apiErrorText(failed.reason)), true);
            } else {
              hint(t("toast.perm.resetDone"));
            }
          } finally {
            setBusy(false);
          }
        }}
      >
        {t("cust.perm.resetBtn")}
      </button>
    </div>
  );
}

function PendingApprovalRow({ item }: { item: ApprovalItem }) {
  const [busy, setBusy] = useState(false);
  const decide = async (decision: "approved" | "denied", scope: "once" | "session") => {
    setBusy(true);
    try {
      await api(`/v2/approvals/${encodeURIComponent(item.id)}/decide`, {
        method: "POST",
        body: JSON.stringify({
          decision,
          action_sha256: item.action_sha256 || "",
          scope,
        }),
      });
      hint(t("toast.perm.ruleUpdated"));
      refreshCustTab("permissions");
    } catch (e) {
      hint(t("toast.perm.updateFailed", apiErrorText(e)), true);
      refreshCustTab("permissions");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div class="perm-rule" data-approval-id={item.id}>
      <span class="perm-rtool">{item.rule || item.trigger || "approval"}</span>
      <span class="perm-rpat mono">{item.summary || item.id}</span>
      <button
        type="button"
        class="outline-btn small"
        data-decide="once"
        disabled={busy}
        onClick={() => void decide("approved", "once")}
      >
        {t("perm.btn.allow")}
      </button>
      <button
        type="button"
        class="outline-btn small"
        data-decide="session"
        disabled={busy}
        onClick={() => void decide("approved", "session")}
      >
        {LANG === "en" ? "Allow session" : "本会话允许"}
      </button>
      <button
        type="button"
        class="outline-btn small"
        data-decide="deny"
        disabled={busy}
        onClick={() => void decide("denied", "once")}
      >
        {t("perm.btn.deny")}
      </button>
    </div>
  );
}

function GrantRow({ item }: { item: ApprovalItem }) {
  const [busy, setBusy] = useState(false);
  return (
    <div class="perm-rule" data-grant-id={item.id}>
      <span class="perm-rtool">{item.rule || item.trigger || "grant"}</span>
      <span class="perm-rpat mono">{item.summary || item.scope || item.id}</span>
      <span class="osd-badge">{item.scope}</span>
      <IconGhost
        name="trash-2"
        title={t("common.delete")}
        onClick={async () => {
          if (busy) return;
          setBusy(true);
          try {
            await api(`/v2/grants/${encodeURIComponent(item.id)}`, { method: "DELETE" });
            refreshCustTab("permissions");
          } catch (e) {
            hint(t("toast.deleteFailed", apiErrorText(e)), true);
          } finally {
            setBusy(false);
          }
        }}
      />
    </div>
  );
}

export function PermissionsTab() {
  const [note, setNote] = useState<string | null>(null);
  const [items, setItems] = useState<ApprovalItem[] | null>(null);

  useTabRead(
    "permissions",
    async (current) => {
      if (!currentId.value) {
        setNote(t("cust.perm.noSessionNote"));
      } else {
        setNote(null);
      }
      const next = await api("/v2/approvals");
      if (!current()) return;
      setItems(parseApprovals(next));
    },
    setNote,
  );

  const pending = (items || []).filter(isPending);
  const grants = (items || []).filter(isActiveGrant);

  return (
    <div>
      <Hdr title={t("cust.perm.title")} sub={t("cust.perm.desc")} />
      {note ? <Note>{note}</Note> : null}
      {items ? (
        <>
          <div class="perm-sec">
            <div class="perm-sec-h">
              {LANG === "en" ? "Pending approvals" : "待审批请求"}
            </div>
            {!pending.length ? (
              <Note>{LANG === "en" ? "No pending approvals." : "当前无待审批请求。"}</Note>
            ) : null}
            {pending.map((item) => (
              <PendingApprovalRow key={item.id} item={item} />
            ))}
          </div>
          <div class="perm-sec">
            <div class="perm-sec-h">
              {LANG === "en" ? "Active standing grants" : "已生效长期授权"}
            </div>
            {!grants.length ? <Note>{t("cust.perm.noRules")}</Note> : null}
            {grants.map((item) => (
              <GrantRow key={item.id} item={item} />
            ))}
          </div>
        </>
      ) : null}
      <ResetRow grants={grants} />
    </div>
  );
}
