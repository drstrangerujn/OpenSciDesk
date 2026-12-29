import type { ComponentChildren } from "preact";
import { useState } from "preact/hooks";
import type { Copy } from "./copy";

export function fieldId(baseId: string, name: string): string {
  return `${baseId}-${name}`;
}

export function OutdatedNote({ show, c }: { show: boolean; c: Copy }) {
  return show ? (
    <p class="osd-muted" role="status">
      {c.inputsChanged}
    </p>
  ) : null;
}

export function Metric({ label, children }: { label: string; children: ComponentChildren }) {
  return (
    <>
      <dt>{label}</dt>
      <dd>{children}</dd>
    </>
  );
}

export function CopyableBlock({
  id,
  label,
  text,
  c,
}: {
  id: string;
  label: string;
  text: string;
  c: Copy;
}) {
  const [feedback, setFeedback] = useState<"idle" | "copied" | "failed">("idle");

  async function handleCopy(): Promise<void> {
    try {
      const clipboard = typeof navigator !== "undefined" ? navigator.clipboard : undefined;
      if (!clipboard || typeof clipboard.writeText !== "function") {
        throw new Error("clipboard unavailable");
      }
      await clipboard.writeText(text);
      setFeedback("copied");
    } catch {
      setFeedback("failed");
    }
  }

  return (
    <section class="osd-card">
      <div class="osd-row-between">
        <h4 id={id}>{label}</h4>
        <button type="button" onClick={() => void handleCopy()}>
          {c.copy}
        </button>
      </div>
      <pre class="osd-data" aria-labelledby={id}>
        <code>{text}</code>
      </pre>
      {feedback === "copied" && (
        <p class="osd-muted" role="status">
          {c.copied}
        </p>
      )}
      {feedback === "failed" && (
        <p class="osd-muted" role="status">
          {c.copyFailed}
        </p>
      )}
    </section>
  );
}

type NumericFieldProps = {
  id: string;
  label: string;
  value: string;
  onInput: (value: string) => void;
  step?: string;
};

export function NumericField({ id, label, value, onInput, step = "any" }: NumericFieldProps) {
  return (
    <div class="osd-field">
      <label htmlFor={id}>{label}</label>
      <input
        id={id}
        name={id}
        type="number"
        step={step}
        value={value}
        onInput={(event) => onInput(event.currentTarget.value)}
      />
    </div>
  );
}

export function SelectField({
  id,
  label,
  value,
  onChange,
  children,
}: {
  id: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  children: ComponentChildren;
}) {
  return (
    <div class="osd-field">
      <label htmlFor={id}>{label}</label>
      <select
        id={id}
        name={id}
        value={value}
        onChange={(event) => onChange(event.currentTarget.value)}
      >
        {children}
      </select>
    </div>
  );
}

export function CheckboxField({
  id,
  label,
  checked,
  onChange,
}: {
  id: string;
  label: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
}) {
  return (
    <label class="osd-check" htmlFor={id}>
      <input
        id={id}
        name={id}
        type="checkbox"
        checked={checked}
        onChange={(event) => onChange(event.currentTarget.checked)}
      />
      <span>{label}</span>
    </label>
  );
}
