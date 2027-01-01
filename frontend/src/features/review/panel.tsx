import { useEffect } from "preact/hooks";
import type { FindingRow, ReviewPayload, ReviewStart } from "../../api/v2Types";
import { formatReviewErrorMessage } from "./api";
import {
  canAutoFixReview,
  countOpenFindings,
  getBadgeMeta,
  type ReviewBadge,
} from "./badge";
import { reviewT } from "./copy";
import {
  activeReview,
  refreshReviews,
  reviewError,
  reviewLoading,
  reviewMutating,
  reviews,
  runReviewFix,
  selectedReviewId,
  triggerReview,
  updateFindingStatus,
} from "./store";

export function ReviewBadgeChip({ badge }: { badge: ReviewBadge }) {
  const meta = getBadgeMeta(badge);
  return (
    <span class={meta.className} data-badge={meta.badge} data-tone={meta.tone}>
      {meta.label}
    </span>
  );
}

function FindingCard({
  finding,
  busy,
  onToggle,
}: {
  finding: FindingRow;
  busy: boolean;
  onToggle: (finding: FindingRow) => void;
}) {
  const dismissed = finding.status === "dismissed";
  return (
    <article
      class={`rv-finding rv-sev-${finding.severity} rv-status-${finding.status}`}
      data-finding-id={finding.id}
      data-status={finding.status}
    >
      <div class="rv-finding-head">
        <span class="rv-chip rv-sev-chip">
          {reviewT(`review.severity.${finding.severity}`)}
        </span>
        <span class="rv-chip">{finding.rule}</span>
        <span class="rv-chip rv-status-chip">
          {reviewT(`review.status.${finding.status}`)}
        </span>
        {finding.status !== "fixed" && (
          <button
            type="button"
            class="outline-btn small rv-toggle-btn"
            disabled={busy}
            onClick={() => onToggle(finding)}
          >
            {dismissed ? reviewT("review.reopen") : reviewT("review.dismiss")}
          </button>
        )}
      </div>
      {finding.quote ? (
        <div class="rv-finding-row">
          <span class="rv-lbl">{reviewT("review.meta.quote")}</span>
          <blockquote class="rv-quote">{finding.quote}</blockquote>
        </div>
      ) : null}
      <div class="rv-finding-row">
        <span class="rv-lbl">{reviewT("review.meta.problem")}</span>
        <p class="rv-text">{finding.problem}</p>
      </div>
      {finding.fix ? (
        <div class="rv-finding-row">
          <span class="rv-lbl">{reviewT("review.meta.fix")}</span>
          <p class="rv-text">{finding.fix}</p>
        </div>
      ) : null}
    </article>
  );
}

export interface ReviewPanelProps {
  sessionId: string;
  target?: ReviewStart;
  onFixStarted?: (turnId: string) => void;
}

export function ReviewPanel({ sessionId, target, onFixStarted }: ReviewPanelProps) {
  const list = reviews.value;
  const current = activeReview.value;
  const loading = reviewLoading.value;
  const busy = reviewMutating.value;
  const err = reviewError.value;

  useEffect(() => {
    void refreshReviews(sessionId);
  }, [sessionId]);

  const handleToggle = (finding: FindingRow) => {
    const next = finding.status === "dismissed" ? "open" : "dismissed";
    void updateFindingStatus(finding.id, next);
  };

  const handleFix = async (review: ReviewPayload) => {
    const res = await runReviewFix(review.id);
    if (res && onFixStarted) {
      onFixStarted(res.turn_id);
    }
  };

  const counts = current ? countOpenFindings(current.findings) : null;

  return (
    <section class="rv-panel" data-session-id={sessionId}>
      <header class="rv-head">
        <div>
          <h3 class="rv-title">{reviewT("review.title")}</h3>
          <p class="rv-sub">{reviewT("review.subtitle")}</p>
        </div>
        <div class="rv-head-actions">
          <button
            type="button"
            class="outline-btn small rv-refresh-btn"
            disabled={loading || busy}
            onClick={() => void refreshReviews(sessionId)}
          >
            {reviewT("review.refresh")}
          </button>
          <button
            type="button"
            class="primary-btn small rv-run-btn"
            disabled={busy}
            onClick={() => void triggerReview(sessionId, target)}
          >
            {busy ? reviewT("review.running") : reviewT("review.run")}
          </button>
        </div>
      </header>

      {err ? (
        <div
          class={`rv-error rv-error-${err.kind}`}
          role="alert"
          data-error-kind={err.kind}
          data-error-code={err.code}
        >
          {formatReviewErrorMessage(err)}
        </div>
      ) : null}

      {loading && !list.length ? (
        <p class="rv-empty">{reviewT("review.loading")}</p>
      ) : null}

      {!loading && !list.length ? (
        <p class="rv-empty">{reviewT("review.empty")}</p>
      ) : null}

      {list.length > 1 ? (
        <div class="rv-tabs" role="tablist">
          {list.map((rev) => (
            <button
              key={rev.id}
              type="button"
              role="tab"
              aria-selected={current?.id === rev.id ? "true" : "false"}
              class={`rv-tab ${current?.id === rev.id ? "active" : ""}`}
              onClick={() => {
                selectedReviewId.value = rev.id;
              }}
            >
              <ReviewBadgeChip badge={rev.badge} />
            </button>
          ))}
        </div>
      ) : null}

      {current ? (
        <div class="rv-detail" data-review-id={current.id}>
          <div class="rv-summary">
            <ReviewBadgeChip badge={current.badge} />
            {current.badge_note ? (
              <span class="rv-note">{current.badge_note}</span>
            ) : null}
            {counts ? (
              <span class="rv-meta">
                {reviewT("review.meta.openCount", counts.total)}
              </span>
            ) : null}
            <span class="rv-meta">
              {reviewT("review.meta.gates", current.gate_status)}
            </span>
            <span class="rv-meta">
              {reviewT("review.meta.llm", current.llm_status)}
            </span>
            {current.model ? (
              <span class="rv-meta">
                {reviewT("review.meta.model", current.model)}
              </span>
            ) : null}
            {current.latency_ms != null ? (
              <span class="rv-meta">
                {reviewT("review.meta.latency", current.latency_ms)}
              </span>
            ) : null}
            <span class="rv-meta">
              {reviewT("review.fixAttempts", current.attempt)}
            </span>
            <button
              type="button"
              class="primary-btn small rv-fix-btn"
              disabled={busy || !canAutoFixReview(current)}
              onClick={() => void handleFix(current)}
            >
              {busy ? reviewT("review.fixing") : reviewT("review.fix")}
            </button>
          </div>

          {current.findings.length === 0 ? (
            <p class="rv-empty">{reviewT("review.noFindings")}</p>
          ) : (
            <div class="rv-findings">
              {current.findings.map((finding) => (
                <FindingCard
                  key={finding.id}
                  finding={finding}
                  busy={busy}
                  onToggle={handleToggle}
                />
              ))}
            </div>
          )}
        </div>
      ) : null}
    </section>
  );
}
