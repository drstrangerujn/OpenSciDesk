import { ApiError, v2, type FetchLike } from "../../api/v2Client";
import type {
  FindingPatchBody,
  FindingRow,
  PagedList,
  ReviewPayload,
  ReviewStart,
} from "../../api/v2Types";
import { reviewT } from "./copy";

export type { FindingPatchBody, FindingRow, PagedList, ReviewPayload, ReviewStart };

export interface ReviewApiOptions {
  signal?: AbortSignal;
  fetchImpl?: FetchLike;
}

export interface ReviewFixResponse {
  review_id: string;
  attempt: number;
  findings_targeted: number;
  turn_id: string;
  turn_status: string;
}

export type ReviewErrorKind =
  | "fix_limit"
  | "reviewer_unavailable"
  | "read_only_chat"
  | "not_found"
  | "unknown";

export interface ReviewErrorState {
  status: number;
  code: string;
  kind: ReviewErrorKind;
  message: string;
}

function encode(value: string): string {
  return encodeURIComponent(value);
}

export function classifyReviewError(error: unknown): ReviewErrorState {
  if (error instanceof ApiError) {
    let kind: ReviewErrorKind = "unknown";
    if (error.status === 409 && error.code === "fix_limit") {
      kind = "fix_limit";
    } else if (error.status === 409 && error.code === "read_only_chat") {
      kind = "read_only_chat";
    } else if (error.status === 503 && error.code === "reviewer_unavailable") {
      kind = "reviewer_unavailable";
    } else if (error.status === 404) {
      kind = "not_found";
    }
    return {
      status: error.status,
      code: error.code,
      kind,
      message: error.message,
    };
  }
  const message = error instanceof Error ? error.message : String(error);
  return {
    status: 0,
    code: "network_error",
    kind: "unknown",
    message,
  };
}

export function formatReviewErrorMessage(err: ReviewErrorState): string {
  switch (err.kind) {
    case "fix_limit":
      return reviewT("review.error.fix_limit");
    case "reviewer_unavailable":
      return reviewT("review.error.reviewer_unavailable");
    case "read_only_chat":
      return reviewT("review.error.read_only_chat");
    case "not_found":
      return reviewT("review.error.not_found");
    case "unknown":
      return reviewT("review.error.unknown", err.message || err.code);
  }
}

/** POST /v2/sessions/{sid}/reviews */
export async function createReview(
  sid: string,
  target: ReviewStart = {},
  opts: ReviewApiOptions = {},
): Promise<ReviewPayload> {
  const body: ReviewStart = {};
  if (target.turn_id != null) body.turn_id = target.turn_id;
  if (target.artifact_version_id != null) {
    body.artifact_version_id = target.artifact_version_id;
  }
  const res = await v2<ReviewPayload>(`/v2/sessions/${encode(sid)}/reviews`, {
    method: "POST",
    body,
    ...opts,
  });
  return res.data;
}

/** GET /v2/sessions/{sid}/reviews */
export async function listSessionReviews(
  sid: string,
  opts: ReviewApiOptions = {},
): Promise<PagedList<ReviewPayload>> {
  const res = await v2<PagedList<ReviewPayload>>(
    `/v2/sessions/${encode(sid)}/reviews`,
    opts,
  );
  return res.data;
}

/** GET /v2/reviews/{rid} */
export async function getReview(
  rid: string,
  opts: ReviewApiOptions = {},
): Promise<ReviewPayload> {
  const res = await v2<ReviewPayload>(`/v2/reviews/${encode(rid)}`, opts);
  return res.data;
}

/** POST /v2/reviews/{rid}/fix */
export async function fixReview(
  rid: string,
  opts: ReviewApiOptions = {},
): Promise<ReviewFixResponse> {
  const res = await v2<ReviewFixResponse>(
    `/v2/reviews/${encode(rid)}/fix`,
    {
      method: "POST",
      ...opts,
    },
  );
  return res.data;
}

/** PATCH /v2/findings/{fid} */
export async function patchFinding(
  fid: string,
  status: FindingPatchBody["status"],
  opts: ReviewApiOptions = {},
): Promise<FindingRow> {
  const res = await v2<FindingRow>(`/v2/findings/${encode(fid)}`, {
    method: "PATCH",
    body: { status } satisfies FindingPatchBody,
    ...opts,
  });
  return res.data;
}
