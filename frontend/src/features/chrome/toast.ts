/** Fan-out stacked feedback surface shared by confirmed actions and recovery prompts. */
export type ToastAction = { label: string; run: () => void };

interface ToastEntry {
  id: number;
  message: string;
  error: boolean;
  action?: ToastAction;
  at: number;
  durationMs: number;
  timer?: ReturnType<typeof setTimeout>;
}

const MAX_STACK = 4;
let nextId = 1;
let stack: ToastEntry[] = [];
let hovered = false;
let showRaf: number | null = null;

function cancelShowRaf(): void {
  if (showRaf !== null) {
    if (typeof window !== "undefined" && typeof window.cancelAnimationFrame === "function") {
      window.cancelAnimationFrame(showRaf);
    }
    showRaf = null;
  }
}

function clearTimers(entries: ToastEntry[]): void {
  for (const item of entries) {
    if (item.timer !== undefined) {
      clearTimeout(item.timer);
      item.timer = undefined;
    }
  }
}

function removeToast(id: number): void {
  const idx = stack.findIndex((item) => item.id === id);
  if (idx < 0) return;
  const [removed] = stack.splice(idx, 1);
  if (removed?.timer !== undefined) clearTimeout(removed.timer);
  const host = typeof document !== "undefined" ? document.getElementById("workbench-toast") : null;
  if (host) renderStack(host);
}

function scheduleToastTimer(item: ToastEntry): void {
  if (item.timer !== undefined) clearTimeout(item.timer);
  item.timer = setTimeout(() => {
    if (typeof document === "undefined") return;
    const host = document.getElementById("workbench-toast");
    if (hovered || host?.contains(document.activeElement)) {
      scheduleToastTimer(item);
      return;
    }
    removeToast(item.id);
  }, item.durationMs);
}

function renderStack(host: HTMLElement): void {
  cancelShowRaf();
  host.replaceChildren();
  if (!stack.length) {
    host.className = "workbench-toast osd-toast-stack";
    host.removeAttribute("data-count");
    delete host.dataset.show;
    host.hidden = true;
    return;
  }
  const hasError = stack.some((item) => item.error);
  host.className = hasError ? "workbench-toast osd-toast-stack error" : "workbench-toast osd-toast-stack";
  host.setAttribute("role", hasError ? "alert" : "status");
  host.setAttribute("aria-atomic", "true");
  host.dataset.count = String(stack.length);
  delete host.dataset.show;

  stack.forEach((entry, idx) => {
    const card = document.createElement("div");
    card.className = entry.error ? "osd-toast-card error" : "osd-toast-card";
    card.dataset.toastIdx = String(idx);
    if (typeof card.style?.setProperty === "function") {
      card.style.setProperty("--osd-toast-idx", String(idx));
      card.style.setProperty("--osd-toast-ms", `${entry.durationMs}ms`);
    }

    const text = document.createElement("span");
    text.className = "osd-toast-msg";
    text.textContent = entry.message;
    card.appendChild(text);

    if (entry.action) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "osd-toast-action";
      button.textContent = entry.action.label;
      button.onclick = () => {
        entry.action!.run();
        removeToast(entry.id);
      };
      card.appendChild(button);
    }

    const close = document.createElement("button");
    close.type = "button";
    close.className = "osd-toast-close";
    close.textContent = "×";
    close.setAttribute("aria-label", "关闭提示 / Dismiss");
    close.onclick = () => removeToast(entry.id);
    card.appendChild(close);

    const progress = document.createElement("span");
    progress.className = "workbench-toast-progress";
    progress.setAttribute("aria-hidden", "true");
    card.appendChild(progress);
    host.appendChild(card);
  });

  host.hidden = false;
  if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
    showRaf = window.requestAnimationFrame(() => {
      showRaf = null;
      if (typeof document === "undefined") return;
      if (!host.hidden) host.dataset.show = "true";
    });
  }
}

export function showToast(message: string, error = false, action?: ToastAction): void {
  if (
    typeof document === "undefined" ||
    !message.trim() ||
    typeof document.createElement !== "function" ||
    typeof document.getElementById !== "function" ||
    !document.body
  ) {
    return;
  }
  let host = document.getElementById("workbench-toast");
  if (!host) {
    // Host removed (e.g. between test runs): discard stale in-memory timers/entries.
    clearTimers(stack);
    stack = [];
    hovered = false;
    host = document.createElement("div");
    host.id = "workbench-toast";
    host.onmouseenter = () => {
      hovered = true;
    };
    host.onmouseleave = () => {
      hovered = false;
    };
    document.body.appendChild(host);
  }
  const now = Date.now();
  if (stack.some((item) => item.message === message && now - item.at < 1500)) return;
  const durationMs = error ? 10000 : 5000;
  const entry: ToastEntry = { id: nextId++, message, error, action, at: now, durationMs };
  stack.unshift(entry);
  if (stack.length > MAX_STACK) {
    const trimmed = stack.splice(MAX_STACK);
    clearTimers(trimmed);
  }
  scheduleToastTimer(entry);
  renderStack(host);
}

/** Test seam: dismiss all stacked toasts cleanly. */
export function clearToasts(): void {
  cancelShowRaf();
  clearTimers(stack);
  stack = [];
  hovered = false;
  const host = typeof document !== "undefined" ? document.getElementById("workbench-toast") : null;
  if (host) renderStack(host);
}
