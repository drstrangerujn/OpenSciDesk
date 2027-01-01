import { revokeGrantAction } from "../../features/attention/api";
import { attentionT } from "../../features/attention/copy";
import {
  approvalActionError,
  approvalBusyId,
  attentionCards,
  pendingApprovals,
  standingGrants,
} from "../../features/attention/state";
import { AttentionCard } from "./AttentionCard";

export function AttentionStream() {
  const cards = attentionCards.value;
  const approvals = pendingApprovals.value;
  const grants = standingGrants.value;
  const err = approvalActionError.value;
  const approvalById = new Map(approvals.map((row) => [row.id, row]));

  if (!cards.length && !grants.length && !err) return null;
  return (
    <>
      <div class="col-title">
        <span class="attn-title-mark" aria-hidden="true" />
        <span>{attentionT("attention.title")}</span>
        <span class="attn-count">{cards.length}</span>
      </div>
      {err ? (
        <div class="attn-error" role="alert">
          {err}
        </div>
      ) : null}
      {cards.length > 0 && (
        <div class="attn-list">
          {cards.map((card) => (
            <AttentionCard
              key={card.id}
              card={card}
              approval={
                card.sourceKind === "approval"
                  ? approvalById.get(card.sourceId)
                  : undefined
              }
            />
          ))}
        </div>
      )}
      {grants.length > 0 && (
        <div class="attn-grants">
          <div class="attn-grants-title">{attentionT("attention.grants.title")}</div>
          <ul class="attn-grants-list">
            {grants.map((grant) => (
              <li key={grant.id} class="attn-grant-row" data-grant-id={grant.id}>
                <span class="attn-grant-info">
                  {grant.trigger}: {grant.rule} (
                  {attentionT(
                    grant.scope === "project"
                      ? "attention.grants.scope.project"
                      : "attention.grants.scope.session",
                  )}
                  )
                </span>
                <button
                  type="button"
                  class="attn-btn attn-revoke-btn"
                  disabled={approvalBusyId.value === grant.id}
                  onClick={() => void revokeGrantAction(grant.id)}
                >
                  {attentionT("attention.grants.revoke")}
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}
    </>
  );
}
