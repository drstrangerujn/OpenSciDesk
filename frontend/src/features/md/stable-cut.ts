/**
 * Streaming markdown stable-prefix cut.
 *
 * Port of app.js `_mdStableCut` (5378-5402) with the scan made incremental:
 * an append-only stream resumes from the last unprocessed line instead of
 * `text.split("\\n")` on every token. Seal points, fence rules, the 120-char
 * soft tail, and the `limit < 80` short-circuit are unchanged.
 */

import { emptyMdCutState, type MdCutState as PlainCutState } from "../messages/cut";

export { emptyMdCutState, shouldAdvanceSealed } from "../messages/cut";
export type MdCutState = PlainCutState & { openMath?: boolean };

const FENCE_OPEN = /^\s*(`{3,}|~{3,})[ \t]*[\w+#.\-]*(?:[ \t]+[^\n]*)?$/;

/** A display block starts at the beginning of a Markdown line. */
export function displayMathLine(line: string): { body: string; closed: boolean } | undefined {
  const text = line.trim();
  if (!text.startsWith("$$") || text.startsWith("$$$")) return;
  const body = text.slice(2);
  const closed = closesDisplayMath(body);
  return { body: closed ? body.slice(0, -2) : body, closed };
}

export function closesDisplayMath(line: string): boolean {
  return /(?:^|[^\\])(?:\\\\)*\$\$[ \t\r]*$/.test(line);
}

function fenceCloses(line: string, open: NonNullable<PlainCutState["openFence"]>): boolean {
  const trimmed = line.trim();
  return (
    trimmed.length >= open.length && [...trimmed].every((ch) => ch === open.char)
  );
}

function resumeFrom(text: string, prev: MdCutState | null | undefined): MdCutState {
  if (
    prev &&
    prev.textLen <= text.length &&
    prev.offset <= text.length &&
    prev.offset > 0
  ) {
    return {
      offset: prev.offset,
      stable: prev.stable,
      openFence: prev.openFence
        ? { char: prev.openFence.char, length: prev.openFence.length }
        : null,
      openMath: prev.openMath,
      textLen: text.length,
    };
  }
  return { offset: 0, stable: 0, openFence: null, textLen: text.length };
}

/**
 * Incremental scan. Returns the same `stable` as a from-scratch `_mdStableCut`
 * for any prefix of an append-only string.
 */
export function mdStableCut(
  text: string,
  prev?: MdCutState | null,
): MdCutState {
  const limit = Math.max(0, text.length - 120);
  if (limit < 80) return emptyMdCutState();

  const next = resumeFrom(text, prev);
  let offset = next.offset;
  let stable = next.stable;
  let openFence = next.openFence;
  let openMath = next.openMath;

  while (offset < text.length) {
    const nl = text.indexOf("\n", offset);
    if (nl < 0) break;
    const line = text.slice(offset, nl);
    const boundary = nl + 1;
    if (boundary > limit) break;
    const marker = !openFence ? FENCE_OPEN.exec(line)?.[1] : undefined;
    if (openFence) {
      if (fenceCloses(line, openFence)) {
        openFence = null;
        if (boundary >= 60) stable = boundary;
      }
    } else if (marker) {
      // The renderer recovers an unfinished equation before the next code fence.
      openMath = false;
      openFence = { char: marker.charAt(0), length: marker.length };
    } else if (openMath) {
      if (closesDisplayMath(line)) {
        openMath = false;
        if (boundary >= 60) stable = boundary;
      }
    } else {
      const math = displayMathLine(line);
      if (math?.closed === false) {
        openMath = true;
      } else if ((!line.trim() || math?.closed) && boundary >= 60) {
        stable = boundary;
      }
    }
    offset = boundary;
  }

  return { offset, stable, openFence, openMath, textLen: text.length };
}

/**
 * Drop-in numeric result of app.js `_mdStableCut`. Pass `prev` to scan
 * incrementally; omit it for a from-scratch cut.
 */
export function _mdStableCut(text: string, prev?: MdCutState | null): number {
  return mdStableCut(text, prev).stable;
}
