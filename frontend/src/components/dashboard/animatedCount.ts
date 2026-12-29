/**
 * Animated numeric counters for the dashboard's *live* counts — the running
 * header count and the per-project running badges. Nothing here ever animates
 * scientific data: the helper only ever formats a count the poll just changed.
 *
 * First paint (no previous value) writes the final number immediately: a list
 * that appears must not count up from zero, and tests read it synchronously.
 * The animation runs only when a count the element already showed changes.
 */

type CountRuntime = {
  requestFrame: (cb: (time: number) => void) => number;
  now: () => number;
  reducedMotion: () => boolean;
};

const defaults: CountRuntime = {
  requestFrame: (cb) =>
    typeof requestAnimationFrame === "function" ? requestAnimationFrame(cb) : 0,
  now: () =>
    typeof performance !== "undefined" && typeof performance.now === "function"
      ? performance.now()
      : Date.now(),
  reducedMotion: () =>
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches,
};

export const ANIMATED_COUNT_DURATION_MS = 450;

const previous = new WeakMap<Element, number>();
const running = new WeakMap<Element, number>();

function easeOut(t: number): number {
  return 1 - (1 - t) * (1 - t);
}

/** Drop an element's remembered value: a repainted node counts from its first paint. */
export function resetAnimatedCount(el: Element): void {
  previous.delete(el);
  const frame = running.get(el);
  if (frame && typeof cancelAnimationFrame === "function") cancelAnimationFrame(frame);
  running.delete(el);
}

/**
 * Show `to` on `el`, animating from the value it last displayed.
 * `format` renders the whole label so translated word order survives
 * ("{0} running" / "正在运行 {0} 个"). Immediate when there is no previous
 * value, when motion is reduced, or when no frame scheduler exists.
 */
export function animateCount(
  el: Element,
  to: number,
  format: (value: number) => string,
  runtime?: Partial<CountRuntime>,
): void {
  const rt: CountRuntime = { ...defaults, ...runtime };
  const target = Number.isFinite(to) ? Math.max(0, Math.floor(to)) : 0;
  const from = previous.get(el);
  previous.set(el, target);
  const write = (value: number): void => {
    el.textContent = format(value);
  };
  if (
    from === undefined ||
    from === target ||
    rt.reducedMotion() ||
    typeof document === "undefined" ||
    document.hidden
  ) {
    const frame = running.get(el);
    if (frame && typeof cancelAnimationFrame === "function") cancelAnimationFrame(frame);
    running.delete(el);
    write(target);
    return;
  }
  const start = rt.now();
  const tick = (time: number): void => {
    if (!el.isConnected) {
      running.delete(el);
      return;
    }
    const t = Math.min(1, Math.max(0, (time - start) / ANIMATED_COUNT_DURATION_MS));
    // Whole numbers on the way; the final frame is exactly the real count.
    write(t >= 1 ? target : Math.floor(from + (target - from) * easeOut(t)));
    if (t < 1) running.set(el, rt.requestFrame(tick));
    else running.delete(el);
  };
  const frame = running.get(el);
  if (frame && typeof cancelAnimationFrame === "function") cancelAnimationFrame(frame);
  running.set(el, rt.requestFrame(tick));
}
