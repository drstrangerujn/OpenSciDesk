/** Progressive Notebook mount: which cells each paint may mount. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  FIRST_MOUNT_CELLS,
  MOUNT_STEP_CELLS,
  completeNotebookMount,
  nextMountLimit,
  resetNotebookMount,
  watchPendingCells,
} from "./mount";

/** Runs one list through the mount the way renderNotebook does. */
function list(frameId: string, size: number) {
  const limits: number[] = [];
  const view = {
    limits,
    total: size,
    onScreen: true,
    paint(over: { scrolled?: boolean; following?: boolean } = {}): number {
      const limit = nextMountLimit({
        frameId,
        total: view.total,
        scrolled: false,
        following: false,
        ...over,
        repaint: () => {
          if (view.onScreen) view.paint();
        },
      });
      limits.push(limit);
      return limit;
    },
  };
  return view;
}

describe("progressive Notebook mount", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal("requestAnimationFrame", undefined);
    vi.stubGlobal("MessageChannel", undefined);
    // Every step costs nothing, so its size doubles.
    vi.stubGlobal("performance", { now: () => 0 });
    resetNotebookMount();
  });
  afterEach(() => {
    resetNotebookMount();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("mounts a short notebook at once", () => {
    const view = list("f", FIRST_MOUNT_CELLS);
    expect(view.paint()).toBe(Infinity);
    vi.runAllTimers();
    expect(view.limits).toHaveLength(1);
  });

  it("grows step by step until every cell is mounted, then stays full", () => {
    const view = list("f", FIRST_MOUNT_CELLS + 3 * MOUNT_STEP_CELLS);
    view.paint();
    vi.runAllTimers();
    expect(view.limits).toEqual([
      FIRST_MOUNT_CELLS,
      FIRST_MOUNT_CELLS + MOUNT_STEP_CELLS,
      Infinity,
    ]);
    view.total += 500;
    expect(view.paint()).toBe(Infinity);
  });

  it("does not count the empty list painted while the session loads", () => {
    const view = list("f", 0);
    view.paint();
    view.total = 300;
    expect(view.paint()).toBe(FIRST_MOUNT_CELLS);
  });

  it("schedules one step however many renders arrive in a frame", () => {
    const view = list("f", 300);
    view.paint();
    view.paint();
    view.paint();
    vi.advanceTimersToNextTimer();
    expect(view.limits.at(-1)).toBe(FIRST_MOUNT_CELLS + MOUNT_STEP_CELLS);
    expect(vi.getTimerCount()).toBe(1);
  });

  it("mounts everything for a scrolled pane or a followed run", () => {
    expect(list("a", 300).paint({ scrolled: true })).toBe(Infinity);
    expect(list("b", 300).paint({ following: true })).toBe(Infinity);
  });

  it("keeps stepping when the reader scrolls after the first paint", () => {
    const view = list("f", 300);
    view.paint();
    expect(view.paint({ scrolled: true })).toBe(FIRST_MOUNT_CELLS);
  });

  it("completes synchronously for a jump to a cell", () => {
    const view = list("f", 300);
    view.paint();
    completeNotebookMount();
    expect(view.limits.at(-1)).toBe(Infinity);
    vi.runAllTimers();
    expect(view.limits).toHaveLength(2);
  });

  it("stops while off screen and resumes on the next render", () => {
    const view = list("f", 300);
    view.paint();
    view.onScreen = false;
    vi.runAllTimers();
    expect(view.limits).toHaveLength(1);
    view.onScreen = true;
    view.paint();
    vi.runAllTimers();
    expect(view.limits.at(-1)).toBe(Infinity);
  });

  it("starts over for another session", () => {
    const first = list("a", 300);
    first.paint();
    completeNotebookMount();
    expect(list("b", 300).paint()).toBe(FIRST_MOUNT_CELLS);
  });

  it("adds fewer cells per step when a step is slow, more when it is fast", () => {
    let now = 0;
    let costPerCell = 6;
    vi.stubGlobal("performance", { now: () => now });
    const view = list("f", 5000);
    let before = FIRST_MOUNT_CELLS;
    const paint = view.paint.bind(view);
    view.paint = (over) => {
      const limit = paint(over);
      if (Number.isFinite(limit)) now += (limit - before) * costPerCell;
      before = limit;
      return limit;
    };
    view.paint();
    const grown = (): number => {
      const from = view.limits.at(-1)!;
      vi.advanceTimersToNextTimer();
      return view.limits.at(-1)! - from;
    };
    expect(grown()).toBe(MOUNT_STEP_CELLS);
    expect(grown()).toBe(4);
    costPerCell = 0.1;
    expect(grown()).toBe(4);
    expect(grown()).toBe(8);
    for (let i = 0; i < 6; i += 1) grown();
    expect(grown()).toBe(64);
  });
});

describe("what finishes the mount early", () => {
  let page: EventTarget;
  const body = Object.assign(new EventTarget(), {
    scrollTop: 0,
    scrollHeight: 50_000,
    clientHeight: 800,
    pendingTop: 20_000,
    querySelector: (): unknown => ({ getBoundingClientRect: () => ({ top: body.pendingTop }) }),
    getBoundingClientRect: () => ({ bottom: 800 }),
  });
  const open = () => {
    const view = list("f", 300);
    view.paint();
    watchPendingCells(body as never, true);
    return view;
  };
  const press = (init: Record<string, unknown>) =>
    page.dispatchEvent(Object.assign(new Event("keydown"), { ctrlKey: false, metaKey: false, ...init }));
  const scrolled = (target: unknown = body) => {
    const event = new Event("scroll");
    Object.defineProperty(event, "target", { value: target });
    page.dispatchEvent(event);
  };

  beforeEach(() => {
    vi.useFakeTimers();
    page = new EventTarget();
    // Keep the target given to the event: this page has no DOM tree.
    vi.stubGlobal("window", {
      addEventListener: (type: string, run: (e: Event) => void) => page.addEventListener(type, run),
      removeEventListener: (type: string, run: (e: Event) => void) => page.removeEventListener(type, run),
    });
    vi.stubGlobal("requestAnimationFrame", undefined);
    vi.stubGlobal("MessageChannel", undefined);
    resetNotebookMount();
    Object.assign(body, { scrollTop: 0, scrollHeight: 50_000, pendingTop: 20_000 });
  });
  afterEach(() => {
    resetNotebookMount();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it.each([
    ["Tab", { key: "Tab" }],
    ["Shift+Tab", { key: "Tab", shiftKey: true }],
    ["Ctrl+F", { key: "f", ctrlKey: true }],
    ["Cmd+F", { key: "f", metaKey: true }],
    ["Cmd+G", { key: "g", metaKey: true }],
    ["F3", { key: "F3" }],
    ["Ctrl+A", { key: "A", ctrlKey: true }],
    ["Ctrl+P", { key: "p", ctrlKey: true }],
  ])("%s", (_name, init) => {
    const view = open();
    press(init);
    expect(view.limits.at(-1)).toBe(Infinity);
  });

  it("printing", () => {
    const view = open();
    page.dispatchEvent(new Event("beforeprint"));
    expect(view.limits.at(-1)).toBe(Infinity);
  });

  it("not typing", () => {
    const view = open();
    press({ key: "f" });
    press({ key: "Enter" });
    press({ key: "c", ctrlKey: true });
    expect(view.limits).toEqual([FIRST_MOUNT_CELLS]);
  });

  it("scrolling near the cells that are missing, not before", () => {
    const view = open();
    scrolled();
    scrolled({});
    expect(view.limits).toEqual([FIRST_MOUNT_CELLS]);
    body.pendingTop = 1500;
    scrolled();
    expect(view.limits.at(-1)).toBe(Infinity);
  });

  it("scrolling to the end, and stays there when the real cells are taller", () => {
    const view = list("f", 300);
    view.paint();
    watchPendingCells(body as never, true);
    const paint = view.paint.bind(view);
    view.paint = (over) => {
      body.scrollHeight = 90_000;
      return paint(over);
    };
    Object.assign(body, { scrollTop: 49_200, pendingTop: -30_000 });
    scrolled();
    expect(body.scrollTop).toBe(90_000);
  });

  it("no longer listens once every cell is there", () => {
    const view = open();
    watchPendingCells(body as never, false);
    press({ key: "Tab" });
    scrolled();
    expect(view.limits).toEqual([FIRST_MOUNT_CELLS]);
  });
});
