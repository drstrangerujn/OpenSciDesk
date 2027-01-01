import { ApiError, v2, type FetchLike } from "../../api/v2Client";
import { autoModeT } from "./copy";
import type {
  AutoErrorKind,
  AutoErrorState,
  AutoPauseBody,
  AutoRunRow,
  AutoSet,
  AutoStart,
  AutoStartFormValues,
  CapsPatch,
} from "./types";

export interface AutoApiOptions {
  signal?: AbortSignal;
  fetchImpl?: FetchLike;
}

function encode(value: string): string {
  return encodeURIComponent(value);
}

/** Build a strict AutoStart request body omitting undefined optional fields. */
export function buildAutoStartPayload(input: AutoStartFormValues): AutoStart {
  const payload: AutoStart = {
    goal: input.goal.trim(),
    done_when: input.done_when.trim(),
  };
  if (input.caps !== undefined) {
    payload.caps = { ...input.caps };
  }
  if (input.accept_no_sandbox !== undefined) {
    payload.accept_no_sandbox = input.accept_no_sandbox;
  }
  if (input.model !== undefined && input.model !== null && input.model.trim() !== "") {
    payload.model = input.model.trim();
  }
  if (input.effort !== undefined && input.effort !== null) {
    payload.effort = input.effort;
  }
  if (input.thinking !== undefined && input.thinking !== null) {
    payload.thinking = input.thinking;
  }
  if (input.speed !== undefined && input.speed !== null) {
    payload.speed = input.speed;
  }
  return payload;
}

export function classifyAutoError(error: unknown): AutoErrorState {
  if (error instanceof ApiError) {
    let kind: AutoErrorKind = "unknown";
    if (error.status === 409) {
      if (error.code === "budget_exhausted") kind = "budget_exhausted";
      else if (error.code === "auto_cancelled") kind = "auto_cancelled";
      else if (error.code === "turn_active") kind = "turn_active";
      else if (error.code === "read_only_chat") kind = "read_only_chat";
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

export function formatAutoErrorMessage(err: AutoErrorState): string {
  switch (err.kind) {
    case "budget_exhausted":
      return autoModeT("autoMode.error.budget_exhausted");
    case "auto_cancelled":
      return autoModeT("autoMode.error.auto_cancelled");
    case "turn_active":
      return autoModeT("autoMode.error.turn_active");
    case "read_only_chat":
      return autoModeT("autoMode.error.read_only_chat");
    case "not_found":
      return autoModeT("autoMode.error.not_found");
    case "unknown":
      return autoModeT("autoMode.error.unknown", err.message || err.code);
  }
}

/** GET /v2/sessions/{sid}/auto */
export async function getSessionAuto(
  sid: string,
  opts: AutoApiOptions = {},
): Promise<AutoRunRow | null> {
  const res = await v2<AutoRunRow | null>(
    `/v2/sessions/${encode(sid)}/auto`,
    opts,
  );
  return res.data ?? null;
}

/** POST /v2/sessions/{sid}/auto */
export async function startAuto(
  sid: string,
  body: AutoStartFormValues,
  opts: AutoApiOptions = {},
): Promise<AutoRunRow> {
  const payload = buildAutoStartPayload(body);
  const res = await v2<AutoRunRow>(`/v2/sessions/${encode(sid)}/auto`, {
    method: "POST",
    body: payload,
    ...opts,
  });
  return res.data;
}

/** GET /v2/auto/{aid} */
export async function getAuto(
  aid: string,
  opts: AutoApiOptions = {},
): Promise<AutoRunRow> {
  const res = await v2<AutoRunRow>(`/v2/auto/${encode(aid)}`, opts);
  return res.data;
}

/** POST /v2/auto/{aid}/pause */
export async function pauseAuto(
  aid: string,
  body: AutoPauseBody = {},
  opts: AutoApiOptions = {},
): Promise<AutoRunRow> {
  const res = await v2<AutoRunRow>(`/v2/auto/${encode(aid)}/pause`, {
    method: "POST",
    body,
    ...opts,
  });
  return res.data;
}

/** POST /v2/auto/{aid}/resume */
export async function resumeAuto(
  aid: string,
  caps?: CapsPatch,
  opts: AutoApiOptions = {},
): Promise<AutoRunRow> {
  const hasCaps = caps !== undefined && Object.keys(caps).length > 0;
  const res = await v2<AutoRunRow>(`/v2/auto/${encode(aid)}/resume`, {
    method: "POST",
    ...(hasCaps ? { body: caps } : {}),
    ...opts,
  });
  return res.data;
}

/** POST /v2/auto/{aid}/cancel */
export async function cancelAuto(
  aid: string,
  opts: AutoApiOptions = {},
): Promise<AutoRunRow> {
  const res = await v2<AutoRunRow>(`/v2/auto/${encode(aid)}/cancel`, {
    method: "POST",
    ...opts,
  });
  return res.data;
}

/** POST /v2/auto/{aid}/state */
export async function setAutoState(
  aid: string,
  body: AutoSet,
  opts: AutoApiOptions = {},
): Promise<AutoRunRow> {
  const res = await v2<AutoRunRow>(`/v2/auto/${encode(aid)}/state`, {
    method: "POST",
    body,
    ...opts,
  });
  return res.data;
}
