/**
 * Session item/message paging helpers backed by `/v2/sessions/{sid}/items`.
 *
 * Adapts the v2 `Item` envelope + `ItemPayload` discriminated union into the
 * `HistoryMessage` and step row shapes consumed by the transcript renderer.
 */

import { ApiError, osd, v2 } from "../../api/v2Client";
import type { Item, PagedList } from "../../api/v2Types";
import { candidateIdentity } from "./identity";

export const MESSAGE_PAGE_SIZE = 300;
export const INITIAL_MESSAGE_PAGE_SIZE = 30;
export const OLDER_MESSAGE_PAGE_SIZE = 40;
export const INITIAL_STEP_PAGE_SIZE = 120;
export const OLDER_STEP_PAGE_SIZE = 160;
export const MESSAGE_WALK_MAX_PAGES = 200;

/** One stored transcript row. Fork ids ride along with every other field. */
export type HistoryMessage = {
  role?: string;
  content?: unknown;
  created_at?: string;
  seq?: number;
  message_id?: string;
  fork_checkpoint_id?: string | null;
  failure?: { request_id?: string } | null;
  cancelled?: { request_id?: string; execution_id?: string; reason?: string } | null;
  review_status?: unknown;
  metadata?: Record<string, unknown>;
  artifact_refs?: unknown[];
};

export type MessagePage = {
  messages: HistoryMessage[];
  next_before_seq?: unknown;
  has_earlier?: unknown;
  complete?: boolean;
  max_seq?: number;
  [key: string]: unknown;
};

function assertApiPath(p: string): void {
  if (typeof p !== "string" || p[0] !== "/" || p[1] === "/") {
    throw new Error("invalid api path");
  }
}

export async function apiGet(p: string, timeoutMs?: number): Promise<unknown> {
  assertApiPath(p);
  if (p.startsWith("/osd/")) {
    const res = await osd(p as `/osd/${string}`, { timeoutMs });
    return res.data;
  }
  const path = p.startsWith("/v2/") ? (p as `/v2/${string}`) : (`/v2${p}` as `/v2/${string}`);
  const res = await v2(path, { timeoutMs });
  return res.data;
}

export function messageIdentity(row: Record<string, unknown>): string {
  const identity = candidateIdentity(row);
  return identity.messageId ? `id:${identity.messageId}`
    : typeof row.seq === "number" && Number.isFinite(row.seq) ? `seq:${row.seq}` : "";
}

export function uniqueMessages(rows: Array<Record<string, unknown>>): Array<Record<string, unknown>> {
  const seen = new Set<string>();
  return rows.filter((row) => {
    const key = messageIdentity(row);
    if (!key) return true;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

export function recordRows(value: unknown, field: string): Array<Record<string, unknown>> {
  const record = value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : null;
  const rows = record?.[field];
  if (!Array.isArray(rows) || rows.some((row) => !row || typeof row !== "object" || Array.isArray(row))) {
    throw new ApiError(200, "invalid_history_response", `Invalid ${field} response`);
  }
  return rows;
}

/** Return the highest `seq` observed across a list of v2 `Item` records. */
export function maxItemSeq(items: ReadonlyArray<Pick<Item, "seq">>): number {
  let max = 0;
  for (const it of items) {
    if (typeof it?.seq === "number" && Number.isFinite(it.seq) && it.seq > max) {
      max = it.seq;
    }
  }
  return max;
}

/** Fetch a page of durable v2 `Item` records from `GET /v2/sessions/{sid}/items`. */
export async function fetchSessionItems(
  fid: string,
  opts: { after?: number; limit?: number } = {},
): Promise<PagedList<Item>> {
  const params = new URLSearchParams();
  params.set("after", String(Math.max(0, Math.floor(opts.after ?? 0))));
  params.set("limit", String(Math.max(1, Math.min(500, Math.floor(opts.limit ?? MESSAGE_PAGE_SIZE)))));
  const res = await v2<PagedList<Item>>(
    `/v2/sessions/${encodeURIComponent(fid)}/items?${params.toString()}`,
  );
  const data = res.data;
  if (!data || !Array.isArray(data.items)) {
    throw new ApiError(200, "invalid_history_response", "Invalid items response");
  }
  return data;
}

function itemTimestampIso(ts: number | undefined): string {
  if (typeof ts === "number" && Number.isFinite(ts) && ts > 0) {
    return new Date(ts).toISOString();
  }
  return new Date(0).toISOString();
}

function inferStepKind(toolName: string): string {
  const low = (toolName || "").toLowerCase();
  if (low === "run_python" || low === "run_r" || low === "execute_cell" || low === "code") return "code";
  if (low === "run_bash" || low === "bash" || low === "shell") return "bash";
  if (low === "read_file" || low === "read") return "read";
  if (low === "write_file" || low === "write") return "write";
  if (low === "edit_file" || low === "edit") return "edit";
  if (low === "list_files" || low === "glob" || low === "grep" || low === "files") return "files";
  if (low.includes("search")) return "search";
  if (low.includes("fetch")) return "fetch";
  if (low.includes("artifact")) return "artifact";
  if (low === "ask_user") return "ask_user";
  if (low.includes("delegate") || low.includes("subagent")) return "delegate";
  if (low.startsWith("mcp")) return "mcp";
  return toolName || "code";
}

function mapToolStatus(status: "ok" | "error" | "denied" | "interrupted"): string {
  if (status === "ok") return "done";
  if (status === "error") return "error";
  return "warning";
}

/** Convert v2 `Item` records into transcript `HistoryMessage` rows. */
export function itemsToHistoryMessages(items: ReadonlyArray<Item>): HistoryMessage[] {
  const messages: HistoryMessage[] = [];
  for (const item of items) {
    const data = item?.data;
    if (!data || typeof data !== "object") continue;
    if (data.kind === "user_msg") {
      messages.push({
        role: "user",
        content: item.text ?? "",
        seq: item.seq,
        message_id: String(item.id),
        created_at: itemTimestampIso(item.ts),
        artifact_refs: Array.isArray(data.attachments) ? data.attachments : [],
      });
    } else if (data.kind === "assistant_msg") {
      messages.push({
        role: "assistant",
        content: item.text ?? "",
        seq: item.seq,
        message_id: String(item.id),
        created_at: itemTimestampIso(item.ts),
        metadata: {
          bindings: data.bindings ?? [],
          partial: Boolean(data.partial),
          fixes_item: data.fixes_item ?? null,
        },
      });
    } else if (data.kind === "compaction") {
      messages.push({
        role: "system",
        content: item.text ?? "",
        seq: item.seq,
        message_id: String(item.id),
        created_at: itemTimestampIso(item.ts),
        metadata: { compaction: true, through_seq: data.through_seq },
      });
    }
  }
  return messages.sort((a, b) => Number(a.seq || 0) - Number(b.seq || 0));
}

/** Convert v2 `Item` records into step card rows, pairing tool calls with results. */
export function itemsToStepRows(items: ReadonlyArray<Item>): Array<Record<string, unknown>> {
  const byCallId = new Map<string, Record<string, unknown>>();
  const rows: Array<Record<string, unknown>> = [];

  for (const item of items) {
    const data = item?.data;
    if (!data || typeof data !== "object") continue;
    const tsMs = typeof item.ts === "number" && Number.isFinite(item.ts) ? Math.floor(item.ts) : 0;

    if (data.kind === "tool_call") {
      const row: Record<string, unknown> = {
        step_id: data.call_id,
        kind: inferStepKind(data.name),
        title: data.name,
        summary: null,
        status: "running",
        seq: item.seq,
        created_at: tsMs,
        input: data.args ?? {},
        output: {},
      };
      byCallId.set(data.call_id, row);
      rows.push(row);
    } else if (data.kind === "tool_result") {
      const existing = byCallId.get(data.call_id);
      const output: Record<string, unknown> = {
        preview: data.preview ?? "",
        text: item.text ?? data.preview ?? "",
        sources: data.sources ?? [],
      };
      if (data.status === "error") {
        output.error = data.preview || item.text || "Tool execution failed";
      }
      if (existing) {
        existing.status = mapToolStatus(data.status);
        existing.summary = data.preview || null;
        existing.output = output;
      } else {
        rows.push({
          step_id: data.call_id,
          kind: "code",
          title: data.call_id,
          summary: data.preview || null,
          status: mapToolStatus(data.status),
          seq: item.seq,
          created_at: tsMs,
          input: {},
          output,
        });
      }
    } else if (data.kind === "code") {
      const stepId = item.run_id ?? data.call_id ?? `code-${item.seq}`;
      const row: Record<string, unknown> = {
        step_id: stepId,
        kind: "code",
        title: data.lang,
        summary: null,
        status: "running",
        seq: item.seq,
        created_at: tsMs,
        input: { lang: data.lang, code: item.text ?? "", target: data.target ?? "local" },
        output: {},
      };
      byCallId.set(stepId, row);
      rows.push(row);
    } else if (data.kind === "code_result") {
      const stepId = item.run_id ?? data.call_id ?? `code-${item.seq}`;
      const existing = byCallId.get(stepId);
      const status =
        data.status === "ok" ? "done" : data.status === "error" ? "error" : "warning";
      const output: Record<string, unknown> = {
        stdout: item.text ?? "",
        error: data.error ?? "",
        ms: data.ms,
        outputs: data.outputs ?? [],
        reported: data.reported ?? [],
      };
      if (existing) {
        existing.status = status;
        existing.output = output;
      } else {
        rows.push({
          step_id: stepId,
          kind: "code",
          title: "code",
          summary: null,
          status,
          seq: item.seq,
          created_at: tsMs,
          input: {},
          output,
        });
      }
    }
  }

  return rows.sort((a, b) => Number(a.seq || 0) - Number(b.seq || 0));
}

async function fetchAllRawItems(fid: string, maxPages = MESSAGE_WALK_MAX_PAGES): Promise<{ items: Item[]; complete: boolean }> {
  const all: Item[] = [];
  let after = 0;
  let pages = 0;
  let complete = true;
  while (pages < maxPages) {
    const page = await fetchSessionItems(fid, { after, limit: MESSAGE_PAGE_SIZE });
    pages += 1;
    if (!page.items.length) break;
    all.push(...page.items);
    if (page.next == null) break;
    const nextAfter = Number(page.next);
    if (!Number.isFinite(nextAfter) || nextAfter <= after) break;
    after = nextAfter;
    if (pages >= maxPages) {
      complete = false;
      break;
    }
  }
  return { items: all, complete };
}

/** Single paginated walk returning raw session items (shared by messages + steps). */
export async function fetchAllItems(
  fid: string,
  maxPages = MESSAGE_WALK_MAX_PAGES,
): Promise<{ items: Item[]; complete: boolean }> {
  return fetchAllRawItems(fid, maxPages);
}

function recentMessagesFromItems(items: Item[], limit: number): MessagePage {
  const allMessages = itemsToHistoryMessages(items);
  const maxSeq = maxItemSeq(items);
  if (allMessages.length <= limit) {
    return {
      messages: allMessages,
      has_earlier: false,
      next_before_seq: null,
      max_seq: maxSeq,
    };
  }
  const slice = allMessages.slice(allMessages.length - limit);
  const earliest = slice[0]?.seq ?? null;
  return {
    messages: slice,
    has_earlier: true,
    next_before_seq: earliest,
    max_seq: maxSeq,
  };
}

export function olderMessagesFromItems(
  items: Item[],
  beforeSeq: unknown,
  limit: number = MESSAGE_PAGE_SIZE,
): MessagePage {
  const cutoff = Number(beforeSeq);
  const older = itemsToHistoryMessages(items).filter(
    (m) => !Number.isFinite(cutoff) || Number(m.seq || 0) < cutoff,
  );
  if (older.length <= limit) {
    return {
      messages: older,
      has_earlier: false,
      next_before_seq: null,
      max_seq: maxItemSeq(items),
    };
  }
  const slice = older.slice(older.length - limit);
  return {
    messages: slice,
    has_earlier: true,
    next_before_seq: slice[0]?.seq ?? null,
    max_seq: maxItemSeq(items),
  };
}

function recentStepsFromItems(
  items: Item[],
  limit: number = INITIAL_STEP_PAGE_SIZE,
): Array<Record<string, unknown>> {
  const steps = itemsToStepRows(items);
  return steps.length <= limit ? steps : steps.slice(steps.length - limit);
}

export function stepsWindowFromItems(
  items: Item[],
  opts: { sinceTs?: number | null; beforeTs?: number | null; limit?: number } = {},
): Array<Record<string, unknown>> {
  let steps = itemsToStepRows(items);
  if (opts.sinceTs != null && Number.isFinite(opts.sinceTs)) {
    const floor = Math.floor(opts.sinceTs);
    steps = steps.filter((s) => Number(s.created_at || 0) >= floor);
  }
  if (opts.beforeTs != null && Number.isFinite(opts.beforeTs)) {
    const ceil = Math.floor(opts.beforeTs);
    steps = steps.filter((s) => Number(s.created_at || 0) <= ceil);
  }
  const lim = opts.limit ?? OLDER_STEP_PAGE_SIZE;
  return steps.length <= lim ? steps : steps.slice(steps.length - lim);
}

/** Single `/v2/sessions/{sid}/items` walk deriving messages and steps with separate failure isolation. */
export async function fetchRecentMessagesAndSteps(
  fid: string,
  msgLimit: number = MESSAGE_PAGE_SIZE,
  stepLimit: number = INITIAL_STEP_PAGE_SIZE,
): Promise<[PromiseSettledResult<MessagePage>, PromiseSettledResult<Array<Record<string, unknown>>>]> {
  let items: Item[];
  try {
    ({ items } = await fetchAllRawItems(fid));
  } catch (reason) {
    return [
      { status: "rejected", reason },
      { status: "rejected", reason },
    ];
  }
  let msgResult: PromiseSettledResult<MessagePage>;
  try {
    msgResult = { status: "fulfilled", value: recentMessagesFromItems(items, msgLimit) };
  } catch (reason) {
    msgResult = { status: "rejected", reason };
  }
  let stepResult: PromiseSettledResult<Array<Record<string, unknown>>>;
  try {
    stepResult = { status: "fulfilled", value: recentStepsFromItems(items, stepLimit) };
  } catch (reason) {
    stepResult = { status: "rejected", reason };
  }
  return [msgResult, stepResult];
}

/** Newest page in reading order (seq ascending), backed by `/v2/sessions/{sid}/items`. */
export async function fetchRecentMessages(
  fid: string,
  limit: number = MESSAGE_PAGE_SIZE,
): Promise<MessagePage> {
  const { items } = await fetchAllRawItems(fid);
  return recentMessagesFromItems(items, limit);
}

/** One page older than `beforeSeq`. */
export async function fetchOlderMessages(
  fid: string,
  beforeSeq: unknown,
  limit: number = MESSAGE_PAGE_SIZE,
): Promise<MessagePage> {
  const { items } = await fetchAllRawItems(fid);
  return olderMessagesFromItems(items, beforeSeq, limit);
}

export function validateStepRows(raw: unknown): Array<Record<string, unknown>> {
  const rows = recordRows(raw, "steps");
  if (
    rows.some(
      (row) =>
        typeof row.step_id !== "string" ||
        typeof row.kind !== "string" ||
        !Number.isInteger(row.seq) ||
        !Number.isInteger(row.created_at) ||
        ["title", "summary", "status"].some((key) => row[key] != null && typeof row[key] !== "string"),
    )
  ) {
    throw new ApiError(200, "invalid_history_response", "Invalid step record");
  }
  return rows;
}

/** Newest activity steps in chronological order for the initial transcript tail. */
export async function fetchRecentSteps(
  fid: string,
  limit: number = INITIAL_STEP_PAGE_SIZE,
): Promise<Array<Record<string, unknown>>> {
  const { items } = await fetchAllRawItems(fid);
  return recentStepsFromItems(items, limit);
}

/** Windowed activity steps aligned with an older transcript page. */
export async function fetchStepsWindow(
  fid: string,
  opts: { sinceTs?: number | null; beforeTs?: number | null; limit?: number } = {},
): Promise<Array<Record<string, unknown>>> {
  const { items } = await fetchAllRawItems(fid);
  return stepsWindowFromItems(items, opts);
}

/** Whole conversation, oldest-first result. */
export async function fetchAllMessages(
  fid: string,
): Promise<{ messages: Array<Record<string, unknown>>; complete: boolean }> {
  const { items, complete } = await fetchAllRawItems(fid);
  return { messages: itemsToHistoryMessages(items), complete };
}
