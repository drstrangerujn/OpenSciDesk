import { useEffect, useRef, useState } from "preact/hooks";
import { prefersReducedMotion } from "./sliding";

function formatNumber(value: number, decimals: number, grouped = false): string {
  if (!Number.isFinite(value)) return "—";
  let raw: string;
  if (decimals <= 0) {
    raw = String(Math.round(value));
  } else {
    const fixed = value.toFixed(decimals);
    raw = fixed.replace(/\.0+$/, "").replace(/(\.\d*[1-9])0+$/, "$1");
  }
  if (!grouped) return raw;
  const dot = raw.indexOf(".");
  if (dot < 0) return raw.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  const intPart = raw.slice(0, dot).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return `${intPart}${raw.slice(dot)}`;
}

function isDeterministicEnv(durationMs: number): boolean {
  if (durationMs <= 0 || typeof window === "undefined" || prefersReducedMotion()) return true;
  if (typeof navigator !== "undefined" && /jsdom/i.test(navigator.userAgent)) return true;
  return typeof window.requestAnimationFrame !== "function";
}

const WHEEL_DIGITS = ["0", "1", "2", "3", "4", "5", "6", "7", "8", "9"] as const;

export function AnimatedNumber({
  value,
  decimals = 0,
  prefix = "",
  suffix = "",
  durationMs = 420,
  grouped = false,
}: {
  value: number | null | undefined;
  decimals?: number;
  prefix?: string;
  suffix?: string;
  durationMs?: number;
  grouped?: boolean;
}) {
  const valid = value != null && Number.isFinite(value);
  const target = valid ? (value as number) : 0;
  const deterministic = !valid || isDeterministicEnv(durationMs);

  const [display, setDisplay] = useState<number>(() => (deterministic ? target : 0));
  const currentRef = useRef<number>(deterministic ? target : 0);

  useEffect(() => {
    if (!valid) return;
    if (isDeterministicEnv(durationMs)) {
      currentRef.current = target;
      setDisplay(target);
      return;
    }
    const startVal = currentRef.current;
    if (Math.abs(target - startVal) < 1e-4) {
      currentRef.current = target;
      setDisplay(target);
      return;
    }
    let raf = 0;
    const startAt = typeof performance !== "undefined" ? performance.now() : Date.now();
    const tick = (now: number) => {
      const elapsed = Math.max(0, (typeof performance !== "undefined" ? now : Date.now()) - startAt);
      const t = Math.min(1, elapsed / durationMs);
      const eased = 1 - Math.pow(1 - t, 3);
      const next = startVal + (target - startVal) * eased;
      currentRef.current = next;
      setDisplay(next);
      if (t < 1) {
        raf = window.requestAnimationFrame(tick);
      } else {
        currentRef.current = target;
        setDisplay(target);
      }
    };
    raf = window.requestAnimationFrame(tick);
    return () => {
      if (raf) window.cancelAnimationFrame(raf);
    };
  }, [target, valid, durationMs]);

  if (!valid) return <span>—</span>;
  const formatted = formatNumber(deterministic ? target : display, decimals, grouped);
  if (deterministic) {
    return (
      <span class="osd-num">
        {prefix}
        {formatted}
        {suffix}
      </span>
    );
  }
  const fullLabel = `${prefix}${formatNumber(target, decimals, grouped)}${suffix}`;
  return (
    <span class="osd-num osd-odo" aria-label={fullLabel}>
      {prefix ? <span aria-hidden="true">{prefix}</span> : null}
      {Array.from(formatted).map((ch, idx) =>
        ch >= "0" && ch <= "9" ? (
          <span key={`d-${formatted.length - idx}`} class="osd-odo-col" aria-hidden="true">
            <span class="osd-odo-track" style={{ "--osd-digit": Number(ch) } as Record<string, string | number>}>
              {WHEEL_DIGITS.map((digit) => (
                <span key={digit}>{digit}</span>
              ))}
            </span>
          </span>
        ) : (
          <span key={`s-${formatted.length - idx}`} class="osd-odo-sep" aria-hidden="true">
            {ch}
          </span>
        ),
      )}
      {suffix ? <span aria-hidden="true">{suffix}</span> : null}
    </span>
  );
}
