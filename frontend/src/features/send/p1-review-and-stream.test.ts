// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { h, render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Shell } from "../../components/dashboard/Shell";
import { setLang } from "../../i18n/runtime";
import { resetStoreFields } from "../../stores/signal-field";
import { currentId } from "../../stores/session";
import { _messagesFollow } from "../../stores/ui";
import { turnReviewChip } from "../messages/identity";
import { feedReasoning, sealText, startStream } from "../messages/stream";
import {
  ReadingRingMenu,
  updateReadingProgress,
} from "../motion/ReadingRingMenu";
import { AsyncReviewPill } from "../osd/DualSlotBar";
import { Dialog } from "../osd/ui";
import { osd } from "../osd/api";
import { handleReviewStatusEvent } from "./review-event";

vi.mock("../sessions/boot", () => ({ bindWorkbench: async () => undefined }));
vi.mock("../artifacts/boot", () => ({ finishArtifactsBoot: () => undefined }));

describe("Phase 1 P1-4 review chip, async review UI, reasoning stream, and scroll control", () => {
  let host: HTMLElement;

  beforeEach(async () => {
    host = document.createElement("div");
    document.body.appendChild(host);
    await setLang("zh");
  });

  afterEach(async () => {
    await act(() => render(null, host));
    updateReadingProgress(0, false);
    resetStoreFields();
    host.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("maps every async review lifecycle state cleanly across WS events and REST metadata", () => {
    expect(turnReviewChip({ type: "review_status", status: "pending" })).toEqual({
      text: "自动审阅中",
      tone: "neutral",
    });
    expect(turnReviewChip({ type: "review_status", status: "reviewing" })).toEqual({
      text: "自动审阅中",
      tone: "neutral",
    });
    expect(turnReviewChip({ type: "review_status", status: "revising" })).toEqual({
      text: "发现问题，更新新版中",
      tone: "warning",
    });
    expect(turnReviewChip({ type: "review_status", status: "completed_with_issues" })).toEqual({
      text: "发现问题",
      tone: "warning",
    });
    for (const unchecked of ["l0_only", "skipped", "cancelled_superseded"]) {
      const chip = turnReviewChip({ type: "review_status", status: unchecked });
      expect(chip).toEqual({ text: "未检视", tone: "neutral" });
      expect(chip.text).not.toContain("核验");
      // REST reload with the exact same metadata status produces the identical chip.
      expect(turnReviewChip({ metadata: { review_status: { status: unchecked } } })).toEqual(chip);
    }
    expect(turnReviewChip({ type: "review_status", status: "verified" })).toEqual({
      text: "已核验",
      tone: "verified",
    });
    // Bare legacy verified REST rows without coverage remain historical, never live Verified.
    expect(turnReviewChip({ review_status: { status: "verified" } })).toEqual({
      text: "历史审阅记录",
      tone: "neutral",
    });
    expect(turnReviewChip({ review_status: { status: "verified", anchors: ["a1"] } })).toEqual({
      text: "已核验",
      tone: "verified",
    });
  });

  it("updates turn badge and mounts collapsible v1/v2 comparison on review_status without yanking scroll", () => {
    currentId.value = "f-1";
    _messagesFollow.value = false;
    const msgs = document.createElement("div");
    msgs.id = "messages";
    msgs.scrollTop = 120;
    Object.defineProperty(msgs, "scrollHeight", { value: 1200, configurable: true });
    Object.defineProperty(msgs, "clientHeight", { value: 400, configurable: true });
    const row = document.createElement("div") as HTMLElement & { _messageText?: string };
    row.className = "msg assistant";
    row.dataset.messageId = "msg-v1";
    row._messageText = "v1 answer with <script>alert(1)</script>";
    const md = document.createElement("div");
    md.className = "md";
    md.textContent = row._messageText;
    row.appendChild(md);
    msgs.appendChild(row);
    document.body.appendChild(msgs);

    try {
      handleReviewStatusEvent({
        type: "review_status",
        root_frame_id: "f-1",
        frame_id: "f-1",
        message_id: "msg-v1",
        updated_message_id: "msg-v2",
        version: "v2",
        status: "verified",
        revision_round: 1,
        updated_text: "v2 fixed answer with safe <b>tags</b>",
        findings: [],
        actionable: [],
        needs_user_input: [],
      });

      expect(msgs.scrollTop).toBe(120);
      expect(_messagesFollow.value).toBe(false);
      expect(row.dataset.messageId).toBe("msg-v2");
      expect(row.dataset.v1MessageId).toBe("msg-v1");
      expect(row.dataset.reviewVersion).toBe("v2");
      expect(row.querySelector(":scope > .review-badge")?.textContent).toBe("已核验");
      const notice = row.querySelector(":scope > .review-revision-notice")!;
      expect(notice).not.toBeNull();
      expect(notice.querySelector("script")).toBeNull();
      const pres = notice.querySelectorAll("pre.review-revision-text");
      expect(pres).toHaveLength(2);
      expect(pres[0]?.textContent).toContain("<script>alert(1)</script>");
      expect(pres[1]?.textContent).toContain("v2 fixed answer");
    } finally {
      msgs.remove();
    }
  });

  it("renders ephemeral reasoning_chunk safely via Text node and collapses when prose seals", () => {
    const msgs = document.createElement("div");
    msgs.id = "messages";
    document.body.appendChild(msgs);
    try {
      const st = startStream()!;
      expect(st).not.toBeNull();
      feedReasoning("<img src=x onerror=alert(1)>step 1\n", { turn: 1 });
      const details = st.wrap.querySelector<HTMLDetailsElement>(":scope > details.live-reasoning")!;
      expect(details).not.toBeNull();
      expect(details.dataset.live).toBe("true");
      expect(details.querySelector("img")).toBeNull();
      expect(details.querySelector(".live-reasoning-text")?.textContent).toBe(
        "<img src=x onerror=alert(1)>step 1\n",
      );
      sealText(st);
      expect(details.hasAttribute("open")).toBe(false);
      expect(details.dataset.live).toBe("false");
    } finally {
      msgs.remove();
    }
  });

  it("exposes AsyncReviewPill toggle and ReadingRingMenu consolidated jump-to-bottom without #osd-scroll-progress", async () => {
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.includes("/review/async-config") && (!init || init.method !== "PUT")) {
        return Response.json({ ok: true, enabled: true, reviewer_model: null });
      }
      if (url.includes("/review/async-config") && init?.method === "PUT") {
        return Response.json({ ok: true, enabled: false, reviewer_model: null });
      }
      return Response.json({});
    });
    vi.stubGlobal("fetch", fetchMock);

    await act(() => render(h(Shell, {}), host));
    expect(host.querySelector("#osd-scroll-progress")).toBeNull();

    const pillHost = document.createElement("div");
    host.appendChild(pillHost);
    await act(() => render(h(AsyncReviewPill, {}), pillHost));
    const pill = pillHost.querySelector<HTMLButtonElement>(".osd-async-review-pill")!;
    expect(pill).not.toBeNull();
    expect(pill.getAttribute("aria-pressed")).toBe("true");
    await act(async () => {
      pill.click();
      await Promise.resolve();
    });
    expect(
      fetchMock.mock.calls.some(
        ([u, i]) => String(u).includes("/review/async-config") && i?.method === "PUT",
      ),
    ).toBe(true);

    // Consolidated ReadingRingMenu offers the one jump-to-bottom action and scroll-state CSS.
    const msgs = document.createElement("div");
    msgs.id = "messages";
    Object.defineProperty(msgs, "scrollHeight", { value: 900, configurable: true });
    Object.defineProperty(msgs, "clientHeight", { value: 300, configurable: true });
    document.body.appendChild(msgs);
    try {
      const ringHost = document.createElement("div");
      host.appendChild(ringHost);
      updateReadingProgress(0.5, true);
      await act(() => render(h(ReadingRingMenu, {}), ringHost));
      ringHost.querySelector<HTMLButtonElement>("#osd-reading-ring")!.click();
      await act(() => render(h(ReadingRingMenu, {}), ringHost));
      const jump = ringHost.querySelector<HTMLButtonElement>(".osd-reading-menu-jump")!;
      expect(jump.textContent).toContain("回到底部");
      jump.click();
      const motionCss = readFileSync(resolve(__dirname, "../../styles/motion.css"), "utf8");
      const messagesCss = readFileSync(resolve(__dirname, "../messages/messages.css"), "utf8");
      expect(motionCss).toContain("container-type: scroll-state");
      expect(motionCss).not.toMatch(/animation-duration:\s*0\.01ms/);
      expect(messagesCss).toContain("padding-bottom: max(56px");
      expect(typeof osd.review.run).toBe("function");
    } finally {
      msgs.remove();
    }
  });

  it("supports MWG P2 native dialog closedby=any light-dismiss fallback and progressive CSS optimizations", async () => {
    const showModal = vi.fn();
    const close = vi.fn();
    Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
      configurable: true,
      writable: true,
      value: showModal,
    });
    Object.defineProperty(HTMLDialogElement.prototype, "close", {
      configurable: true,
      writable: true,
      value: close,
    });
    const closedBySpy = vi.fn();
    await act(() =>
      render(
        h(Dialog, {
          title: "Test Dialog",
          close: closedBySpy,
          children: h("p", null, "Body content"),
        }),
        host,
      ),
    );
    const dlg = host.querySelector<HTMLDialogElement>("dialog.osd-dialog")!;
    expect(dlg).not.toBeNull();
    expect(dlg.getAttribute("closedby")).toBe("any");
    expect(showModal).toHaveBeenCalledOnce();
    // Clicking inner body never light-dismisses.
    dlg.querySelector("p")!.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(closedBySpy).not.toHaveBeenCalled();
    // Clicking the backdrop target outside dialog bounds triggers fallback close when closedBy is absent.
    dlg.getBoundingClientRect = () => ({ left: 100, right: 300, top: 100, bottom: 250, width: 200, height: 150 } as DOMRect);
    dlg.dispatchEvent(new MouseEvent("click", { bubbles: false, clientX: 10, clientY: 10 }));
    expect(closedBySpy).toHaveBeenCalledOnce();

    const messagesCss = readFileSync(resolve(__dirname, "../messages/messages.css"), "utf8");
    const traceTsx = readFileSync(resolve(__dirname, "../messages/ResearchTrace.tsx"), "utf8");
    expect(traceTsx).toContain('closedby: "any"');
    expect(messagesCss).toContain("content-visibility: auto;");
    expect(messagesCss).toContain("@supports (interpolate-size: allow-keywords)");
    expect(messagesCss).not.toMatch(/animation-duration:\s*0\.01ms/);
  });
});
