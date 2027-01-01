// @vitest-environment jsdom
import { h, render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLang } from "../../i18n/runtime";
import { currentId, msgCursor, msgHasEarlier, noteHistoryMutation } from "../../stores/session";
import { resetStoreFields } from "../../stores/signal-field";
import { stepEls } from "../../stores/stream";
import { _messagesFollow } from "../../stores/ui";
import {
  interleaveHistory,
  projectRevisionMessages,
  renderHistoryItem,
  renderStored,
  setRenderStoredStepImpl,
} from "../messages/list";
import {
  applyResearchActivity,
  closeOpenResearchSources,
  mountResearchTrace,
} from "../messages/research";
import { cancelledIdentity, stoppedMarker } from "../messages/stopped";
import { syncMessagesReadingNav, resetReadingNavs } from "../md/reading-nav";
import { setCustomizeExpertMode } from "../customize/state";
import { DualSlotBar } from "../osd/DualSlotBar";
import { clearConversationChrome } from "../sessions/dom";
import { setLoadedStepWindowStart } from "../messages/open";
import { loadEarlierMessages, yieldToMain } from "../sessions/messages";
import { handleReviewStatusEvent } from "./review-event";
import { registerSendHandlers, resetSendHandlers } from "./handlers";
import { buildStepCard, renderStoredStep, type Step } from "./step";

function structureSignature(row: HTMLElement): Record<string, unknown> {
  return {
    role: row.classList.contains("assistant") ? "assistant" : "user",
    messageId: row.dataset.messageId ?? null,
    text: row.querySelector(":scope > .md")?.textContent?.trim() ?? "",
    badge: row.querySelector(":scope > .review-badge")?.textContent?.trim() ?? null,
    hasRevisionNotice: !!row.querySelector(":scope > .review-revision-notice"),
  };
}

describe("Golden replay, research overlay cleanup, DualSlot popover, and yield helpers", () => {
  let host: HTMLElement;

  beforeEach(async () => {
    host = document.createElement("div");
    host.id = "messages";
    document.body.appendChild(host);
    currentId.value = "f-golden-1";
    await setLang("zh");
  });

  afterEach(async () => {
    closeOpenResearchSources();
    resetReadingNavs();
    resetSendHandlers();
    setRenderStoredStepImpl(null);
    await act(() => render(null, host));
    resetStoreFields();
    host.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("aligns live WS turn + v2 revision DOM with REST reload without yanking scroll", () => {
    _messagesFollow.value = false;
    host.scrollTop = 180;
    Object.defineProperty(host, "scrollHeight", { value: 1600, configurable: true });
    Object.defineProperty(host, "clientHeight", { value: 600, configurable: true });

    registerSendHandlers();
    setRenderStoredStepImpl((step, target) => renderStoredStep(step as Step, target));
    const liveStep = buildStepCard({
      step_id: "s-1",
      kind: "search",
      title: "检索归档记录",
      status: "completed",
      output: { summary: "命中 6 条记录" },
    });
    host.appendChild(liveStep.card);

    const liveRow = renderStored(
      {
        message_id: "msg-v1",
        role: "assistant",
        content: "初步结论 v1。",
        metadata: { review_status: { status: "pending" } },
      },
      host,
    ) as HTMLElement;

    applyResearchActivity(liveRow, {
      execution_id: "exec-1",
      item: { id: "s-1", kind: "search", status: "completed" },
    });

    const beforeScrollTop = host.scrollTop;
    const v2Payload = {
      type: "review_status" as const,
      root_frame_id: "f-golden-1",
      frame_id: "f-golden-1",
      message_id: "msg-v2",
      v1_message_id: "msg-v1",
      updated_message_id: "msg-v2",
      version: "v2" as const,
      status: "verified",
      revision_round: 1,
      revision_notice: "已根据审阅发现修订，补充了统计分母。",
      reviewed_candidate_sha256: "abc123",
      anchors: ["s-1"],
      updated_text: "修订结论 v2（补充统计分母）。",
      findings: [],
      actionable: [],
      needs_user_input: [],
    };
    handleReviewStatusEvent(v2Payload);
    handleReviewStatusEvent(v2Payload);
    expect(Math.abs(host.scrollTop - beforeScrollTop)).toBeLessThan(2);
    expect(liveRow.querySelector(":scope > .review-revision-notice details")?.textContent).toContain(
      "初步结论 v1。",
    );
    expect(liveRow.querySelectorAll(":scope > .review-revision-notice")).toHaveLength(1);

    const reloadHost = document.createElement("div");
    const items = interleaveHistory(
      [
        {
          message_id: "msg-v1",
          role: "assistant",
          content: "初步结论 v1。",
          created_at: "2026-09-14T00:00:01Z",
          review_status: { status: "pending", unverified: true, version: "v1" },
        },
        {
          message_id: "msg-v2",
          role: "assistant",
          content: "修订结论 v2（补充统计分母）。",
          created_at: "2026-09-14T00:00:05Z",
          review_status: {
            status: "verified",
            unverified: false,
            version: "v2",
            supersedes_message_id: "msg-v1",
            v1_message_id: "msg-v1",
            revision_round: 1,
            reviewed_candidate_sha256: "abc123",
            anchors: ["s-1"],
          },
        },
      ],
      [
        {
          step_id: "s-1",
          kind: "search",
          title: "检索归档记录",
          status: "completed",
          created_at: Date.parse("2026-09-14T00:00:00Z"),
          seq: 0,
          output: { summary: "命中 6 条记录" },
        },
      ],
    );
    const rendered = items.map((item) => renderHistoryItem(item, reloadHost) as HTMLElement | null);
    const stepReplay = rendered[0] ?? null;
    const replayRows = reloadHost.querySelectorAll<HTMLElement>(".msg.assistant");
    expect(replayRows).toHaveLength(1);
    const replayRow = replayRows[0]!;

    expect(stepReplay).not.toBeNull();
    expect(stepReplay?.querySelector(".step-title")?.textContent?.trim()).toBe(
      liveStep.card.querySelector(".step-title")?.textContent?.trim(),
    );
    expect(structureSignature(replayRow).messageId).toBe(structureSignature(liveRow).messageId);
    expect(structureSignature(replayRow).text).toBe(structureSignature(liveRow).text);
    expect(structureSignature(replayRow).badge).toBe(structureSignature(liveRow).badge);
    expect(structureSignature(replayRow).hasRevisionNotice).toBe(true);
    expect(structureSignature(liveRow).hasRevisionNotice).toBe(true);
    expect(replayRow.querySelector(":scope > .review-revision-notice details")?.textContent).toContain(
      "初步结论 v1。",
    );
  });

  it("opens and closes research overlay via closeOpenResearchSources without any document.body MutationObserver", async () => {
    const observerSpy = vi.fn(() => ({
      observe: vi.fn(),
      disconnect: vi.fn(),
      takeRecords: vi.fn(() => []),
    }));
    vi.stubGlobal("MutationObserver", observerSpy);

    const msg = document.createElement("div");
    msg.className = "msg assistant";
    const md = document.createElement("div");
    md.className = "md";
    md.textContent = "Result";
    msg.appendChild(md);
    host.appendChild(msg);

    await act(() =>
      mountResearchTrace(msg, {
        execution_id: "exec-res-1",
        sources: [{ title: "OA Cartilage Trial", pmid: "99887766" }],
        activity: [{ id: "a-1", kind: "search", status: "completed" }],
      }),
    );

    const trigger = msg.querySelector<HTMLButtonElement>(".research-source-trigger")!;
    await act(() => trigger.click());
    expect(document.querySelector(".research-source-overlay")).not.toBeNull();
    expect(observerSpy).not.toHaveBeenCalled();

    await act(() => closeOpenResearchSources());
    expect(document.querySelector(".research-source-overlay")).toBeNull();
  });

  it("supports scheduler.yield() with setTimeout fallback and DualSlotBar native popover", async () => {
    const yieldSpy = vi.fn(async () => undefined);
    vi.stubGlobal("scheduler", { yield: yieldSpy });
    await yieldToMain();
    expect(yieldSpy).toHaveBeenCalledTimes(1);

    vi.stubGlobal("scheduler", undefined);
    await expect(yieldToMain()).resolves.toBeUndefined();

    const barHost = document.createElement("div");
    document.body.appendChild(barHost);
    try {
      setCustomizeExpertMode(false);
      await act(() => render(h(DualSlotBar, {}), barHost));
      expect(barHost.querySelector('button[popovertarget="osd-review-popover"]')).toBeNull();

      setCustomizeExpertMode(true);
      await act(() => render(h(DualSlotBar, {}), barHost));
      const popBtn = barHost.querySelector<HTMLButtonElement>('button[popovertarget="osd-review-popover"]')!;
      const popCard = barHost.querySelector<HTMLElement>('#osd-review-popover[popover="auto"]')!;
      expect(popBtn).not.toBeNull();
      expect(popCard).not.toBeNull();
      expect(barHost.querySelector('.osd-async-review-pill[aria-pressed]')).not.toBeNull();

      expect(popCard.getAttribute("data-open")).toBe("false");
      await act(() => popBtn.click());
      expect(popCard.getAttribute("data-open")).toBe("true");
      expect(popCard.querySelector(".osd-review-popover-settings")).not.toBeNull();
    } finally {
      setCustomizeExpertMode(false);
      await act(() => render(null, barHost));
      barHost.remove();
    }
  });

  it("keeps reading-nav fast-path stable on repeated syncMessagesReadingNav calls", () => {
    const msg = document.createElement("div");
    msg.className = "msg assistant";
    const md = document.createElement("div");
    md.className = "md";
    md.innerHTML = `<h2 id="sec-1">A</h2><p>${"x".repeat(320)}</p><h2 id="sec-2">B</h2><p>${"y".repeat(320)}</p>`;
    msg.appendChild(md);
    host.appendChild(msg);

    const h1 = syncMessagesReadingNav(host);
    const h2 = syncMessagesReadingNav(host);
    expect(h1).not.toBeNull();
    expect(h2).toBe(h1);
  });

  it("closes open research overlays on clearConversationChrome and refreshes nav when a middle heading mutates", async () => {
    const msg = document.createElement("div");
    msg.className = "msg assistant";
    const md = document.createElement("div");
    md.className = "md";
    md.innerHTML = `<h2 id="s1">First</h2><p>${"a".repeat(250)}</p><h2 id="s2">Middle</h2><p>${"b".repeat(250)}</p><h2 id="s3">Last</h2><p>${"c".repeat(250)}</p>`;
    msg.appendChild(md);
    host.appendChild(msg);

    const nav1 = syncMessagesReadingNav(host);
    expect(nav1).not.toBeNull();
    expect(nav1!.headings.map((item) => item.text)).toEqual(["First", "Middle", "Last"]);

    const mid = md.querySelector("#s2")!;
    mid.textContent = "Middle Updated";
    const nav2 = syncMessagesReadingNav(host);
    expect(nav2).not.toBeNull();
    expect(nav2).not.toBe(nav1);
    expect(nav2!.headings.map((item) => item.text)).toEqual(["First", "Middle Updated", "Last"]);

    await act(() =>
      mountResearchTrace(msg, {
        execution_id: "exec-chrome-1",
        sources: [{ title: "Overlay Cleanup Paper", pmid: "11223344" }],
        activity: [{ id: "a-1", kind: "search", status: "completed" }],
      }),
    );
    await act(() => msg.querySelector<HTMLButtonElement>(".research-source-trigger")!.click());
    expect(document.querySelector(".research-source-overlay")).not.toBeNull();

    await act(() => clearConversationChrome());
    expect(document.querySelector(".research-source-overlay")).toBeNull();
  });

  it("renders localized stop markers for token_limit, wall_time_s, and engine_limit wall_time_limit", () => {
    const tokId = cancelledIdentity({ reason: "token_limit", request_id: "r-tok" });
    const wallId = cancelledIdentity({ reason: "wall_time_s", request_id: "r-wall" });
    const engId = cancelledIdentity({
      reason: "engine_limit",
      terminal_reason: "wall_time_limit",
      request_id: "r-eng",
    });

    expect(tokId?.reason).toBe("token_limit");
    expect(wallId?.reason).toBe("wall_time_s");
    expect(engId?.reason).toBe("wall_time_s");

    const tokNode = stoppedMarker(tokId!);
    const wallNode = stoppedMarker(wallId!);
    const engNode = stoppedMarker(engId!);
    expect(tokNode.dataset.stopReason).toBe("token_limit");
    expect(tokNode.textContent).toContain("Token");
    expect(wallNode.dataset.stopReason).toBe("wall_time_s");
    expect(wallNode.textContent).toContain("时间上限");
    expect(engNode.dataset.stopReason).toBe("wall_time_s");
    expect(engNode.textContent).toContain("时间上限");
  });

  it("pairs cross-page v1_preview onto v2 and suppresses stale v1 when paging older messages", () => {
    const projected = projectRevisionMessages(
      [
        {
          message_id: "msg-v2-cross",
          role: "assistant",
          content: "跨页修订结论 v2。",
          created_at: "2026-09-14T00:00:05Z",
          review_status: {
            status: "verified",
            unverified: false,
            version: "v2",
            supersedes_message_id: "msg-v1-offpage",
            v1_message_id: "msg-v1-offpage",
            revision_round: 1,
            v1_preview: {
              message_id: "msg-v1-offpage",
              content: "跨页前稿 v1 内容。",
              created_at: "2026-09-14T00:00:00Z",
            },
          },
        },
      ],
    );
    expect(projected).toHaveLength(1);
    const v2Node = renderStored(projected[0]!, host) as HTMLElement;
    expect(v2Node.querySelector(":scope > .review-revision-notice details")?.textContent).toContain(
      "跨页前稿 v1 内容。",
    );

    const olderPage = interleaveHistory(
      [
        {
          message_id: "msg-v1-offpage",
          role: "assistant",
          content: "跨页前稿 v1 内容。",
          created_at: "2026-09-14T00:00:00Z",
          review_status: { status: "candidate", version: "v1" },
        },
      ],
      [],
      { supersededV1Ids: new Set(["msg-v1-offpage"]) },
    );
    expect(olderPage).toHaveLength(0);
  });

  it("ignores headings inside [hidden] ancestors consistently across collector and fast path", () => {
    const msg = document.createElement("div");
    msg.className = "msg assistant";
    const md = document.createElement("div");
    md.className = "md";
    md.innerHTML =
      `<h2 id="vis-1">Visible 1</h2><p>${"a".repeat(250)}</p>` +
      `<div hidden><h2 id="hid-sec">Hidden Ancestor</h2></div>` +
      `<h2 id="vis-2">Visible 2</h2><p>${"b".repeat(250)}</p>` +
      `<h2 id="vis-3">Visible 3</h2><p>${"c".repeat(250)}</p>`;
    msg.appendChild(md);
    host.appendChild(msg);

    const h1 = syncMessagesReadingNav(host);
    const h2 = syncMessagesReadingNav(host);
    expect(h1).not.toBeNull();
    expect(h2).toBe(h1);
    expect(h1!.headings.map((item) => item.text)).toEqual(["Visible 1", "Visible 2", "Visible 3"]);
  });

  it("abandons chunked loadEarlierMessages without committing staged steps or cursor on mutation", async () => {
    setRenderStoredStepImpl((step, target) => renderStoredStep(step as Step, target));
    const earlierBar = document.createElement("div");
    earlierBar.id = "msgs-earlier";
    host.appendChild(earlierBar);
    msgCursor.value = 50;
    msgHasEarlier.value = true;
    setLoadedStepWindowStart("f-golden-1", Date.parse("2026-09-14T00:01:00Z"));

    let releaseYield!: () => void;
    const yieldSpy = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          releaseYield = resolve;
        }),
    );
    vi.stubGlobal("scheduler", { yield: yieldSpy });

    const items = [
      {
        id: 1000,
        session_id: "frame-1",
        seq: 1,
        turn_id: "t-old",
        run_id: null,
        ts: Date.parse("2026-09-14T00:00:10Z"),
        data: { kind: "tool_call", call_id: "s-chunk-1", name: "search", args: {} },
        text: null,
      },
      {
        id: 1001,
        session_id: "frame-1",
        seq: 2,
        turn_id: "t-old",
        run_id: null,
        ts: Date.parse("2026-09-14T00:00:11Z"),
        data: { kind: "tool_call", call_id: "s-chunk-2", name: "search", args: {} },
        text: null,
      },
      ...Array.from({ length: 42 }, (_, idx) => ({
        id: idx + 1,
        session_id: "frame-1",
        seq: idx + 3,
        turn_id: "t-old",
        run_id: null,
        ts: Date.parse(`2026-09-14T00:00:${String(idx % 60).padStart(2, "0")}Z`),
        data: idx % 2 === 0
          ? { kind: "user_msg", attachments: [] }
          : { kind: "assistant_msg", bindings: [], partial: false, fixes_item: null },
        text: `Old message ${idx}`,
      })),
    ];
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(
          JSON.stringify({ items, next: null }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      ),
    );

    const pending = loadEarlierMessages();
    await vi.waitFor(() => expect(yieldSpy).toHaveBeenCalledTimes(1));
    expect((stepEls.value as Record<string, unknown>)["s-chunk-1"]).toBeUndefined();
    expect(msgCursor.value).toBe(50);

    noteHistoryMutation();
    releaseYield();
    await pending;

    expect((stepEls.value as Record<string, unknown>)["s-chunk-1"]).toBeUndefined();
    expect(msgCursor.value).toBe(50);
    expect(host.querySelectorAll(".msg")).toHaveLength(0);
  });
});
