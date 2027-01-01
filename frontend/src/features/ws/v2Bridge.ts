import type {
  Item,
  Live,
  State as WsState,
} from "../../api/v2Types";
import { onEvent } from "./registry";
import type { WsMessage } from "./types";
import type { V2LiveUpdate } from "./v2Socket";

export interface V2BridgeCommit {
  session_id: string;
  stream?: string;
}

export interface V2BridgeItemResult {
  events: WsMessage[];
  /** Live buffers that should be committed/cleared when this item lands. */
  commitLive?: V2BridgeCommit[];
  /** Non-null when a redaction note requires refetching session history. */
  refetchSession?: string;
}

export interface MapV2ItemOptions {
  /**
   * True when live prose chunks were already emitted for this item's turn,
   * preventing duplicate `text_chunk` emission on final `assistant_msg`.
   */
  liveStreamed?: boolean;
}

export interface V2BridgeDeps {
  /** Dispatch a mapped legacy `WsMessage` (defaults to `onEvent` from `./registry`). */
  dispatch?: (m: WsMessage) => void;
  /** Commit/evict live text buffer(s) on `V2Socket`. */
  commitLive?: (sessionId: string, stream?: string) => void;
  /** Invoked when a redaction note signals the session transcript must be refetched. */
  onRefetchSession?: (sessionId: string, item: Item) => void;
}

export interface V2Bridge {
  handleItem(item: Item): V2BridgeItemResult;
  handleLive(update: V2LiveUpdate): WsMessage[];
  handleState(state: WsState): WsMessage[];
  reset(): void;
}

function inferStepKind(toolName: string): string {
  const low = toolName.toLowerCase();
  if (low === "run_python" || low === "run_r" || low === "execute_cell" || low === "code") {
    return "code";
  }
  if (low === "run_bash" || low === "bash" || low === "shell") return "bash";
  if (low === "read_file" || low === "read") return "read";
  if (low === "write_file" || low === "write") return "write";
  if (low === "edit_file" || low === "edit") return "edit";
  if (low === "list_files" || low === "glob" || low === "grep" || low === "files") {
    return "files";
  }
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

function mapReviewBadgeToState(
  badge: "checks_passed" | "needs_attention" | "not_checked",
): string {
  if (badge === "checks_passed") return "verified";
  if (badge === "needs_attention") return "completed_with_issues";
  return "l0_only";
}

function mapTurnEndStatus(
  status: "done" | "failed" | "cancelled" | "interrupted",
): string {
  if (status === "done") return "completed";
  if (status === "failed") return "failed";
  // Legacy `TERMINAL_FRAME_STATUS` recognizes "cancelled" (not "interrupted").
  return "cancelled";
}

function isRedactionNoteCode(code: string): boolean {
  const low = code.toLowerCase();
  return (
    low === "redacted" ||
    low === "redaction" ||
    low === "session_redacted" ||
    low.startsWith("redact")
  );
}

/**
 * Pure mapper converting a durable v2 `Item` into legacy `WsMessage` events
 * compatible with `registry.ts`, `ws/handlers.ts`, `send/handlers.ts`,
 * `messages/handlers.ts`, `notebook/install.ts`, and `automode/hints.ts`.
 */
export function mapV2ItemToEvents(
  item: Item,
  opts: MapV2ItemOptions = {},
): V2BridgeItemResult {
  const sid = item.session_id;
  const turnId = item.turn_id ?? undefined;
  const base = {
    root_frame_id: sid,
    frame_id: sid,
    seq: item.seq,
    ...(turnId ? { turn_id: turnId } : {}),
  };

  const data = item.data;

  switch (data.kind) {
    case "user_msg": {
      return {
        events: [
          {
            ...base,
            type: "user_message",
            message_id: String(item.id),
            text: item.text ?? "",
            attachments: data.attachments ?? [],
            ts: item.ts,
          },
        ],
      };
    }

    case "assistant_msg": {
      const commits: V2BridgeCommit[] = turnId
        ? [
            { session_id: sid, stream: turnId },
            { session_id: sid, stream: `thinking:${turnId}` },
            { session_id: sid, stream: `reasoning:${turnId}` },
          ]
        : [{ session_id: sid }];

      const events: WsMessage[] = [];
      const text = item.text ?? "";

      if (data.fixes_item != null) {
        events.push({
          ...base,
          type: "review_status",
          execution_id: turnId,
          version: "v2",
          v1_message_id: String(data.fixes_item),
          updated_message_id: String(item.id),
          message_id: String(item.id),
          updated_text: text,
          bindings: data.bindings ?? [],
          partial: Boolean(data.partial),
        });
      } else {
        if (!opts.liveStreamed && text) {
          events.push({
            ...base,
            type: "text_chunk",
            execution_id: turnId,
            block_type: "text",
            chunk: text,
            message_id: String(item.id),
          });
        }
        events.push({
          ...base,
          type: "assistant_message",
          execution_id: turnId,
          message_id: String(item.id),
          text,
          bindings: data.bindings ?? [],
          partial: Boolean(data.partial),
          fixes_item: null,
          ts: item.ts,
        });
      }

      return { events, commitLive: commits };
    }

    case "llm_call": {
      return {
        events: [
          {
            ...base,
            type: "llm_call",
            provider: data.provider,
            model: data.model,
            purpose: data.purpose,
            prompt_sha256: data.prompt_sha256,
            ms: data.ms,
            stop: data.stop,
            tokens_in: data.tokens_in,
            tokens_out: data.tokens_out,
            tokens_cache: data.tokens_cache ?? 0,
            cost_uusd: data.cost_uusd ?? null,
          },
        ],
      };
    }

    case "tool_call": {
      return {
        events: [
          {
            ...base,
            type: "step",
            execution_id: turnId,
            step_id: data.call_id,
            kind: inferStepKind(data.name),
            title: data.name,
            tool: data.name,
            input: data.args,
            status: "running",
          },
        ],
      };
    }

    case "tool_result": {
      const text = item.text ?? data.preview ?? "";
      const output: Record<string, unknown> = {
        preview: data.preview ?? "",
        text,
        sources: data.sources ?? [],
      };
      if (data.status === "error") {
        output.error = data.preview || item.text || "Tool execution failed";
      }
      return {
        events: [
          {
            ...base,
            type: "step_update",
            execution_id: turnId,
            step_id: data.call_id,
            status: mapToolStatus(data.status),
            raw_status: data.status,
            summary: data.preview || undefined,
            output,
          },
        ],
      };
    }

    case "code": {
      const cellId = item.run_id ?? data.call_id ?? String(item.id);
      return {
        events: [
          {
            ...base,
            type: "notebook_cell_start",
            producing_cell_id: cellId,
            cell_id: cellId,
            kernel_id: data.lang,
            language: data.lang,
            source: item.text ?? "",
            code_sha256: data.code_sha256,
            target: data.target ?? "local",
            call_id: data.call_id ?? undefined,
            origin: data.call_id ? "agent" : "user",
          },
        ],
      };
    }

    case "code_result": {
      const cellId = item.run_id ?? data.call_id ?? String(item.id);
      const commits: V2BridgeCommit[] | undefined = item.run_id
        ? [
            { session_id: sid, stream: `run:${item.run_id}` },
            { session_id: sid, stream: `run:${item.run_id}:stdout` },
            { session_id: sid, stream: `run:${item.run_id}:stderr` },
          ]
        : undefined;
      return {
        events: [
          {
            ...base,
            type: "notebook_cell_finished",
            producing_cell_id: cellId,
            cell_id: cellId,
            status: data.status,
            ms: data.ms,
            stdout: item.text ?? "",
            error: data.error ?? "",
            env_sha256: data.env_sha256 ?? undefined,
            result_digest: data.result_digest ?? undefined,
            reported: data.reported ?? [],
            outputs: data.outputs ?? [],
            files_written: (data.outputs ?? []).map((out) => out.path),
            call_id: data.call_id ?? undefined,
          },
        ],
        commitLive: commits,
      };
    }

    case "artifact": {
      const artifactRecord: Record<string, unknown> = {
        id: data.artifact_version_id,
        artifact_id: data.artifact_version_id,
        version_id: data.artifact_version_id,
        version_no: data.version_no,
        filename: data.path,
        path: data.path,
        checksum: data.sha256,
        sha256: data.sha256,
        root_frame_id: sid,
        ...(item.run_id ? { producing_cell_id: item.run_id } : {}),
      };
      return {
        events: [
          {
            ...base,
            type: "artifact_created",
            artifact_id: data.artifact_version_id,
            filename: data.path,
            ...(item.run_id ? { producing_cell_id: item.run_id } : {}),
            artifact: artifactRecord,
          },
        ],
      };
    }

    case "approval_ask": {
      return {
        events: [
          {
            ...base,
            type: "await_permission",
            decision_id: data.approval_id,
            approval_id: data.approval_id,
            tool: data.trigger,
            trigger: data.trigger,
            title: item.text ?? data.trigger,
            target: item.text ?? "",
            action_sha256: data.action_sha256,
          },
        ],
      };
    }

    case "approval_answer": {
      return {
        events: [
          {
            ...base,
            type: "permission_resolved",
            decision_id: data.approval_id,
            approval_id: data.approval_id,
            allow: data.decision === "approved",
            decision: data.decision,
            scope: data.scope ?? "once",
          },
        ],
      };
    }

    case "review": {
      return {
        events: [
          {
            ...base,
            type: "review_status",
            review_id: data.review_id,
            subject_sha256: data.subject_sha256,
            badge: data.badge,
            open_findings: data.open_findings ?? 0,
            review_state: mapReviewBadgeToState(data.badge),
          },
        ],
      };
    }

    case "auto_state": {
      const terminal = data.new === "done" || data.new === "cancelled";
      return {
        events: [
          {
            ...base,
            type: terminal ? "auto_run_terminal" : "auto_run_started",
            auto_run_id: data.auto_run_id,
            old: data.old,
            new: data.new,
            state: data.new,
            reason: data.reason ?? null,
            step: data.step ?? 0,
            spent_uusd: data.spent_uusd ?? 0,
          },
        ],
      };
    }

    case "compaction": {
      return {
        events: [
          {
            ...base,
            type: "compaction",
            through_seq: data.through_seq,
            keep_run_ids: data.keep_run_ids ?? [],
            summary: item.text ?? "",
          },
        ],
      };
    }

    case "turn_end": {
      const commits: V2BridgeCommit[] | undefined = turnId
        ? [
            { session_id: sid, stream: turnId },
            { session_id: sid, stream: `thinking:${turnId}` },
            { session_id: sid, stream: `reasoning:${turnId}` },
          ]
        : undefined;
      return {
        events: [
          {
            ...base,
            type: "frame_update",
            execution_id: turnId,
            request_id: turnId,
            status: mapTurnEndStatus(data.status),
            raw_status: data.status,
            stop_reason: data.stop_reason ?? null,
          },
        ],
        commitLive: commits,
      };
    }

    case "note": {
      const args = data.args ?? {};
      const refetch = isRedactionNoteCode(data.code);
      const events: WsMessage[] = [];

      if (data.code === "kernel_restart") {
        events.push({
          ...base,
          type: "kernel_status",
          status: "restarted",
          kernel_id: args.kernel_id,
          lang: args.lang,
          kernel_epoch: args.kernel_epoch,
        });
      }

      events.push({
        ...base,
        type: "session_note",
        code: data.code,
        args,
        text: item.text ?? "",
        refetch,
      });

      return {
        events,
        ...(refetch ? { refetchSession: sid } : {}),
      };
    }
  }
}

/**
 * Pure mapper converting a v2 `Live` delta (from `V2Socket.onLive` or raw `Live`)
 * into `text_chunk`, `reasoning_chunk`, or `notebook_cell_chunk`.
 */
export function mapV2LiveToEvents(
  live: Pick<V2LiveUpdate, "session_id" | "stream" | "delta" | "off" | "gap"> | Live,
): WsMessage[] {
  const chunk = "delta" in live ? live.delta : live.text;
  const gap = "gap" in live ? live.gap : false;
  if (!chunk) return [];

  const sid = live.session_id;
  const stream = live.stream;

  if (stream.startsWith("thinking:") || stream.startsWith("reasoning:")) {
    const turnId = stream.slice(stream.indexOf(":") + 1) || undefined;
    return [
      {
        type: "reasoning_chunk",
        root_frame_id: sid,
        frame_id: sid,
        turn_id: turnId,
        execution_id: turnId,
        block_type: "thinking",
        chunk,
        gap,
      },
    ];
  }

  if (stream.startsWith("run:")) {
    const rest = stream.slice("run:".length);
    const parts = rest.split(":");
    const runId = parts[0] ?? rest;
    const cellStream = parts[1] === "stderr" ? "stderr" : "stdout";
    return [
      {
        type: "notebook_cell_chunk",
        root_frame_id: sid,
        frame_id: sid,
        producing_cell_id: runId,
        cell_id: runId,
        stream: cellStream,
        chunk,
        chunk_id: live.off,
        gap,
      },
    ];
  }

  const turnId = stream.startsWith("text:") ? stream.slice("text:".length) : stream;
  return [
    {
      type: "text_chunk",
      root_frame_id: sid,
      frame_id: sid,
      turn_id: turnId || undefined,
      execution_id: turnId || undefined,
      block_type: "text",
      chunk,
      gap,
    },
  ];
}

/**
 * Pure mapper converting an ephemeral v2 `State` snapshot into legacy
 * `frame_update`, `kernel_status`, and Auto Mode refresh hint events.
 */
export function mapV2StateToEvents(state: WsState): WsMessage[] {
  const sid = state.session_id;
  const events: WsMessage[] = [];

  if (state.turn !== null) {
    events.push({
      type: "frame_update",
      root_frame_id: sid,
      frame_id: sid,
      status: "processing",
      execution_id: state.turn,
      request_id: state.turn,
      turn_id: state.turn,
      pending_approvals: state.pending,
    });
  }

  events.push({
    type: "kernel_status",
    root_frame_id: sid,
    frame_id: sid,
    status: state.kernel ?? "idle",
  });

  if (state.auto !== null) {
    const terminal = state.auto === "done" || state.auto === "cancelled";
    events.push({
      type: terminal ? "auto_run_terminal" : "auto_run_started",
      root_frame_id: sid,
      frame_id: sid,
      state: state.auto,
    });
  }

  return events;
}

/**
 * Create a stateful bridge binding `V2Socket` callbacks to `registry.ts`
 * `onEvent`, live-buffer commits, and redaction refetch signaling.
 */
export function createV2Bridge(deps: V2BridgeDeps = {}): V2Bridge {
  const dispatch = deps.dispatch ?? onEvent;
  const liveStreamedTurns = new Set<string>();

  return {
    handleItem(item: Item): V2BridgeItemResult {
      const turnKey =
        item.turn_id != null ? `${item.session_id}\0${item.turn_id}` : null;
      const wasStreamed =
        item.data.kind === "assistant_msg" &&
        turnKey !== null &&
        liveStreamedTurns.has(turnKey);

      const mapped = mapV2ItemToEvents(item, { liveStreamed: wasStreamed });

      if (mapped.commitLive) {
        for (const c of mapped.commitLive) {
          deps.commitLive?.(c.session_id, c.stream);
        }
        if (turnKey !== null) {
          liveStreamedTurns.delete(turnKey);
        }
      }

      for (const ev of mapped.events) {
        dispatch(ev);
      }

      if (mapped.refetchSession) {
        deps.onRefetchSession?.(mapped.refetchSession, item);
      }

      return mapped;
    },

    handleLive(update: V2LiveUpdate): WsMessage[] {
      const events = mapV2LiveToEvents(update);
      if (
        events.length > 0 &&
        events[0]?.type === "text_chunk" &&
        typeof events[0].turn_id === "string" &&
        events[0].turn_id
      ) {
        liveStreamedTurns.add(`${update.session_id}\0${events[0].turn_id}`);
      }
      for (const ev of events) {
        dispatch(ev);
      }
      return events;
    },

    handleState(state: WsState): WsMessage[] {
      const events = mapV2StateToEvents(state);
      for (const ev of events) {
        dispatch(ev);
      }
      return events;
    },

    reset(): void {
      liveStreamedTurns.clear();
    },
  };
}
