import { useState } from "preact/hooks";
import type { Copy, LangCode } from "./copy";
import { asString } from "./payload";

export type ToolkitRequest = (
  path: string,
  body?: Record<string, unknown>,
  method?: "GET" | "POST",
) => Promise<Record<string, unknown>>;

/** What every tab of the dialog receives. */
export interface ToolkitTabProps {
  request: ToolkitRequest;
  lang: LangCode;
  c: Copy;
  baseId: string;
}

export function errorMessage(error: unknown): string {
  if (error instanceof Error && error.message.trim()) return error.message;
  if (typeof error === "string" && error.trim()) return error;
  return "Request failed";
}

export async function defaultToolkitRequest(
  path: string,
  body?: Record<string, unknown>,
  method: "GET" | "POST" = body === undefined ? "GET" : "POST",
): Promise<Record<string, unknown>> {
  const response = await fetch(`/api/v1/osd/toolkit${path}`, {
    method,
    credentials: "same-origin",
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const detail =
      payload && typeof payload === "object" && !Array.isArray(payload)
        ? (payload as Record<string, unknown>).error
        : undefined;
    throw new Error(detail ? String(detail) : `Request failed (HTTP ${response.status})`);
  }
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    throw new Error("Invalid JSON response from research toolkit");
  }
  return payload as Record<string, unknown>;
}

/** The payload, or an error when the route reports a failure in a 200 answer. */
export function requireOk(payload: Record<string, unknown>): Record<string, unknown> {
  if (payload.ok === false) throw new Error(asString(payload.error) || "Request failed");
  return payload;
}

/**
 * A result that is shown only while the inputs it was made from are unchanged.
 * Without this, a result for old inputs looks like the answer to the new ones,
 * also when the answer arrives after the edit.
 */
export function useBoundResult<T>(
  inputs: readonly unknown[],
): [current: T | null, set: (value: T | null) => void, outdated: boolean] {
  const [held, setHeld] = useState<{ inputs: readonly unknown[]; value: T } | null>(null);
  const matches =
    held !== null &&
    held.inputs.length === inputs.length &&
    held.inputs.every((value, index) => Object.is(value, inputs[index]));
  return [
    matches ? held.value : null,
    (value) => setHeld(value === null ? null : { inputs, value }),
    held !== null && !matches,
  ];
}

export interface ToolkitAction<T> {
  /** The answer, or null when there is none for the inputs on screen. */
  result: T | null;
  /** An answer exists, but for inputs that were edited since. */
  outdated: boolean;
  busy: boolean;
  error: string | null;
  run: (body: Record<string, unknown>) => Promise<void>;
  clear: () => void;
}

/**
 * One button of a tab: sends a POST, then holds the answer or the error.
 * `inputs` are the values the answer depends on (see `useBoundResult`), and
 * `read` turns the payload into the result or throws to report a failure.
 */
export function useToolkitAction<T>(
  request: ToolkitRequest,
  path: string,
  inputs: readonly unknown[],
  read: (payload: Record<string, unknown>) => T,
): ToolkitAction<T> {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult, outdated] = useBoundResult<T>(inputs);

  async function run(body: Record<string, unknown>): Promise<void> {
    setBusy(true);
    setError(null);
    try {
      setResult(read(await request(path, body, "POST")));
    } catch (err) {
      setResult(null);
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return { result, outdated, busy, error, run, clear: () => setResult(null) };
}
