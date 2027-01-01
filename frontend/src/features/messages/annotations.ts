/**
 * Local-only draft annotations (v1.0 has no server-side annotation POST/DELETE).
 *
 * Pins live purely in client state and are folded into the outgoing message
 * text when the user sends a turn.
 */

import { annotations } from "../../stores/session";

export type LocalAnnotationDraft = {
  id: string;
  annotation_id?: string;
  number: number;
  artifact_name?: string;
  body: string;
  status: "open" | "sent" | "pending";
};

function getDrafts(): LocalAnnotationDraft[] {
  return ((annotations.value || []) as LocalAnnotationDraft[]).slice();
}

export function listLocalAnnotationDrafts(): LocalAnnotationDraft[] {
  return getDrafts().filter((a) => a.status === "open");
}

export function addLocalAnnotationDraft(
  draft: Omit<LocalAnnotationDraft, "id" | "number" | "status"> & { id?: string; number?: number },
): LocalAnnotationDraft {
  const existing = getDrafts();
  const nextNum =
    draft.number ??
    existing.reduce((max, item) => Math.max(max, Number(item.number) || 0), 0) + 1;
  const id = draft.id || `local-ann-${nextNum}-${Date.now().toString(36)}`;
  const entry: LocalAnnotationDraft = {
    id,
    annotation_id: id,
    number: nextNum,
    artifact_name: draft.artifact_name,
    body: draft.body,
    status: "open",
  };
  annotations.value = [...existing, entry];
  return entry;
}

export function removeLocalAnnotationDraft(id: string): void {
  annotations.value = getDrafts().filter((a) => a.id !== id && a.annotation_id !== id);
}

export function clearLocalAnnotationDrafts(): void {
  annotations.value = [];
}

/**
 * Fold open local draft pins into the outgoing message text.
 * Returns the original text unchanged when there are no pins to attach.
 */
export function foldAnnotationsIntoMessage(
  text: string,
  pins: ReadonlyArray<Pick<LocalAnnotationDraft, "number" | "artifact_name" | "body">>,
): string {
  if (!pins.length) return text;
  const lines = pins.map((pin) => {
    const label = pin.artifact_name ? `${pin.artifact_name}` : "artifact";
    const body = (pin.body || "").trim();
    return body ? `- [Pin #${pin.number} · ${label}] ${body}` : `- [Pin #${pin.number} · ${label}]`;
  });
  const block = `[Pinned notes]\n${lines.join("\n")}`;
  const trimmed = (text || "").trim();
  return trimmed ? `${block}\n\n${trimmed}` : block;
}
