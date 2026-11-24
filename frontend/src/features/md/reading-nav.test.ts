// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { renderMd } from "./render";
import {
  attachReadingNav,
  resetReadingNavs,
  syncMessagesReadingNav,
} from "./reading-nav";
import { scheduleFramedRender } from "../messages/list";
import { replaceMessageAnswer } from "../send/candidate";
import { resetStoreFields } from "../../stores/signal-field";
import { feed, startStream } from "../messages/stream";
import { turnDone } from "../send/turn";

function makeLongChineseReport(): string {
  const para =
    "滑膜成纤维细胞亚群在不同骨关节炎表型中的转录组特征显示出显著异质性，结合多组学验证与临床评分队列分析，可以进一步区分炎症驱动型与基质重塑型两类核心路径，并在独立队列中保持稳定复现。";
  return [
    "# 一、研究背景与队列设计",
    para.repeat(2),
    "# 二、单细胞质控与批次整合",
    para.repeat(2),
    "```python\nimport scanpy as sc\nsc.pp.normalize_total(adata, target_sum=1e4)\n```",
    "# 三、核心亚群差异表达结果",
    para.repeat(2),
    "# 四、临床表型与影像关联",
    para.repeat(2),
    "# 五、局限性与后续验证计划",
    para.repeat(2),
  ].join("\n\n");
}

function stubMatchMedia(opts: { mobile?: boolean; reducedMotion?: boolean } = {}) {
  vi.stubGlobal(
    "matchMedia",
    vi.fn((query: string) => ({
      matches: query.includes("max-width")
        ? !!opts.mobile
        : query.includes("prefers-reduced-motion")
          ? !!opts.reducedMotion
          : false,
      media: query,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })),
  );
}

function mockScrollMetrics(
  scroller: HTMLElement,
  headings: HTMLElement[],
  state: { scrollTop: number; scrollHeight: number; clientHeight: number; clientWidth: number; headingTops: number[] },
) {
  Object.defineProperty(scroller, "scrollTop", {
    configurable: true,
    get: () => state.scrollTop,
    set: (v: number) => {
      state.scrollTop = v;
    },
  });
  Object.defineProperty(scroller, "scrollHeight", { configurable: true, get: () => state.scrollHeight });
  Object.defineProperty(scroller, "clientHeight", { configurable: true, get: () => state.clientHeight });
  Object.defineProperty(scroller, "clientWidth", { configurable: true, get: () => state.clientWidth });
  scroller.getBoundingClientRect = () =>
    ({ top: 0, left: 0, bottom: state.clientHeight, right: state.clientWidth, width: state.clientWidth, height: state.clientHeight, x: 0, y: 0, toJSON: () => ({}) }) as DOMRect;
  const scrollToSpy = vi.fn((arg: ScrollToOptions | number) => {
    if (typeof arg === "number") state.scrollTop = arg;
    else if (arg && typeof arg.top === "number") state.scrollTop = arg.top;
  });
  scroller.scrollTo = scrollToSpy as unknown as typeof scroller.scrollTo;

  headings.forEach((h, idx) => {
    h.getBoundingClientRect = () => {
      const top = (state.headingTops[idx] ?? 0) - state.scrollTop;
      return { top, left: 0, bottom: top + 28, right: 400, width: 400, height: 28, x: 0, y: 0, toJSON: () => ({}) } as DOMRect;
    };
  });
  return { scrollToSpy };
}

beforeEach(() => {
  resetReadingNavs();
  resetStoreFields();
  document.body.innerHTML = "";
  vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
    cb(performance.now());
    return 1;
  });
  vi.stubGlobal("cancelAnimationFrame", () => undefined);
});

afterEach(() => {
  resetReadingNavs();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

describe("reading navigation: compact mobile progress & desktop rail TOC", () => {
  it("shows ONLY desktop Rail TOC on wide desktop viewer, tracks active heading, jumps, and cleans up", () => {
    stubMatchMedia({ mobile: false, reducedMotion: false });
    const viewer = document.createElement("div");
    viewer.className = "viewer-body";
    const content = document.createElement("div");
    content.className = "md renderer-markdown";
    content.innerHTML = renderMd(makeLongChineseReport());
    viewer.appendChild(content);
    document.body.appendChild(viewer);

    const headings = Array.from(content.querySelectorAll<HTMLElement>("h1"));
    expect(headings).toHaveLength(5);

    const state = {
      scrollTop: 0,
      scrollHeight: 2400,
      clientHeight: 600,
      clientWidth: 920,
      headingTops: [20, 480, 960, 1440, 1920],
    };
    const { scrollToSpy } = mockScrollMetrics(viewer, headings, state);
    const controller = new AbortController();

    const handle = attachReadingNav({
      content,
      surface: "dock",
      signal: controller.signal,
    })!;
    expect(handle).toBeTruthy();
    expect(handle.mode).toBe("rail");
    expect(handle.shell.dataset.navMode).toBe("rail");

    const compact = handle.shell.querySelector<HTMLElement>(".osd-scroll-progress")!;
    const rail = handle.shell.querySelector<HTMLElement>(".osd-rail-toc")!;
    expect(compact.hidden).toBe(true);
    expect(rail.hidden).toBe(false);

    const railItems = Array.from(rail.querySelectorAll<HTMLButtonElement>(".osd-nav-item"));
    expect(railItems).toHaveLength(5);
    expect(railItems[0]!.getAttribute("aria-current")).toBe("location");

    // Scroll into section 3
    state.scrollTop = 1000;
    viewer.dispatchEvent(new Event("scroll"));
    expect(handle.activeIndex).toBe(2);
    expect(railItems[2]!.getAttribute("aria-current")).toBe("location");
    expect(railItems[0]!.getAttribute("aria-current")).toBeNull();

    // Jump to section 4
    railItems[3]!.click();
    expect(scrollToSpy).toHaveBeenCalledWith({ top: expect.any(Number), behavior: "smooth" });
    expect(handle.activeIndex).toBe(3);

    // Abort cleanup removes listeners and nav chrome
    const removeSpy = vi.spyOn(viewer, "removeEventListener");
    controller.abort();
    expect(removeSpy).toHaveBeenCalledWith("scroll", expect.any(Function));
    expect(viewer.querySelector(".osd-rail-toc")).toBeNull();
    expect(viewer.querySelector(".osd-scroll-progress")).toBeNull();
  });

  it("shows ONLY compact Scroll Progress on mobile, updates progress + section menu, and uses instant scroll for reduced motion", () => {
    stubMatchMedia({ mobile: true, reducedMotion: true });
    const viewer = document.createElement("div");
    viewer.className = "viewer-body";
    const content = document.createElement("div");
    content.className = "md renderer-markdown";
    content.innerHTML = renderMd(makeLongChineseReport());
    viewer.appendChild(content);
    document.body.appendChild(viewer);

    const headings = Array.from(content.querySelectorAll<HTMLElement>("h1"));
    const state = {
      scrollTop: 0,
      scrollHeight: 2000,
      clientHeight: 500,
      clientWidth: 390,
      headingTops: [10, 400, 800, 1200, 1600],
    };
    const { scrollToSpy } = mockScrollMetrics(viewer, headings, state);

    const handle = attachReadingNav({ content, surface: "dock" })!;
    expect(handle.mode).toBe("compact");
    const compact = handle.shell.querySelector<HTMLElement>(".osd-scroll-progress")!;
    const rail = handle.shell.querySelector<HTMLElement>(".osd-rail-toc")!;
    expect(compact.hidden).toBe(false);
    expect(rail.hidden).toBe(true);

    // Scroll halfway (750 / 1500 = 50%)
    state.scrollTop = 750;
    viewer.dispatchEvent(new Event("scroll"));
    expect(compact.querySelector(".osd-progress-track")?.getAttribute("aria-valuenow")).toBe("50");
    expect(compact.querySelector(".osd-progress-pct")?.textContent).toBe("50%");

    // Open section menu and jump to section 5
    const toggle = compact.querySelector<HTMLButtonElement>(".osd-progress-toggle")!;
    const menu = compact.querySelector<HTMLElement>(".osd-progress-menu")!;
    expect(menu.hidden).toBe(true);
    toggle.click();
    expect(menu.hidden).toBe(false);

    const items = Array.from(menu.querySelectorAll<HTMLButtonElement>(".osd-nav-item"));
    items[4]!.click();
    expect(menu.hidden).toBe(true);
    expect(scrollToSpy).toHaveBeenCalledWith({ top: expect.any(Number), behavior: "auto" });
  });

  it("enforces strictly one visible nav across surfaces (modal suppresses dock and restores on close)", () => {
    stubMatchMedia({ mobile: false });
    const dockBody = document.createElement("div");
    dockBody.className = "viewer-body";
    const dockMd = document.createElement("div");
    dockMd.className = "md renderer-markdown";
    dockMd.innerHTML = renderMd(makeLongChineseReport());
    dockBody.appendChild(dockMd);

    const modalBody = document.createElement("div");
    modalBody.id = "modal-body";
    const modalMd = document.createElement("div");
    modalMd.className = "md renderer-markdown";
    modalMd.innerHTML = renderMd(makeLongChineseReport());
    modalBody.appendChild(modalMd);
    document.body.append(dockBody, modalBody);

    const dockNav = attachReadingNav({ content: dockMd, surface: "dock" })!;
    expect(dockNav.shell.querySelector<HTMLElement>(".osd-rail-toc")!.hidden).toBe(false);

    const modalNav = attachReadingNav({ content: modalMd, surface: "modal" })!;
    expect(modalNav.shell.querySelector<HTMLElement>(".osd-rail-toc")!.hidden).toBe(false);
    expect(dockNav.shell.dataset.navSuppressed).toBe("true");
    expect(dockNav.shell.querySelector<HTMLElement>(".osd-rail-toc")!.hidden).toBe(true);

    modalNav.dispose();
    expect(dockNav.shell.dataset.navSuppressed).toBeUndefined();
    expect(dockNav.shell.querySelector<HTMLElement>(".osd-rail-toc")!.hidden).toBe(false);
  });

  it("attaches reading nav on real long chat history, turnDone, and candidate replacement while preserving :scope > .md", async () => {
    stubMatchMedia({ mobile: false });
    const host = document.createElement("div");
    host.id = "messages";
    Object.defineProperty(host, "clientWidth", { configurable: true, get: () => 960 });
    document.body.appendChild(host);

    const report = makeLongChineseReport();
    expect(report.length).toBeGreaterThan(1000);

    // 1. History load via off-DOM DocumentFragment stage (mirrors openConversation)
    const stage = document.createDocumentFragment();
    await new Promise<void>((resolve) => {
      scheduleFramedRender(
        [{ t: 1, seq: 1, kind: "msg", v: { role: "assistant", content: report, created_at: "2026-11-22T00:00:00Z" } }],
        { host: stage, onDone: resolve },
      );
    });
    host.replaceChildren(stage);
    const nav = syncMessagesReadingNav(host);
    expect(nav).toBeTruthy();
    const msg = host.querySelector<HTMLElement>(".msg.assistant")!;
    expect(msg.classList.contains("osd-reading-shell")).toBe(true);
    // Direct child invariant for research citations and candidate replacement!
    expect(msg.querySelector(":scope > .md")).toBeTruthy();
    expect(msg.querySelectorAll(".osd-rail-toc .osd-nav-item")).toHaveLength(5);

    // 2. Candidate answer replacement refreshes reading nav cleanly without stacking
    replaceMessageAnswer(msg, report + "\n\n# 六、补充附录\n\n补充数据与参数。");
    expect(msg.querySelectorAll(":scope > .osd-rail-toc")).toHaveLength(1);
    expect(msg.querySelectorAll(".osd-rail-toc .osd-nav-item")).toHaveLength(6);

    // 3. New streamed turn completion transfers the single #messages reading nav to the latest long report
    host.innerHTML = "";
    const st = startStream()!;
    feed("text", report, { type: "text_chunk", block_type: "text" });
    expect(st.wrap.querySelector(".osd-rail-toc")).toBeNull();
    turnDone("completed");
    expect(st.wrap.classList.contains("osd-reading-shell")).toBe(true);
    expect(st.wrap.querySelectorAll(".osd-rail-toc .osd-nav-item")).toHaveLength(5);
  });

  it("reserves real sticky top chrome + compact bar height on 390px jumps so first and middle headings land fully visible", () => {
    stubMatchMedia({ mobile: true, reducedMotion: false });

    // Real 390px shell layout: fixed/sticky top chrome (56px), padded #messages starting at y=56,
    // plus an overlapping fixed banner (18px into #messages) and a 51px sticky compact bar.
    const convHead = document.createElement("div");
    convHead.className = "conv-head";
    convHead.style.position = "sticky";
    convHead.style.top = "0px";
    convHead.getBoundingClientRect = () =>
      ({ top: 0, left: 0, bottom: 56, right: 390, width: 390, height: 56, x: 0, y: 0, toJSON: () => ({}) }) as DOMRect;

    const stickySub = document.createElement("div");
    stickySub.className = "bio-summary";
    stickySub.style.position = "sticky";
    stickySub.style.top = "0px";

    const host = document.createElement("div");
    host.id = "messages";
    host.style.paddingTop = "16px";
    const msg = document.createElement("div");
    msg.className = "msg assistant";
    const md = document.createElement("div");
    md.className = "md";
    md.innerHTML = renderMd(
      [
        "## 研究问题",
        "这是一段用于检查中文排版、阅读位置和章节导航的合成内容。".repeat(8),
        "## 数据与方法",
        "这是一段用于检查中文排版、阅读位置和章节导航的合成内容。".repeat(8),
        "## 结果",
        "这是一段用于检查中文排版、阅读位置和章节导航的合成内容。".repeat(8),
        "## 局限",
        "这是一段用于检查中文排版、阅读位置和章节导航的合成内容。".repeat(8),
      ].join("\n\n"),
    );
    msg.appendChild(md);
    host.append(stickySub, msg);
    document.body.append(convHead, host);

    const headings = Array.from(md.querySelectorAll<HTMLElement>("h2"));
    expect(headings.map((h) => h.textContent)).toEqual(["研究问题", "数据与方法", "结果", "局限"]);

    const scTop = 56;
    const stickySubHeight = 24;
    const barHeight = 51;
    const state = {
      scrollTop: 942,
      scrollHeight: 3200,
      clientHeight: 574,
      clientWidth: 390,
      shellDocTop: 85,
      mdDocTop: 180,
      mdHeight: 2200,
      headingDocTops: [180, 620, 1060, 1500],
    };

    Object.defineProperty(host, "scrollTop", {
      configurable: true,
      get: () => state.scrollTop,
      set: (v: number) => {
        state.scrollTop = Math.max(0, Math.min(state.scrollHeight - state.clientHeight, v));
      },
    });
    Object.defineProperty(host, "scrollHeight", { configurable: true, get: () => state.scrollHeight });
    Object.defineProperty(host, "clientHeight", { configurable: true, get: () => state.clientHeight });
    Object.defineProperty(host, "clientWidth", { configurable: true, get: () => state.clientWidth });
    host.getBoundingClientRect = () =>
      ({ top: scTop, left: 0, bottom: scTop + state.clientHeight, right: 390, width: 390, height: state.clientHeight, x: 0, y: scTop, toJSON: () => ({}) }) as DOMRect;
    host.scrollTo = ((arg: ScrollToOptions | number) => {
      if (typeof arg === "number") host.scrollTop = arg;
      else if (arg && typeof arg.top === "number") host.scrollTop = arg.top;
    }) as unknown as typeof host.scrollTo;

    stickySub.getBoundingClientRect = () =>
      ({ top: scTop, left: 0, bottom: scTop + stickySubHeight, right: 390, width: 390, height: stickySubHeight, x: 0, y: scTop, toJSON: () => ({}) }) as DOMRect;

    msg.getBoundingClientRect = () => {
      const top = scTop + state.shellDocTop - state.scrollTop;
      return { top, left: 16, bottom: top + state.mdHeight + 80, right: 374, width: 358, height: state.mdHeight + 80, x: 16, y: top, toJSON: () => ({}) } as DOMRect;
    };
    md.getBoundingClientRect = () => {
      const top = scTop + state.mdDocTop - state.scrollTop;
      return { top, left: 16, bottom: top + state.mdHeight, right: 374, width: 358, height: state.mdHeight, x: 16, y: top, toJSON: () => ({}) } as DOMRect;
    };
    headings.forEach((h, idx) => {
      h.getBoundingClientRect = () => {
        const top = scTop + state.headingDocTops[idx]! - state.scrollTop;
        return { top, left: 16, bottom: top + 30, right: 374, width: 358, height: 30, x: 16, y: top, toJSON: () => ({}) } as DOMRect;
      };
    });

    const handle = attachReadingNav({
      content: md,
      shell: msg,
      scrollContainer: host,
      surface: "messages",
    })!;
    expect(handle.mode).toBe("compact");

    const compactBar = msg.querySelector<HTMLElement>(".osd-scroll-progress")!;
    // Simulate real sticky compact bar resting below stickySub (or padded top) at scTop + max(24, 16) = 80
    const compactStickyTop = () => {
      const stickyFloor = scTop + Math.max(stickySubHeight, 16);
      const naturalTop = scTop + state.shellDocTop + 31 - state.scrollTop;
      return Math.max(stickyFloor, naturalTop);
    };
    compactBar.getBoundingClientRect = () => {
      const top = compactStickyTop();
      return { top, left: 16, bottom: top + barHeight, right: 374, width: 358, height: barHeight, x: 16, y: top, toJSON: () => ({}) } as DOMRect;
    };

    const toggle = compactBar.querySelector<HTMLButtonElement>(".osd-progress-toggle")!;
    const items = Array.from(compactBar.querySelectorAll<HTMLButtonElement>(".osd-progress-menu .osd-nav-item"));

    // 1. Jump to FIRST section ("研究问题") from mid-document
    toggle.click();
    items[0]!.click();
    const h0Rect = headings[0]!.getBoundingClientRect();
    const barAfter0 = compactBar.getBoundingClientRect();
    expect(h0Rect.top).toBeGreaterThanOrEqual(barAfter0.bottom + 10);
    expect(h0Rect.top).toBeGreaterThan(convHead.getBoundingClientRect().bottom);
    expect(handle.activeIndex).toBe(0);
    expect(compactBar.querySelector(".osd-progress-pct")?.textContent).toBe("0%");

    // 2. Jump to MIDDLE section ("结果")
    toggle.click();
    items[2]!.click();
    const h2Rect = headings[2]!.getBoundingClientRect();
    const barAfter2 = compactBar.getBoundingClientRect();
    expect(h2Rect.top).toBeGreaterThanOrEqual(barAfter2.bottom + 10);
    expect(handle.activeIndex).toBe(2);
    expect(compactBar.querySelector(".osd-progress-current")?.textContent).toBe("结果");
    // Scroll event after landing must keep "结果" active (no threshold snap-back)
    host.dispatchEvent(new Event("scroll"));
    expect(handle.activeIndex).toBe(2);
  });
});
