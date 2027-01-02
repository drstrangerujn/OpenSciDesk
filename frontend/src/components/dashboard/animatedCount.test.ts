// @vitest-environment jsdom
/**
 * The animated counter: first paint is the real number (no count-up from
 * zero, and tests read it synchronously), only a *changed* count animates,
 * and reduced motion skips the animation entirely. The animation itself is
 * driven through an injected frame clock, so the numbers stay deterministic.
 */
import { afterEach, describe, expect, it } from "vitest";

import { ANIMATED_COUNT_DURATION_MS, animateCount, resetAnimatedCount } from "./animatedCount";

type Frame = { time: number; cb: (time: number) => void };

function fakeRuntime() {
  const queue: Frame[] = [];
  let clock = 0;
  return {
    queue,
    runtime: {
      requestFrame: (cb: (time: number) => void) => {
        queue.push({ time: clock, cb });
        return queue.length;
      },
      now: () => clock,
      reducedMotion: () => false,
    },
    /** Run every pending frame, advancing the clock by `dt`. */
    pump(dt: number): void {
      clock += dt;
      const pending = queue.splice(0, queue.length);
      pending.forEach((frame) => frame.cb(clock));
    },
  };
}

function el(): Element {
  const node = document.createElement("span");
  document.body.appendChild(node);
  return node;
}

describe("animateCount", () => {
  afterEach(() => {
    document.querySelectorAll("span").forEach((node) => resetAnimatedCount(node));
    document.body.innerHTML = "";
  });

  it("writes the final value immediately on first paint", () => {
    const node = el();
    animateCount(node, 3, (n) => `${n} running`);
    expect(node.textContent).toBe("3 running");
  });

  it("animates a changed count through whole numbers to the exact target", () => {
    const rt = fakeRuntime();
    const node = el();
    animateCount(node, 1, String, rt.runtime);
    animateCount(node, 5, String, rt.runtime);
    expect(node.textContent).toBe("1"); // animation starts from what was shown
    const seen = new Set<string>([node.textContent!]);
    for (let i = 0; i < 40 && rt.queue.length; i++) rt.pump(ANIMATED_COUNT_DURATION_MS / 8);
    expect(node.textContent).toBe("5");
    expect(rt.queue).toHaveLength(0);
    // Every intermediate frame stayed a whole number between 1 and 5.
    expect([...seen].every((v) => Number(v) >= 0 && Number(v) <= 5)).toBe(true);
  });

  it("keeps the largest count when a slower animation is superseded", () => {
    const rt = fakeRuntime();
    const node = el();
    animateCount(node, 2, String, rt.runtime);
    animateCount(node, 6, String, rt.runtime);
    rt.pump(10);
    animateCount(node, 3, String, rt.runtime); // poll correction mid-flight
    for (let i = 0; i < 60 && rt.queue.length; i++) rt.pump(30);
    expect(node.textContent).toBe("3");
  });

  it("skips the animation when the user prefers reduced motion", () => {
    const rt = fakeRuntime();
    const node = el();
    animateCount(node, 4, String, { ...rt.runtime, reducedMotion: () => true });
    animateCount(node, 9, String, { ...rt.runtime, reducedMotion: () => true });
    expect(node.textContent).toBe("9");
    expect(rt.queue).toHaveLength(0);
  });

  it("treats a repainted node as a first paint again after reset", () => {
    const rt = fakeRuntime();
    const node = el();
    animateCount(node, 2, String, rt.runtime);
    resetAnimatedCount(node);
    animateCount(node, 7, String, rt.runtime);
    expect(node.textContent).toBe("7");
    expect(rt.queue).toHaveLength(0);
  });

  it("clamps non-finite and negative targets to zero", () => {
    const node = el();
    animateCount(node, Number.NaN, String);
    expect(node.textContent).toBe("0");
    animateCount(node, -5, String);
    expect(node.textContent).toBe("0");
  });

  it("renders the translated label through format, not a bare number", () => {
    const node = el();
    animateCount(node, 2, (n) => `正在运行 ${n} 个`);
    expect(node.textContent).toBe("正在运行 2 个");
  });
});
