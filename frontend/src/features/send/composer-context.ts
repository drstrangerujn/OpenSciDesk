import { signal } from "@preact/signals";

function findBlock(draft: string, block: string): number {
  let at = draft.indexOf(block);
  while (at !== -1) {
    const end = at + block.length;
    if ((!at || draft[at - 1] === "\n") && (end === draft.length || draft[end] === "\n")) return at;
    at = draft.indexOf(block, at + 1);
  }
  return -1;
}

const inserted = new WeakMap<HTMLTextAreaElement, Map<string, string>>();

function insertBlock(label: string, title: string, body: string, key: string): boolean {
  const composer = document.querySelector<HTMLTextAreaElement>("textarea#composer");
  if (!composer) return false;
  const header = "[" + label + " · " + title.replace(/[\r\n\]]/g, " ").trim() + "]";
  const block = body.trim() ? header + "\n" + body.trim() : header;
  const blocks = inserted.get(composer) ?? new Map<string, string>();
  inserted.set(composer, blocks);
  const id = label + "\n" + key;
  const previous = blocks.get(id);
  const value = composer.value;
  const at = previous ? findBlock(value, previous) : -1;
  const sameBlock = findBlock(value, block) !== -1;
  // Preserve deliberate edits to a previously inserted block.
  const next = at !== -1 && previous ? value.slice(0, at) + block + value.slice(at + previous.length)
    : sameBlock || (previous && value.split("\n").includes(header)) ? value
    : value + (value ? (value.endsWith("\n") ? "\n" : "\n\n") : "") + block;
  if (next !== value || sameBlock) blocks.set(id, block);
  composer.focus();
  if (next !== value) {
    composer.value = next;
    const cursor = at < 0 ? next.length : at + block.length;
    composer.setSelectionRange(cursor, cursor);
    composer.dispatchEvent(new Event("input", { bubbles: true }));
  }
  return true;
}

export function insertAsideContextBlock(anchorTitle: string, summary: string, anchorKey = anchorTitle): boolean {
  return insertBlock("From side chat", anchorTitle, summary, anchorKey);
}

/** One structured reference chip: where it points, and what to call it. */
export type ComposerStructuredRef = {
  key: string;
  artifact_id: string;
  version_id?: string | null;
  filename?: string | null;
  locator?: Record<string, unknown> | null;
  /** Short human label (citation text, "3D 视角", …). */
  label?: string | null;
  excerpt?: string | null;
};

/** How many chips ride along; a runaway quote-train stops here. */
export const COMPOSER_REF_LIMIT = 12;

/** Structured chips attached to the next message (Wave 3A). */
export const composerStructuredRefs = signal<ComposerStructuredRef[]>([]);

function sameRef(a: ComposerStructuredRef, b: ComposerStructuredRef): boolean {
  return a.key === b.key;
}

/** Attach a structured chip; re-adding the same key updates it in place. */
export function addComposerStructuredRef(ref: ComposerStructuredRef): boolean {
  if (!ref || typeof ref.artifact_id !== "string" || !ref.artifact_id) return false;
  const entry: ComposerStructuredRef = {
    ...ref,
    key: ref.key || `${ref.artifact_id}:${ref.version_id ?? ""}:${ref.locator ? JSON.stringify(ref.locator) : ref.label ?? ""}`,
  };
  const current = composerStructuredRefs.value;
  const at = current.findIndex((existing) => sameRef(existing, entry));
  if (at >= 0) {
    const next = [...current];
    next[at] = { ...entry };
    composerStructuredRefs.value = next;
    return true;
  }
  if (current.length >= COMPOSER_REF_LIMIT) return false;
  composerStructuredRefs.value = [...current, entry];
  return true;
}

export function removeComposerStructuredRef(key: string): void {
  const current = composerStructuredRefs.value;
  const next = current.filter((ref) => ref.key !== key);
  if (next.length !== current.length) composerStructuredRefs.value = next;
}

export function clearComposerStructuredRefs(): void {
  composerStructuredRefs.value = [];
}

/** Compact wire form for the outgoing message payload. */
export type SerializedArtifactRef = {
  artifact_id: string;
  version_id?: string | null;
  filename?: string | null;
  locator?: Record<string, unknown> | null;
};

export function serializeComposerStructuredRefs(): SerializedArtifactRef[] {
  return (composerStructuredRefs.value || []).map((ref) => ({
    artifact_id: ref.artifact_id,
    ...(ref.version_id != null ? { version_id: ref.version_id } : {}),
    ...(ref.filename != null ? { filename: ref.filename } : {}),
    ...(ref.locator != null ? { locator: ref.locator } : {}),
  }));
}

/** A locator's short label, e.g. `csv A3`, `第 2 页`, `链 A · 3D 视角`. */
export function locatorLabel(locator: Record<string, unknown> | null | undefined): string {
  if (!locator || typeof locator !== "object") return "";
  const kind = String(locator.kind || "");
  const at = (value: unknown, suffix = "") =>
    value === undefined || value === null || value === "" ? "" : `${value}${suffix}`;
  switch (kind) {
    case "csv_cell":
    case "table":
    case "matrix":
    case "figure":
    case "image": {
      const row = at(locator.row, "行");
      const column = at(locator.column, "列");
      const cell = at(locator.index !== undefined ? locator.index : "");
      return [row, column, cell].filter(Boolean).join(" ") || kind;
    }
    case "chart":
      return at(locator.cluster) || at(locator.index) || "chart";
    case "mol": {
      const parts = ["3D 视角"];
      if (locator.chain) parts.push(`链 ${String(locator.chain)}`);
      if (locator.residue) parts.push(String(locator.residue));
      return parts.join(" · ");
    }
    case "pdf_page":
      return at(locator.page, " 页") || "PDF";
    case "docx_paragraph":
      return at(locator.index, " 段") || "docx";
    case "markdown_line":
      return at(locator.line, " 行") || "markdown";
    case "latex_line":
      return at(locator.line, " 行") || "latex";
    default:
      return kind || "";
  }
}

/** The chip label: filename plus the locator label when there is one. */
export function composerRefLabel(ref: ComposerStructuredRef): string {
  const name = ref.filename || ref.artifact_id;
  const loc = locatorLabel(ref.locator);
  return loc ? `${name} · ${loc}` : name;
}

/**
 * Insert the quoted block and, when a structured reference is supplied (or
 * can be derived from the anchor key), attach the matching chip. The
 * 3-argument form behaves exactly as before.
 */
export function insertContextReference(
  title: string,
  excerpt: string,
  anchorKey = title,
  structuredRef?: ComposerStructuredRef,
): boolean {
  const ok = insertBlock("引用", title, excerpt, anchorKey);
  if (structuredRef) addComposerStructuredRef(structuredRef);
  return ok;
}
