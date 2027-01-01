import { useState } from "preact/hooks";
import type { ApprovalRow } from "../../api/v2Types";
import {
  GRANTABLE_TRIGGERS,
  decideApprovalAction,
} from "../../features/attention/api";
import { attentionT } from "../../features/attention/copy";
import { applyNavigation } from "../../features/attention/navigate";
import { approvalBusyId } from "../../features/attention/state";
import type { AttentionCardModel } from "../../features/attention/types";

type Props = {
  card: AttentionCardModel;
  approval?: ApprovalRow;
};

type ScopeOption = "once" | "session" | "project";

export function AttentionCard({ card, approval }: Props) {
  const [scope, setScope] = useState<ScopeOption>("once");
  const [answer, setAnswer] = useState("");
  const busy = approval !== undefined && approvalBusyId.value === approval.id;
  const grantable =
    approval !== undefined && GRANTABLE_TRIGGERS.has(approval.trigger);

  const open = () => {
    void applyNavigation(card.navigation);
  };
  const hintBase = card.actionHint.split(":")[0] || card.actionHint;

  const decide = (decision: "approved" | "denied") => {
    if (!approval) return;
    const effectiveScope: ScopeOption =
      decision === "approved" && grantable ? scope : "once";
    void decideApprovalAction(approval.id, {
      decision,
      action_sha256: approval.action_sha256,
      scope: effectiveScope,
      ...(answer.trim() ? { answer: answer.trim() } : {}),
    });
  };

  if (approval && approval.status === "pending") {
    return (
      <div
        class={`attn-card attn-card-approval severity-${card.severity}`}
        data-kind={card.sourceKind}
        data-state={card.state}
        data-dock={card.navigation.dock}
        data-frame-id={card.frameId}
        data-surface={card.navigation.surface}
        data-approval-id={approval.id}
        data-action-sha256={approval.action_sha256}
      >
        <button type="button" class="attn-body attn-open" onClick={open}>
          <div class="attn-title">{card.title}</div>
          <div class="attn-sub">
            {card.projectName ? (
              <span class="attn-project">{card.projectName}</span>
            ) : null}
            {card.projectName ? <span class="attn-dot">·</span> : null}
            <span class="attn-kind">{card.kindLabel}</span>
            <span class="attn-rule">{approval.rule}</span>
          </div>
        </button>

        <div class="attn-approval-controls">
          {grantable && (
            <select
              class="attn-scope-select"
              aria-label={attentionT("attention.approval.scope")}
              value={scope}
              disabled={busy}
              onChange={(e) =>
                setScope((e.currentTarget as HTMLSelectElement).value as ScopeOption)
              }
            >
              <option value="once">{attentionT("attention.approval.scope.once")}</option>
              <option value="session">
                {attentionT("attention.approval.scope.session")}
              </option>
              <option value="project">
                {attentionT("attention.approval.scope.project")}
              </option>
            </select>
          )}
          <input
            type="text"
            class="attn-answer-input"
            placeholder={attentionT("attention.approval.answerPlaceholder")}
            value={answer}
            disabled={busy}
            onInput={(e) => setAnswer((e.currentTarget as HTMLInputElement).value)}
          />
          <button
            type="button"
            class="attn-btn attn-approve-btn"
            disabled={busy}
            onClick={() => decide("approved")}
          >
            {attentionT("attention.approval.approve")}
          </button>
          <button
            type="button"
            class="attn-btn attn-deny-btn"
            disabled={busy}
            onClick={() => decide("denied")}
          >
            {attentionT("attention.approval.deny")}
          </button>
        </div>
      </div>
    );
  }

  return (
    <button
      type="button"
      class={`attn-card severity-${card.severity}`}
      data-kind={card.sourceKind}
      data-state={card.state}
      data-dock={card.navigation.dock}
      data-frame-id={card.frameId}
      data-surface={card.navigation.surface}
      onClick={open}
    >
      <div class="attn-body">
        <div class="attn-title">{card.title}</div>
        <div class="attn-sub">
          {card.projectName ? (
            <span class="attn-project">{card.projectName}</span>
          ) : null}
          {card.projectName ? <span class="attn-dot">·</span> : null}
          <span class="attn-kind">{card.kindLabel}</span>
        </div>
      </div>
      <div class="attn-foot">
        <span class={`attn-hint hint-${hintBase}`}>{card.actionLabel}</span>
        {card.updatedLabel ? <span class="attn-when">{card.updatedLabel}</span> : null}
      </div>
    </button>
  );
}
