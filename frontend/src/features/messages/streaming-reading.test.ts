// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLang } from "../../i18n/runtime";
import { resetStoreFields } from "../../stores/signal-field";
import { renderMd } from "../md/render";
import { feed, flushRender, startStream } from "./stream";
import { turnDone } from "../send/turn";
import { resetReadingNavs } from "../md/reading-nav";

beforeEach(async () => {
  await setLang("zh");
  resetStoreFields();
  resetReadingNavs();
  document.body.innerHTML = '<div id="messages"></div>';
  vi.stubGlobal("requestAnimationFrame", () => 1);
  vi.stubGlobal("cancelAnimationFrame", () => undefined);
});

afterEach(() => {
  resetReadingNavs();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

function renderedContent(md: HTMLElement): string {
  const sealed = md.querySelector(".md-sealed");
  const tail = md.querySelector(".md-tail");
  if (sealed || tail) return (sealed?.innerHTML || "") + (tail?.innerHTML || "");
  return md.innerHTML;
}

function normalizedMdHtml(src: string): string {
  const box = document.createElement("div");
  box.innerHTML = renderMd(src);
  return box.innerHTML;
}

describe("Streaming response stability: CJK chunks, tables, code blocks, cursor & abort history", () => {
  it("buffers split UTF-16 surrogate pairs across Chinese/emoji chunks and flushes cleanly", () => {
    const st = startStream()!;
    const sample = "基因表达结果 🧬 显示上调。";
    const splitAt = sample.indexOf("🧬") + 1; // splits high & low surrogate
    feed("text", sample.slice(0, splitAt), { type: "text_chunk", block_type: "text" });
    flushRender(st);
    expect(st.md.textContent).not.toContain("\uFFFD");
    feed("text", sample.slice(splitAt), { type: "text_chunk", block_type: "text" });
    flushRender(st);
    expect(st.md.textContent).toContain("🧬");
    expect(st.md.textContent).not.toContain("\uFFFD");
    turnDone("completed");
    expect(renderedContent(st.md)).toBe(normalizedMdHtml(sample));
  });

  it("holds incomplete streaming table rows outside <table> to avoid per-char reflow and commits cleanly on finish", () => {
    const st = startStream()!;
    const partial = "| 基因 | log2FC |\n| --- | --- |\n| COL1A1 | 2.14 |\n| MMP13 | 1.";
    feed("text", partial, { type: "text_chunk", block_type: "text" });
    flushRender(st);

    // Completed row is in tbody; incomplete streaming row is held in .md-stream-pending
    expect(st.md.querySelectorAll("tbody tr")).toHaveLength(1);
    expect(st.md.querySelector(".md-stream-pending")?.textContent).toContain("MMP13");

    // Finish the row with newline -> joins table cleanly
    feed("text", "85 |\n", { type: "text_chunk", block_type: "text" });
    flushRender(st);
    expect(st.md.querySelectorAll("tbody tr")).toHaveLength(2);
    expect(st.md.querySelector(".md-stream-pending")).toBeNull();

    // Final render matches whole renderMd byte-for-byte
    turnDone("completed");
    expect(st.md.classList.contains("cursor")).toBe(false);
    expect(st.md.classList.contains("is-streaming")).toBe(false);
    expect(st.wrap.querySelector(".msg-actions")).toBeTruthy();
    expect(renderedContent(st.md)).toBe(normalizedMdHtml(partial + "85 |\n"));
  });

  it("patches an open streaming code fence in place without recreating <pre> or resetting scrollLeft", () => {
    const st = startStream()!;
    feed("text", "```python\nx = 1\n", { type: "text_chunk", block_type: "text" });
    flushRender(st);

    const blockBefore = st.tail!.querySelector(".codeblock");
    const preBefore = st.tail!.querySelector("pre")!;
    expect(blockBefore).toBeTruthy();
    preBefore.scrollLeft = 42;

    feed("text", "y = x + 2\n", { type: "text_chunk", block_type: "text" });
    flushRender(st);

    // Same DOM nodes preserved in place
    expect(st.tail!.querySelector(".codeblock")).toBe(blockBefore);
    expect(st.tail!.querySelector("pre")).toBe(preBefore);
    expect(preBefore.scrollLeft).toBe(42);
    expect(preBefore.textContent).toContain("y = x + 2");

    // Closing and finishing produces exact final markup
    feed("text", "```\n", { type: "text_chunk", block_type: "text" });
    turnDone("completed");
    expect(renderedContent(st.md)).toBe(normalizedMdHtml("```python\nx = 1\ny = x + 2\n```\n"));
  });

  it("keeps aborted history accurate: partial text keeps stopped marker + action bar; empty cancel omits action bar", () => {
    // Case A: cancelled after partial streamed table/text
    const stA = startStream()!;
    const partial = "| A | B |\n| --- | --- |\n| 1 | 2";
    feed("text", partial, { type: "text_chunk", block_type: "text" });
    flushRender(stA);
    turnDone("cancelled", { status: "cancelled", cancelled: { reason: "user", request_id: "req-a" } });

    expect(stA.md.classList.contains("cursor")).toBe(false);
    expect(stA.md.classList.contains("is-streaming")).toBe(false);
    // Final render commits even the partial last row into the table
    expect(stA.md.querySelectorAll("tbody tr")).toHaveLength(1);
    expect(stA.wrap.querySelector(".msg-stopped")).toBeTruthy();
    expect(stA.wrap.querySelector(".msg-actions")).toBeTruthy();

    // Case B: cancelled before any assistant text arrives
    const stB = startStream()!;
    turnDone("cancelled", { status: "cancelled", cancelled: { reason: "user", request_id: "req-b" } });
    expect(stB.wrap.querySelector(".msg-stopped")).toBeTruthy();
    expect(stB.wrap.querySelector(".msg-actions")).toBeNull();
  });
});
