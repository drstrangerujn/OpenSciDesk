import type { ComponentChildren } from "preact";
import { useEffect, useRef, useState } from "preact/hooks";
import { apiErrorText } from "../artifacts/api";
import { currentId, project } from "../../stores/session";
import type { Scope } from "./api";
import { useCloseGuard } from "./useCloseGuard";

export function workspaceScope(): Scope {
  return { project_id: project.value ?? undefined, session_id: currentId.value ?? undefined };
}

/** Team mode keeps instance-wide surfaces for the administrator; that is no failure. */
export function isAdminOnly(error: unknown): boolean {
  const { status, code } = (error ?? {}) as { status?: unknown; code?: unknown };
  return status === 403 && code === "admin_only";
}

export function useRead<T>(load: (signal: AbortSignal) => Promise<T>, key: string | number | null = "") {
  const [revision, setRevision] = useState(0);
  const [result, setResult] = useState<{ key: typeof key; revision: number; data?: T; error?: string }>();
  useEffect(() => {
    if (key === null) return;
    const controller = new AbortController();
    void load(controller.signal).then(
      (data) => { if (!controller.signal.aborted) setResult({ key, revision, data }); },
      (error: unknown) => {
        if (!controller.signal.aborted) setResult({ key, revision, error: apiErrorText(error) });
      },
    );
    return () => controller.abort();
  // The key identifies the read and its scope.
  }, [key, revision]);
  const current = result?.key === key && result.revision === revision ? result : undefined;
  return {
    data: current?.data,
    error: current?.error,
    busy: key !== null && !current,
    reload: () => setRevision((value) => value + 1),
  };
}

export function useAction<T>() {
  const [data, setData] = useState<T>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const pending = useRef(false);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);
  return {
    data, error, busy,
    run: async (action: () => Promise<T>) => {
      if (pending.current) return;
      pending.current = true;
      setBusy(true);
      setError("");
      try {
        const next = await action();
        if (alive.current) setData(next);
        return alive.current ? next : undefined;
      } catch (cause) {
        if (alive.current) {
          setError(apiErrorText(cause));
        }
      } finally {
        pending.current = false;
        if (alive.current) setBusy(false);
      }
    },
  };
}

export function Section({ id, title, children }: { id?: string; title: string; children: ComponentChildren }) {
  return <section id={id} class="osd osd-section"><h3>{title}</h3>{children}</section>;
}

export function Feedback({ busy, error, retry }: { busy?: boolean; error?: string; retry?: () => void }) {
  if (busy) return <p class="osd-muted" role="status">正在处理…</p>;
  if (!error) return null;
  return <p class="osd-warning" role="alert">{error} {retry && <button type="button" onClick={retry}>重试</button>}</p>;
}

export function Dialog({ title, close, drawer, children }: {
  title: string; close: () => void; drawer?: boolean; children: ComponentChildren;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const guard = useCloseGuard(close);
  useEffect(() => {
    const node = dialog.current;
    node?.showModal();
    return () => node?.close();
  }, []);
  return (
    <dialog
      ref={dialog}
      class={`osd osd-dialog${drawer ? " osd-drawer" : ""}`}
      aria-label={title}
      {...guard.dialogProps}
      onClick={(event) => {
        const node = dialog.current;
        if (!node || "closedBy" in HTMLDialogElement.prototype || event.target !== node) return;
        const rect = node.getBoundingClientRect();
        const outside =
          (rect.width === 0 && rect.height === 0) ||
          event.clientX < rect.left ||
          event.clientX > rect.right ||
          event.clientY < rect.top ||
          event.clientY > rect.bottom;
        if (outside && !guard.isDirty()) close();
      }}
    >
      <header class="osd-dialog-head">
        <h2>{title}</h2>
        <button type="button" aria-label="关闭" onClick={close}>关闭</button>
      </header>
      <div class="osd-dialog-body">{children}</div>
    </dialog>
  );
}

export function publicHref(raw?: string): string | undefined {
  if (!raw) return;
  try {
    const url = new URL(raw);
    if (url.protocol === "https:" || url.protocol === "http:") return url.href;
  } catch { /* no link */ }
}

export function downloadText(name: string, text: string, type = "text/plain") {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function jsonObject(text: string): Record<string, unknown> {
  const value: unknown = JSON.parse(text);
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("请输入 JSON 对象");
  return value as Record<string, unknown>;
}
