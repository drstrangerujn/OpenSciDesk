import { useEffect, useRef, useState } from "preact/hooks";
import { Icon } from "./icons";

/**
 * Inline two-step confirmation for small, self-contained deletions (a model
 * profile, a retained draft). The first press swaps the trigger for a short
 * inline question with confirm / cancel buttons in the same row; Escape,
 * Cancel, or a timeout disarms and hands focus back to the trigger. The state
 * is per component instance, so the armed question always belongs to the row
 * that was pressed. Irreversible, whole-object deletions (e.g. a whole
 * project) keep their stronger confirm flow and must not use this.
 */
const DISARM_AFTER_MS = 6000;

function HingedTrashIcon({ size, open }: { size: number; open: boolean }) {
  return (
    <svg
      class={"osd-hinged-bin" + (open ? " is-open" : "")}
      width={size}
      height={size}
      viewBox="0 0 20 20"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.7"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <g class="osd-bin-lid">
        <path d="M3.5 5.5 H16.5" />
        <path d="M7.5 5.5 V3.5 H12.5 V5.5" />
      </g>
      <path d="M5.5 6.5 L6.5 16.5 H13.5 L14.5 6.5" />
      <path d="M8.5 9.2 V14" />
      <path d="M11.5 9.2 V14" />
    </svg>
  );
}

export function TwoStepDelete({
  question,
  confirmLabel,
  cancelLabel,
  onConfirm,
  title,
  icon,
  label,
  size = 14,
}: {
  /** Full confirmation question shown when armed. */
  question: string;
  confirmLabel: string;
  cancelLabel: string;
  onConfirm: () => void;
  /** Accessible name of the idle trigger. */
  title: string;
  /** Icon trigger (icon-ghost); omit for a text trigger. */
  icon?: string;
  /** Text trigger label; used when `icon` is not set. */
  label?: string;
  size?: number;
}) {
  const [armed, setArmed] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout>>();
  const trigger = useRef<HTMLButtonElement>(null);
  const confirmBtn = useRef<HTMLButtonElement>(null);

  const disarm = (refocus: boolean) => {
    if (timer.current !== undefined) clearTimeout(timer.current);
    timer.current = undefined;
    setArmed(false);
    if (refocus && typeof document !== "undefined") trigger.current?.focus();
  };

  // Auto-disarm: an armed confirmation left alone reverts by itself.
  useEffect(() => {
    if (!armed) return;
    timer.current = setTimeout(() => disarm(false), DISARM_AFTER_MS);
    return () => {
      if (timer.current !== undefined) clearTimeout(timer.current);
      timer.current = undefined;
    };
  }, [armed]);

  // The armed question owns the focus until it is answered or dismissed.
  useEffect(() => {
    if (!armed || typeof document === "undefined") return;
    confirmBtn.current?.focus();
  }, [armed]);

  if (!armed) {
    return (
      <button
        ref={trigger}
        type="button"
        class={icon ? "icon-ghost" : "outline-btn small"}
        title={title}
        aria-label={title}
        onClick={() => setArmed(true)}
      >
        {icon === "trash-2" ? (
          <HingedTrashIcon size={size} open={false} />
        ) : icon ? (
          <Icon name={icon} size={size} />
        ) : (
          label
        )}
      </button>
    );
  }
  return (
    <span
      class="osd-confirm"
      role="group"
      aria-label={question}
      onKeyDown={(e) => {
        if ((e as KeyboardEvent).key === "Escape") {
          e.preventDefault();
          disarm(true);
        }
      }}
    >
      {icon === "trash-2" ? <HingedTrashIcon size={14} open={true} /> : null}
      <span class="osd-confirm-q">{question}</span>
      <button
        ref={confirmBtn}
        type="button"
        class="outline-btn small danger"
        onClick={() => {
          if (timer.current !== undefined) clearTimeout(timer.current);
          timer.current = undefined;
          setArmed(false);
          onConfirm();
        }}
      >
        {confirmLabel}
      </button>
      <button
        type="button"
        class="outline-btn small"
        onClick={() => disarm(true)}
      >
        {cancelLabel}
      </button>
      <span class="osd-confirm-bar" aria-hidden="true" />
    </span>
  );
}
