/**
 * Progressive Notebook mount.
 *
 * Creating and laying out every cell in one task froze the window for over
 * half a second on a session with a few hundred cells. The first paint of a
 * session now mounts what a dock can show and the rest follows in short tasks,
 * back to back, until the DOM is the same as after a full mount. The browser
 * paints and handles input between two tasks.
 *
 * Anything that needs a cell that is not there yet finishes the mount first:
 * the browser's find, the Tab key, Select all, printing, scrolling to the
 * placeholder, and the features that jump to a cell.
 *
 * No Preact or store imports: the features that jump to a cell depend on this
 * file without pulling in the Notebook dock.
 */

/** More than a dock shows at once, even for one-line cells. */
export const FIRST_MOUNT_CELLS = 16;
/** Cells the first step adds; later steps follow what that one cost. */
export const MOUNT_STEP_CELLS = 16;
/** Script time one step aims for; with its layout and paint, under 50 ms. */
export const MOUNT_STEP_MS = 24;
const MAX_STEP_CELLS = 64;
/** Stand-in height of a cell that is not mounted yet. */
export const PENDING_CELL_PX = 180;

/** What one session's list has mounted so far. */
let frame: string | null = null;
let limit = 0;
let started = false;
let scheduled = false;
let generation = 0;
let stepCells = MOUNT_STEP_CELLS;
let paint: (() => void) | null = null;

export type MountRequest = {
  frameId: string | null;
  /** Cells the list would show in full. */
  total: number;
  /** The pane is not at its top, so its first paint may show any cell. */
  scrolled: boolean;
  /** The pane follows a run and is about to scroll to its end. */
  following: boolean;
  /** Repaints the list with the current limit. */
  repaint: () => void;
};

/**
 * How many cells this paint may mount. Once a session has been mounted in
 * full it stays that way, so later renders never take a cell away.
 */
export function nextMountLimit({ frameId, total, scrolled, following, repaint }: MountRequest): number {
  if (frame !== frameId) {
    frame = frameId;
    limit = FIRST_MOUNT_CELLS;
    stepCells = MOUNT_STEP_CELLS;
    started = false;
  }
  if (total > 0) {
    if (total <= limit || following || (scrolled && !started)) limit = Infinity;
    started = true;
  }
  paint = total > limit ? repaint : null;
  if (paint) scheduleStep();
  return limit;
}

let channel: MessageChannel | null = null;
let queued: (() => void) | null = null;

/**
 * A new task, so the browser can paint or handle input first. Not a chain of
 * timers: browsers hold those back 4 ms each, and not one step per animation
 * frame: the wait for the next frame made the whole mount take longer.
 */
function nextTask(run: () => void): void {
  if (typeof MessageChannel !== "function") {
    setTimeout(run, 0);
    return;
  }
  if (!channel) {
    channel = new MessageChannel();
    channel.port1.onmessage = () => {
      const task = queued;
      queued = null;
      if (task) task();
    };
  }
  queued = run;
  channel.port2.postMessage(null);
}

function scheduleStep(): void {
  if (scheduled) return;
  scheduled = true;
  const mine = generation;
  const step = (): void => {
    if (mine !== generation) return;
    scheduled = false;
    if (!paint) return;
    const begun = performance.now();
    limit += stepCells;
    paint();
    const spent = Math.max(performance.now() - begun, 0.1);
    stepCells = Math.max(4, Math.min(MAX_STEP_CELLS, stepCells * 2, Math.round((stepCells * MOUNT_STEP_MS) / spent)));
  };
  // The first step waits until the opening paint is on screen.
  if (limit === FIRST_MOUNT_CELLS && typeof requestAnimationFrame === "function")
    requestAnimationFrame(() => setTimeout(step, 0));
  else nextTask(step);
}

/** Mount every remaining cell now, for a caller about to look one up. */
export function completeNotebookMount(): void {
  if (!paint) return;
  limit = Infinity;
  paint();
}

type MountBox = {
  scrollTop: number;
  scrollHeight: number;
  clientHeight: number;
  querySelector?: (selector: string) => Element | null;
};

let unwatch: (() => void) | null = null;

/** Keys whose default action looks at the whole page. Runs before it does. */
function needsEveryCell(event: KeyboardEvent): boolean {
  if (event.key === "Tab" || event.key === "F3") return true;
  if (!event.ctrlKey && !event.metaKey) return false;
  const key = String(event.key).toLowerCase();
  return key === "f" || key === "g" || key === "a" || key === "p";
}

/**
 * While cells are missing, finish the mount for whatever would notice. Bound
 * by the paint that leaves cells out, removed by the one that adds the last.
 */
export function watchPendingCells(body: MountBox | null, pending: boolean): void {
  if (!pending) {
    unwatch?.();
    unwatch = null;
    return;
  }
  if (unwatch || typeof window === "undefined" || !window.addEventListener) return;
  const onKey = (event: KeyboardEvent): void => {
    if (needsEveryCell(event)) completeNotebookMount();
  };
  const onScroll = (event: Event): void => {
    if (!body || (event.target as unknown) !== body) return;
    const rest = body.querySelector?.(".notebook-pending");
    const top = rest?.getBoundingClientRect().top;
    const bottom = (body as unknown as Element).getBoundingClientRect?.().bottom;
    // One more screen of margin, so ordinary scrolling never sees the gap.
    if (top === undefined || bottom === undefined || top > bottom + body.clientHeight) return;
    const atEnd = body.scrollHeight - body.scrollTop - body.clientHeight < 2;
    completeNotebookMount();
    // The stand-in height is an estimate: whoever went to the end stays there.
    if (atEnd) body.scrollTop = body.scrollHeight;
  };
  window.addEventListener("keydown", onKey, true);
  window.addEventListener("scroll", onScroll, true);
  window.addEventListener("beforeprint", completeNotebookMount);
  unwatch = () => {
    window.removeEventListener("keydown", onKey, true);
    window.removeEventListener("scroll", onScroll, true);
    window.removeEventListener("beforeprint", completeNotebookMount);
  };
}

export function resetNotebookMount(): void {
  frame = null;
  limit = 0;
  started = false;
  scheduled = false;
  queued = null;
  stepCells = MOUNT_STEP_CELLS;
  generation += 1;
  paint = null;
  unwatch?.();
  unwatch = null;
}
