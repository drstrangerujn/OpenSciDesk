/** Explain why a Notebook cell that the user ran in this window failed. */

import { currentId } from "../../stores/session";
import { pendingReplIdentity } from "../../stores/notebook";
import type { WsMessage } from "../ws/types";

/**
 * What went wrong, without the stack above it: file names and line numbers
 * there ("line 401") would be mistaken for the cause.
 */
export function errorSummary(error: string): string {
  const lines = error.split("\n").filter((line) => line.trim());
  for (let index = lines.length - 1; index >= 0; index -= 1) {
    if (/^[A-Za-z_][\w.]*(?:Error|Exception)\b/.test(lines[index]!)) {
      return lines.slice(index).join("\n");
    }
  }
  return lines.slice(-3).join("\n");
}

/**
 * Agents read and fix the errors of their own cells, so only the user's count.
 * The pending identity tells a cell of this window from one that is replayed,
 * or that somebody else ran.
 */
export function explainCellError(event: WsMessage): void {
  if (event.origin !== "user" || event.status !== "error" || !event.error) return;
  const pending = pendingReplIdentity.value as { frame_id?: string } | null;
  if (!pending || pending.frame_id !== currentId.value) return;
  window.dispatchEvent(
    new CustomEvent("osd:friendly-error", {
      detail: { error: errorSummary(String(event.error)), knownOnly: true },
    }),
  );
}
