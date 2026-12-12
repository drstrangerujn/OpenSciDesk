/**
 * Live assistant stream: dual-node markdown + StreamingPre tool output.
 *
 * Ports app.js:5403-5510 (`flushRender` / `scheduleRender` / `sealText` /
 * `startStream` / `ensure` / `feed`) with:
 *   - sealed prefix + live tail nodes instead of whole-`innerHTML` rewrite
 *   - `_mdStableCut` incremental scan
 *   - tool output `textNode.appendData(delta)`
 *   - `down()` via the shared rAF (no sync `scrollTop`)
 */

import { t } from "../../i18n/runtime";
import { paintIcon } from "../icons/paths";
import { mdHighlight } from "../md/highlight";
import { renderMd } from "../md/render";
import { suppressUnresolvedCitationLinks } from "./research-citations";
import { liveCells, _liveCell } from "../../stores/notebook";
import { stream as liveStream, stepEls } from "../../stores/stream";
import type { WsMessage } from "../ws/types";
import { $, el, messagesHost } from "./dom";
import {
  _mdStableCut,
  emptyMdCutState,
  mdStableCut,
  shouldAdvanceSealed,
  type MdCutState,
} from "../md/stable-cut";
import { bindStreamingPre, toolMetaLabel, type StreamingPreHandle } from "./delta";
import {
  rememberCandidateIdentity,
  setLiveReviewBadge,
} from "./identity";
import { markCardEnded, markCardRunning } from "./cardState";
import { cancelFrame, scheduleFrame } from "./raf";
import { down } from "./scroll";
import { appendLiveStoppedMarker, cancelledIdentity } from "./stopped";

export const TOOL_LABELS: Record<string, string> = {
  run_python: "toolLabel.runPython",
  run_bash: "toolLabel.runBash",
  search_skills: "toolLabel.searchSkills",
  read_skill: "toolLabel.readSkill",
  write_file: "toolLabel.writeFile",
  read_file: "toolLabel.readFile",
  list_files: "toolLabel.listFiles",
  delegate: "toolLabel.delegate",
};

export type LiveStream = {
  wrap: HTMLElement;
  md: HTMLElement;
  sealed: HTMLElement | null;
  tail: HTMLElement | null;
  text: string;
  full: string;
  toolPre: HTMLElement | null;
  toolCard: HTMLElement | null;
  toolMeta: HTMLElement | null;
  toolHandle: StreamingPreHandle | null;
  thought?: HTMLElement;
  /** The ephemeral `reasoning_chunk` disclosure (stream.ts feedReasoning). */
  reasoning?: { details: HTMLDetailsElement; text: Text };
  _stableAt: number;
  _mdCut: MdCutState;
  _dirty: boolean;
  _raf: number | null;
  _lastFlush: number;
  _surrogateCarry?: string;
};

function currentStream(): LiveStream | null {
  return (liveStream.value as LiveStream | null) || null;
}

function ensureDual(st: LiveStream): void {
  // A replaced `st.md` (a reviewed answer swapped in by candidate.ts) leaves
  // sealed/tail and the cut state describing text that is no longer shown.
  if (st.sealed && st.tail && st.sealed.parentNode === st.md) return;
  resetMdState(st);
  st.md.replaceChildren();
  st.sealed = el("div", "md-sealed");
  st.tail = el("div", "md-tail");
  st.md.appendChild(st.sealed);
  st.md.appendChild(st.tail);
}

function resetMdState(st: LiveStream): void {
  st._stableAt = 0;
  st._mdCut = emptyMdCutState();
  st.sealed = null;
  st.tail = null;
}

/** A list item, or an indented line that may continue one. */
const LIST_TAIL = /^(?:\s*(?:[-*+]|\d+[.)])[ \t]|\s+\S)/;

/**
 * Whether `renderMd` of the text up to `cut` is final no matter what is
 * appended. A stable cut sits after a blank line or a closing fence, and every
 * block `renderMd` knows ends there -- except a list, which continues across
 * blank lines when another item follows. So a region whose last line is
 * list-ish stays in the tail until a later cut settles it.
 */
function settledAt(text: string, from: number, cut: number): boolean {
  const lines = text.slice(from, cut).split("\n");
  for (let i = lines.length - 1; i >= 0; i--) {
    const line = lines[i] || "";
    if (line.trim()) return !LIST_TAIL.test(line);
  }
  return true;
}

const OPEN_FENCE_ONLY = /^(\s*)(`{3,}|~{3,})[ \t]*([\w+#.\-]*)(?:[ \t]+[^\n]*)?\n([\s\S]*)$/;
const TABLE_IN_TAIL = /(?:^|\n)[^\n]*\|[^\n]*\n[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*(?:\n|$)/;
const OPEN_FENCE_IN_TAIL = /(?:^|\n)\s*(`{3,}|~{3,})[ \t]*[\w+#.\-]*(?:[ \t]+[^\n]*)?\n/;
const HIGH_SURROGATE_END = /[\uD800-\uDBFF]$/;

function parseUnclosedFenceTail(tail: string): { lang: string; code: string } | null {
  const match = OPEN_FENCE_ONLY.exec(tail.replace(/\r\n?/g, "\n"));
  if (!match) return null;
  const marker = match[2] || "";
  const fchar = marker.charAt(0);
  const flen = marker.length;
  const lang = (match[3] || "").trim();
  const body = match[4] || "";
  const lines = body.split("\n");
  for (let i = 0; i < lines.length; i++) {
    const tr = (lines[i] || "").trim();
    if (tr.length >= flen && [...tr].every((ch) => ch === fchar)) return null;
  }
  return { lang, code: body };
}

/**
 * When the active tail is an open code fence already mounted as the sole
 * `.codeblock` in `st.tail`, patch its `<code>` content in place so `<pre>`
 * never tears down, resets `scrollLeft`, or reflows its frame on every chunk.
 */
function patchStreamingOpenFence(tailEl: HTMLElement, tailText: string): boolean {
  if (typeof tailEl.querySelector !== "function" || tailEl.children.length !== 1) return false;
  const open = parseUnclosedFenceTail(tailText);
  if (!open || open.lang.toLowerCase() === "mermaid") return false;
  const block = tailEl.children[0] as HTMLElement | undefined;
  if (!block || !block.classList?.contains?.("codeblock")) return false;
  const expectedLang = (open.lang || "text").toLowerCase();
  if ((block.getAttribute?.("data-lang") || "") !== expectedLang) return false;
  const pre = block.querySelector("pre") as HTMLElement | null;
  const codeEl = pre?.querySelector("code") as HTMLElement | null;
  if (!pre || !codeEl) return false;
  const scrollLeft = pre.scrollLeft;
  codeEl.innerHTML = mdHighlight(open.code, open.lang);
  if (scrollLeft && pre.scrollLeft !== scrollLeft) pre.scrollLeft = scrollLeft;
  return true;
}

/**
 * app.js:5403-5426, dual-node. Settled text is rendered once, into chunks
 * appended to `sealed`; only the tail after it re-renders each flush.
 * Re-rendering the whole sealed prefix whenever the cut advanced rendered a
 * 60KB answer ~86 times over while it streamed.
 */
export function flushRender(st: LiveStream | null, finalRender?: boolean): void {
  if (!st) return;
  if (st._raf) {
    cancelFrame(st._raf);
    st._raf = null;
  }
  if (finalRender && st._surrogateCarry) {
    st.text += st._surrogateCarry;
    st.full += st._surrogateCarry;
    st._surrogateCarry = "";
    st._dirty = true;
  }
  if (!st.md || (!st._dirty && !finalRender)) return;
  st._dirty = false;
  const text = st.text || "";
  st._lastFlush = performance.now();
  if (finalRender) {
    st.md.classList.remove("is-streaming");
    if (st.tail && st.sealed?.parentNode === st.md) {
      st.tail.innerHTML = renderMd(text.slice(st._stableAt));
      suppressUnresolvedCitationLinks(st.tail);
    } else {
      st.md.innerHTML = renderMd(text);
      suppressUnresolvedCitationLinks(st.md);
    }
    resetMdState(st);
    return;
  }
  st.md.classList.add("is-streaming");
  ensureDual(st);
  const cutState = mdStableCut(text, st._mdCut);
  st._mdCut = cutState;
  const cut = cutState.stable;
  const settled = st._stableAt || 0;
  if (st.sealed && shouldAdvanceSealed(cut, settled) && settledAt(text, settled, cut)) {
    st.sealed.insertAdjacentHTML("beforeend", renderMd(text.slice(settled, cut)));
    suppressUnresolvedCitationLinks(st.sealed);
    st._stableAt = cut;
  }
  if (st.tail) {
    const tailText = text.slice(st._stableAt || 0);
    if (!patchStreamingOpenFence(st.tail, tailText)) {
      st.tail.innerHTML = renderMd(tailText, { streaming: true });
      suppressUnresolvedCitationLinks(st.tail);
    }
  }
}

/** Past 600 chars a flush is due at most every 48ms (app.js: ~20/s). */
const FLUSH_GAP_MS = 48;
/** Minimum cadence when the unsettled tail holds an active table or open fence. */
const STRUCTURED_TAIL_GAP_MS = 64;
/** Unsettled tail chars per extra ms of gap. */
const TAIL_CHARS_PER_MS = 200;

/**
 * The tail re-renders whole on every flush, and a tail that cannot settle --
 * an unclosed code fence, a long loose list -- keeps growing: at 20 flushes a
 * second a long code block was re-highlighted from its first line twenty
 * times a second. The gap grows with the tail instead (1ms per 200 chars
 * past ~10K), which keeps the re-render work per second flat.
 */
function flushGap(st: LiveStream): number {
  const text = st.text || "";
  if (!st._lastFlush) return 0;
  const tailLen = text.length - (st._stableAt || 0);
  const tail = tailLen > 0 ? text.slice(st._stableAt || 0) : "";
  const structuredTail = !!st._mdCut?.openFence || OPEN_FENCE_IN_TAIL.test(tail) || TABLE_IN_TAIL.test(tail);
  if (structuredTail) {
    return Math.max(STRUCTURED_TAIL_GAP_MS, tailLen / TAIL_CHARS_PER_MS);
  }
  if (text.length <= 600) return 0;
  return Math.max(FLUSH_GAP_MS, tailLen / TAIL_CHARS_PER_MS);
}

function renderFrame(st: LiveStream, deferred: boolean): void {
  st._raf = null;
  const gap = flushGap(st);
  // Within the gap: wait one frame, as app.js did; only a large tail waits
  // its whole gap out.
  if (performance.now() - st._lastFlush < gap && (!deferred || gap > FLUSH_GAP_MS)) {
    st._raf = scheduleFrame(() => renderFrame(st, true));
    return;
  }
  flushRender(st);
  down();
}

/** app.js:5427-5440. ~20/s cap on long streams; `down()` is rAF-coalesced. */
export function scheduleRender(st: LiveStream): void {
  st._dirty = true;
  if (st._raf) return;
  st._raf = scheduleFrame(() => renderFrame(st, false));
}

/** app.js:5445-5451. */
export function sealText(st: LiveStream | null): void {
  if (!st || !st.md) return;
  settleThought(st);
  collapseReasoning(st);
  flushRender(st, true);
  st.md.classList.remove("cursor");
  st.md.classList.remove("is-streaming");
  resetMdState(st);
}

/**
 * The `reasoning_chunk` viewer is ephemeral: once prose seals it collapses and
 * stops pulsing. Chunks stay readable on demand until the turn's node leaves
 * the document; they are never part of the persisted answer.
 */
function collapseReasoning(st: LiveStream): void {
  const details = st.reasoning?.details;
  if (!details) return;
  details.removeAttribute("open");
  details.dataset.live = "false";
}

/**
 * Provider reasoning chunks stream into a collapsible `<details>` block above
 * the live bubble. Chunks append through a Text node — never innerHTML — and
 * the block only ever lives inside the current stream wrapper.
 */
export function feedReasoning(chunk: string, event?: WsMessage | null): void {
  const add = String(chunk || "");
  if (!add) return;
  const st = ensure();
  if (!st) return;
  rememberCandidateIdentity(st.wrap, event);
  let reasoning = st.reasoning;
  if (!reasoning || !reasoning.details.isConnected) {
    const details = el("details", "live-reasoning") as HTMLDetailsElement;
    const summary = el("summary", "live-reasoning-summary");
    summary.appendChild(el("span", "live-reasoning-dot"));
    summary.appendChild(el("span", "live-reasoning-label", t("reasoning.live.title")));
    const pre = el("pre", "live-reasoning-text");
    const text = document.createTextNode("");
    pre.appendChild(text);
    details.appendChild(summary);
    details.appendChild(pre);
    st.wrap.insertBefore(details, st.wrap.firstChild);
    reasoning = { details, text };
    st.reasoning = reasoning;
  }
  reasoning.details.dataset.live = "true";
  reasoning.text.appendData(add);
  down();
}

/** app.js:5452-5460. */
export function startStream(): LiveStream | null {
  const generated = $(".generated");
  if (generated) generated.remove();
  const empty = $(".empty-session");
  if (empty) empty.remove();
  const host = messagesHost();
  if (!host) return null;
  const wrap = el("div", "msg assistant");
  wrap.dataset.streamState = "streaming";
  const md = el("div", "md cursor is-streaming");
  wrap.appendChild(md);
  host.appendChild(wrap);
  const st: LiveStream = {
    wrap,
    md,
    sealed: null,
    tail: null,
    text: "",
    full: "",
    toolPre: null,
    toolCard: null,
    toolMeta: null,
    toolHandle: null,
    _stableAt: 0,
    _mdCut: emptyMdCutState(),
    _dirty: false,
    _raf: null,
    _lastFlush: 0,
    _surrogateCarry: "",
  };
  liveStream.value = st;
  stepEls.value = stepsOnScreen(stepEls.value);
  liveCells.value = [];
  _liveCell.value = null;
  down();
  return st;
}

/**
 * The step registry, minus cards no longer in the document. Opening a running
 * session renders its stored steps (registering them) and then replays the
 * turn, which starts with text_reset: wiping the registry here made every
 * replayed step a second card while the stored one stayed "running". Step
 * ids are unique, so keeping the cards on screen cannot capture another
 * turn's step; openConversation still starts each session with a fresh one.
 */
function stepsOnScreen(current: unknown): Record<string, unknown> {
  const kept = Object.create(null) as Record<string, unknown>;
  if (!current || typeof current !== "object") return kept;
  for (const [id, handle] of Object.entries(current as Record<string, unknown>)) {
    const card = handle && typeof handle === "object" ? (handle as { card?: { isConnected?: boolean } }).card : null;
    if (card && card.isConnected) kept[id] = handle;
  }
  return kept;
}

export function ensure(): LiveStream | null {
  const cur = currentStream();
  if (cur) return cur;
  return startStream();
}

function newToolPre(): { pre: HTMLElement; handle: StreamingPreHandle } {
  const pre = el("pre");
  const textNode = document.createTextNode("");
  pre.appendChild(textNode);
  const handle = bindStreamingPre(textNode, "");
  return { pre, handle };
}

function paintToolMeta(st: LiveStream): void {
  if (!st.toolMeta || !st.toolHandle) return;
  st.toolMeta.textContent = toolMetaLabel(st.toolHandle.newlines);
}

function settleThought(st: LiveStream): void {
  if (st.thought) markCardEnded(st.thought);
  st.thought = undefined;
}

function attachElapsed(card: HTMLElement, summary: HTMLElement): void {
  const elapsed = el("span", "osd-activity-elapsed", "0 s");
  summary.appendChild(elapsed);
  if (typeof MutationObserver !== "function" || !card.isConnected) return;
  const start = performance.now();
  const paint = () => { elapsed.textContent = Math.floor((performance.now() - start) / 1000) + " s"; };
  const stop = () => {
    clearInterval(timer);
    observer.disconnect();
    paint();
  };
  const observer = new MutationObserver(() => { if (card.dataset.state !== "running") stop(); });
  const timer = setInterval(() => { if (card.isConnected) paint(); else stop(); }, 1000);
  observer.observe(card, { attributes: true, attributeFilter: ["data-state"] });
}

/**
 * app.js:5462-5510. `storedOwnsChunk` skips a chunk REST already rendered.
 */
export function feed(
  kind: string,
  chunk: string,
  event?: WsMessage | null,
  storedOwnsChunk = false,
): void {
  if (storedOwnsChunk) return;
  const st = ensure();
  if (!st) return;
  rememberCandidateIdentity(st.wrap, event);
  if (kind === "thinking" || kind === "reasoning") {
    // Only project progress. Provider reasoning is not part of the public answer.
    if (!st.thought) {
      sealText(st);
      const card = el("div", "activity osd-activity-card");
      const summary = el("div", "a-head");
      summary.appendChild(el("span", "lbl", "处理中"));
      card.appendChild(summary);
      markCardRunning(card);
      st.wrap.appendChild(card);
      attachElapsed(card, summary);
      st.thought = card;
      st.md = el("div", "md");
      st.wrap.appendChild(st.md);
      st.text = "";
    }
    down();
    return;
  }
  settleThought(st);
  if (kind === "tool") {
    const cellHeader = !!(event && event.cell_index != null);
    const subagentHeader = !cellHeader && chunk.startsWith("◆");
    const legacyCellHeader =
      !cellHeader && !st.toolPre && chunk.startsWith("⚙");
    if (cellHeader || subagentHeader || legacyCellHeader) {
      const suba = subagentHeader;
      const raw = chunk.replace(/[⚙◆\n]/g, "").trim();
      const tm = raw.match(/^([a-z_]+)/);
      const tool = tm && tm[1] ? tm[1] : "";
      const labelKey = TOOL_LABELS[tool];
      const label = suba ? raw : labelKey ? t(labelKey) : raw;
      const card = el("div", "activity osd-activity-card" + (suba ? " subagent" : ""));
      const h = el("button", "a-head") as HTMLButtonElement;
      h.type = "button";
      h.setAttribute("aria-expanded", "false");
      const ic = el("span", "ic");
      paintIcon(ic, "check", 16);
      h.appendChild(ic);
      h.appendChild(el("span", "lbl", label));
      const meta = el("span", "meta", "");
      h.appendChild(meta);
      const chev = el("span", "chev-t");
      paintIcon(chev, "chevron-down", 14);
      h.appendChild(chev);
      const { pre, handle } = newToolPre();
      handle.append(raw + "\n");
      card.appendChild(h);
      card.appendChild(pre);
      h.onclick = () => h.setAttribute("aria-expanded", String(card.classList.toggle("open")));
      // Not a success check until the cell says so (cardState.ts).
      if (!suba) markCardRunning(card, event);
      sealText(st);
      st.wrap.appendChild(card);
      if (!suba) attachElapsed(card, h);
      st.toolPre = pre;
      st.toolHandle = handle;
      st.toolMeta = meta;
      if (!suba) {
        st.toolCard = card;
        (card as HTMLElement & { _demoted?: boolean })._demoted = false;
      }
      st.md = el("div", "md");
      st.wrap.appendChild(st.md);
      st.text = "";
      resetMdState(st);
      st._lastFlush = 0;
    } else if (st.toolHandle) {
      const add = chunk.replace(/^↳\s*/, "");
      st.toolHandle.append(add);
      paintToolMeta(st);
    }
  } else {
    // The stopped marker is rendered as a marker, not appended as prose, so
    // live matches the reopened transcript and follows the UI language.
    const stopped = event ? cancelledIdentity(event.cancelled) : null;
    if (stopped) {
      appendLiveStoppedMarker(st, stopped);
      down();
      return;
    }
    const combined = (st._surrogateCarry || "") + chunk;
    if (HIGH_SURROGATE_END.test(combined)) {
      st._surrogateCarry = combined.slice(-1);
      const safe = combined.slice(0, -1);
      st.text += safe;
      st.full += safe;
    } else {
      st._surrogateCarry = "";
      st.text += combined;
      st.full += combined;
    }
    st.md.classList.add("cursor");
    st.md.classList.add("is-streaming");
    st.wrap.dataset.streamState = "streaming";
    if (
      event &&
      (event.provisional || event.review_status === "candidate")
    ) {
      setLiveReviewBadge("candidate");
    }
    scheduleRender(st);
    return;
  }
  down();
}

export { _mdStableCut, mdStableCut, shouldAdvanceSealed };
