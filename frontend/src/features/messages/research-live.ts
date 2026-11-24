import { stream } from "../../stores/stream";
import { isStaleTurnEvent } from "../ws/guards";
import type { WsMessage } from "../ws/types";
import { candidateMessageNode } from "./identity";
import { applyResearchActivity, mountResearchTrace, settleIncompleteResearch } from "./research";
import type { LiveStream } from "./stream";

export function observeLiveResearch(event: WsMessage): void {
  const activity = event.research_activity as { execution_id?: unknown } | undefined;
  if (!activity || typeof activity.execution_id !== "string") return;
  if (isStaleTurnEvent({ ...event, execution_id: activity.execution_id })) return;
  const live = stream.value as LiveStream | null;
  if (live?.wrap) applyResearchActivity(live.wrap, activity);
}

export function settleLiveResearch(wrap: HTMLElement | undefined, status: string, detail: unknown): void {
  const terminal = detail as { research_trace?: unknown; research_message_id?: unknown } | undefined;
  if (!terminal?.research_trace) {
    if (wrap) settleIncompleteResearch(wrap, status);
    return;
  }
  const stored = typeof terminal?.research_message_id === "string"
    ? candidateMessageNode({ message_id: terminal.research_message_id }) : null;
  if (stored) mountResearchTrace(stored, terminal?.research_trace, { decorate: true });
  if (wrap && wrap !== stored) mountResearchTrace(wrap, terminal?.research_trace, { decorate: true });
}
