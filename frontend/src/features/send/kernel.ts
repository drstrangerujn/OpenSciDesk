/**
 * v2 session cell execution and kernel control helpers.
 */

import { v2 } from "../../api/v2Client";
import type { CellRun, RunRow } from "../../api/v2Types";

/** Run an interactive cell in a session via `POST /v2/sessions/{sid}/runs`. */
export async function runSessionCell(
  sid: string,
  body: CellRun,
): Promise<RunRow> {
  const res = await v2<RunRow>(`/v2/sessions/${encodeURIComponent(sid)}/runs`, {
    method: "POST",
    body,
  });
  return res.data;
}

/** Interrupt a session kernel via `POST /v2/sessions/{sid}/kernel/interrupt`. */
export async function interruptSessionKernel(
  sid: string,
  lang: "python" | "r" = "python",
): Promise<{ kernel_id: string; lang: string; interrupted: boolean }> {
  const res = await v2<{ kernel_id: string; lang: string; interrupted: boolean }>(
    `/v2/sessions/${encodeURIComponent(sid)}/kernel/interrupt`,
    { method: "POST", body: { lang } },
  );
  return res.data;
}

/** Restart a session kernel via `POST /v2/sessions/{sid}/kernel/restart`. */
export async function restartSessionKernel(
  sid: string,
  lang: "python" | "r" = "python",
): Promise<{ kernel_id: string; lang: string; kernel_epoch: number; restarted: boolean }> {
  const res = await v2<{ kernel_id: string; lang: string; kernel_epoch: number; restarted: boolean }>(
    `/v2/sessions/${encodeURIComponent(sid)}/kernel/restart`,
    { method: "POST", body: { lang } },
  );
  return res.data;
}
