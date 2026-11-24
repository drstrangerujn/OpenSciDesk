/**
 * Clean-room motion micro-kernel for OpenSciDesk (strict TypeScript port from Veloce UI):
 * - Interruptible 2nd-order spring solver (`createSpring`)
 * - Hardware-accelerated WAAPI FLIP layout transitions (`captureFlipRects`, `playFlipRects`)
 * - High-frequency Signal -> CSS custom property binder (`useSignalCssVar`)
 * - Color helper (`hexToHsl`)
 *
 * Respects `prefersReducedMotion()` and degrades deterministically in jsdom/SSR.
 */
import { effect, type Signal } from "@preact/signals";
import type { RefObject } from "preact";
import { useEffect } from "preact/hooks";
import { prefersReducedMotion } from "./sliding";

export interface SpringConfig {
  stiffness?: number;
  damping?: number;
  mass?: number;
}

export interface SpringController {
  set: (nextTarget: number, immediate?: boolean) => void;
  setConfig: (nextCfg: SpringConfig) => void;
  subscribe: (cb: (value: number, velocity: number) => void) => () => void;
  destroy: () => void;
}

function isMotionDisabled(): boolean {
  if (typeof document !== "undefined" && document.documentElement?.dataset?.reducedMotion === "true") {
    return true;
  }
  return prefersReducedMotion();
}

export function createSpring(
  initial = 0,
  initialConfig: SpringConfig = { stiffness: 260, damping: 22, mass: 1 },
): SpringController {
  const config = { stiffness: 260, damping: 22, mass: 1, ...initialConfig };
  let value = initial;
  let target = initial;
  let velocity = 0;
  let rafId = 0;
  let lastTime = 0;
  const listeners = new Set<(val: number, vel: number) => void>();

  const step = (now: number): void => {
    const dt = Math.min((now - lastTime) / 1000, 0.032);
    lastTime = now;
    const { stiffness, damping, mass } = config;
    const force = -stiffness * (value - target) - damping * velocity;
    const accel = force / Math.max(0.01, mass);
    velocity += accel * dt;
    value += velocity * dt;

    listeners.forEach((cb) => cb(value, velocity));

    if (Math.abs(velocity) < 0.08 && Math.abs(target - value) < 0.08) {
      value = target;
      velocity = 0;
      listeners.forEach((cb) => cb(value, 0));
      rafId = 0;
      return;
    }
    if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
      rafId = window.requestAnimationFrame(step);
    } else {
      rafId = 0;
    }
  };

  return {
    set(nextTarget: number, immediate = false): void {
      target = nextTarget;
      const canRaf =
        typeof window !== "undefined" &&
        typeof window.requestAnimationFrame === "function" &&
        typeof performance !== "undefined";
      if (immediate || isMotionDisabled() || !canRaf) {
        if (rafId && typeof window !== "undefined" && typeof window.cancelAnimationFrame === "function") {
          window.cancelAnimationFrame(rafId);
        }
        rafId = 0;
        value = nextTarget;
        velocity = 0;
        listeners.forEach((cb) => cb(value, 0));
        return;
      }
      if (!rafId) {
        lastTime = performance.now();
        rafId = window.requestAnimationFrame(step);
      }
    },
    setConfig(nextCfg: SpringConfig): void {
      Object.assign(config, nextCfg);
    },
    subscribe(cb: (value: number, velocity: number) => void): () => void {
      listeners.add(cb);
      cb(value, velocity);
      return () => {
        listeners.delete(cb);
      };
    },
    destroy(): void {
      if (rafId && typeof window !== "undefined" && typeof window.cancelAnimationFrame === "function") {
        window.cancelAnimationFrame(rafId);
      }
      rafId = 0;
      listeners.clear();
    },
  };
}

export function captureFlipRects(container: HTMLElement | null): Map<string, DOMRect> {
  const map = new Map<string, DOMRect>();
  if (!container || typeof container.querySelectorAll !== "function") return map;
  container.querySelectorAll<HTMLElement>("[data-flip-id]").forEach((el) => {
    const id = el.getAttribute("data-flip-id");
    if (id && typeof el.getBoundingClientRect === "function") {
      map.set(id, el.getBoundingClientRect());
    }
  });
  return map;
}

export function playFlipRects(
  container: HTMLElement | null,
  prevMap: Map<string, DOMRect> | null,
  duration = 340,
): void {
  if (!container || !prevMap || !prevMap.size || isMotionDisabled()) return;
  if (typeof container.querySelectorAll !== "function") return;
  container.querySelectorAll<HTMLElement>("[data-flip-id]").forEach((el) => {
    const id = el.getAttribute("data-flip-id");
    if (!id || typeof el.getBoundingClientRect !== "function" || typeof el.animate !== "function") return;
    const prev = prevMap.get(id);
    if (!prev) return;
    const next = el.getBoundingClientRect();
    const dx = prev.left - next.left;
    const dy = prev.top - next.top;
    if (Math.abs(dx) < 0.5 && Math.abs(dy) < 0.5) return;
    el.animate(
      [
        { transform: `translate(${dx}px, ${dy}px)` },
        { transform: "translate(0, 0)" },
      ],
      { duration, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
    );
  });
}

export function useSignalCssVar<T extends HTMLElement>(
  elRef: RefObject<T>,
  varName: string,
  sig: Signal<number | string>,
  unit = "",
): void {
  useEffect(() => {
    return effect(() => {
      const val = sig.value;
      if (elRef.current) {
        elRef.current.style.setProperty(varName, `${val}${unit}`);
      }
    });
  }, [elRef, varName, sig, unit]);
}

export function hexToHsl(hex: string): { h: number; s: number; l: number } {
  const raw = (hex || "#1d4ed8").replace("#", "").trim();
  const full = raw.length === 3 ? raw.split("").map((c) => c + c).join("") : raw.padEnd(6, "0").slice(0, 6);
  const num = Number.parseInt(full, 16);
  if (Number.isNaN(num)) return { h: 220, s: 75, l: 48 };
  const r = ((num >> 16) & 255) / 255;
  const g = ((num >> 8) & 255) / 255;
  const b = (num & 255) / 255;
  const max = Math.max(r, g, b);
  const min = Math.min(r, g, b);
  let h = 0;
  let s = 0;
  const l = (max + min) / 2;
  if (max !== min) {
    const d = max - min;
    s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
    switch (max) {
      case r:
        h = (g - b) / d + (g < b ? 6 : 0);
        break;
      case g:
        h = (b - r) / d + 2;
        break;
      case b:
        h = (r - g) / d + 4;
        break;
    }
    h *= 60;
  }
  return {
    h: Math.round(h),
    s: Math.round(s * 100),
    l: Math.round(l * 100),
  };
}
