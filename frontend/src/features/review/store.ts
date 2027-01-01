import { computed, signal } from "@preact/signals";
import {
  classifyReviewError,
  createReview,
  fixReview,
  getReview,
  listSessionReviews,
  patchFinding,
  type ReviewApiOptions,
  type ReviewErrorState,
  type ReviewFixResponse,
} from "./api";
import type {
  FindingPatchBody,
  FindingRow,
  ReviewPayload,
  ReviewStart,
} from "../../api/v2Types";

export const reviews = signal<ReviewPayload[]>([]);
export const selectedReviewId = signal<string | null>(null);
export const reviewSessionId = signal<string | null>(null);
export const reviewLoading = signal(false);
export const reviewMutating = signal(false);
export const reviewError = signal<ReviewErrorState | null>(null);

export const activeReview = computed<ReviewPayload | null>(() => {
  const list = reviews.value;
  if (!list.length) return null;
  const sel = selectedReviewId.value;
  if (sel) {
    const hit = list.find((r) => r.id === sel);
    if (hit) return hit;
  }
  return list[0] ?? null;
});

let requestSeq = 0;

function upsertReview(updated: ReviewPayload): void {
  const idx = reviews.value.findIndex((r) => r.id === updated.id);
  if (idx >= 0) {
    const copy = reviews.value.slice();
    copy[idx] = updated;
    reviews.value = copy;
  } else {
    reviews.value = [updated, ...reviews.value];
  }
}

function replaceFinding(updated: FindingRow): void {
  reviews.value = reviews.value.map((rev) => {
    if (rev.id !== updated.review_id) return rev;
    const findings = rev.findings.map((f) => (f.id === updated.id ? updated : f));
    return { ...rev, findings };
  });
}

export async function refreshReviews(
  sid: string,
  opts: ReviewApiOptions = {},
): Promise<ReviewPayload[]> {
  const ownSeq = ++requestSeq;
  reviewSessionId.value = sid;
  reviewLoading.value = true;
  try {
    const page = await listSessionReviews(sid, opts);
    if (ownSeq !== requestSeq) return reviews.value;
    reviews.value = page.items;
    if (
      selectedReviewId.value &&
      !page.items.some((r) => r.id === selectedReviewId.value)
    ) {
      selectedReviewId.value = page.items[0]?.id ?? null;
    } else if (!selectedReviewId.value && page.items[0]) {
      selectedReviewId.value = page.items[0].id;
    }
    reviewError.value = null;
    return page.items;
  } catch (err) {
    if (ownSeq !== requestSeq) return reviews.value;
    reviewError.value = classifyReviewError(err);
    return [];
  } finally {
    if (ownSeq === requestSeq) {
      reviewLoading.value = false;
    }
  }
}

export async function fetchReview(
  rid: string,
  opts: ReviewApiOptions = {},
): Promise<ReviewPayload | null> {
  reviewLoading.value = true;
  try {
    const row = await getReview(rid, opts);
    upsertReview(row);
    selectedReviewId.value = row.id;
    reviewError.value = null;
    return row;
  } catch (err) {
    reviewError.value = classifyReviewError(err);
    return null;
  } finally {
    reviewLoading.value = false;
  }
}

export async function triggerReview(
  sid: string,
  target: ReviewStart = {},
  opts: ReviewApiOptions = {},
): Promise<ReviewPayload | null> {
  reviewMutating.value = true;
  reviewError.value = null;
  try {
    const created = await createReview(sid, target, opts);
    upsertReview(created);
    selectedReviewId.value = created.id;
    return created;
  } catch (err) {
    reviewError.value = classifyReviewError(err);
    return null;
  } finally {
    reviewMutating.value = false;
  }
}

export async function runReviewFix(
  rid: string,
  opts: ReviewApiOptions = {},
): Promise<ReviewFixResponse | null> {
  reviewMutating.value = true;
  reviewError.value = null;
  try {
    const result = await fixReview(rid, opts);
    reviews.value = reviews.value.map((rev) =>
      rev.id === rid ? { ...rev, attempt: result.attempt } : rev,
    );
    return result;
  } catch (err) {
    reviewError.value = classifyReviewError(err);
    return null;
  } finally {
    reviewMutating.value = false;
  }
}

export async function updateFindingStatus(
  fid: string,
  status: FindingPatchBody["status"],
  opts: ReviewApiOptions = {},
): Promise<FindingRow | null> {
  reviewMutating.value = true;
  reviewError.value = null;
  try {
    const updated = await patchFinding(fid, status, opts);
    replaceFinding(updated);
    return updated;
  } catch (err) {
    reviewError.value = classifyReviewError(err);
    return null;
  } finally {
    reviewMutating.value = false;
  }
}

export function clearReviewError(): void {
  reviewError.value = null;
}

export function resetReviewStore(): void {
  requestSeq += 1;
  reviews.value = [];
  selectedReviewId.value = null;
  reviewSessionId.value = null;
  reviewLoading.value = false;
  reviewMutating.value = false;
  reviewError.value = null;
}
