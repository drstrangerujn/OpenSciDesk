/**
 * ID-backed Notebook execution links for rendered code blocks.
 *
 * Only links a code block to a Notebook execution/result when the code block
 * carries an explicit cell identifier (`cell_id` / `producing_cell_id`) AND
 * that exact ID resolves to a recorded Notebook cell in the active session.
 * Plain example code without a verified ID stays plain code (language + copy).
 */

import { effect } from "@preact/signals";
import { LANG } from "../../i18n/runtime";
import { cells, kernelFilter, liveCells } from "../../stores/notebook";
import { _openGen, currentId } from "../../stores/session";
import { provMode } from "../../stores/ui";
import { completeNotebookMount } from "../notebook/mount";
import type { NotebookCell } from "../notebook/types";

const SAFE_CELL_ID = /^[A-Za-z0-9._:-]{1,128}$/;
const FENCE_CELL_ID_ATTR = /(?:^|\s)(?:producing_cell_id|cell_id)=([A-Za-z0-9._:-]{1,128})(?=\s|$)/;

export type ResolvedNotebookCell = {
  id: string;
  cellIndex: number | null;
  status: string;
  outputCount: number;
  hasError: boolean;
};

/** Parse an explicit `cell_id=<id>` or `producing_cell_id=<id>` token from a fence info string. */
export function parseFenceCellId(info: string | null | undefined): string | null {
  if (!info) return null;
  const match = FENCE_CELL_ID_ATTR.exec(String(info));
  const id = match?.[1] || "";
  return id && SAFE_CELL_ID.test(id) ? id : null;
}

function allSessionCells(): NotebookCell[] {
  const saved = Array.isArray(cells.value) ? (cells.value as NotebookCell[]) : [];
  const live = Array.isArray(liveCells.value) ? (liveCells.value as NotebookCell[]) : [];
  return [...saved, ...live].flatMap((cell) => [cell, ...(cell._revisions || [])]);
}

function countCellOutputs(cell: NotebookCell): number {
  let count = 0;
  if (typeof cell.stdout === "string" && cell.stdout.trim()) count += 1;
  if (typeof cell.stderr === "string" && cell.stderr.trim()) count += 1;
  if (Array.isArray(cell.figures)) count += cell.figures.length;
  if (Array.isArray(cell.output_artifacts)) count += cell.output_artifacts.length;
  return count;
}

/**
 * Resolve an explicit cell ID against the current session's recorded Notebook cells.
 * Returns `null` if no session is active, the ID is malformed, or no cell carries that exact ID.
 */
export function resolveNotebookCell(cellId: string | null | undefined): ResolvedNotebookCell | null {
  const id = typeof cellId === "string" ? cellId.trim() : "";
  if (!id || !SAFE_CELL_ID.test(id)) return null;
  if (!currentId.value) return null;
  const match = allSessionCells().find(
    (cell) => String(cell.producing_cell_id || "") === id || String(cell.cell_id || "") === id,
  );
  if (!match) return null;
  const cellIndex = typeof match.cell_index === "number" && Number.isFinite(match.cell_index) ? match.cell_index : null;
  const status = String(match.status || (match.live ? "running" : "ok"));
  const hasError = !!match.error || status === "error" || status === "failed";
  return {
    id,
    cellIndex,
    status,
    outputCount: countCellOutputs(match),
    hasError,
  };
}

export function formatCellLinkLabel(info: ResolvedNotebookCell): string {
  const zh = LANG === "zh";
  const slot = info.cellIndex != null ? ` #${info.cellIndex}` : "";
  if (info.hasError) {
    return zh ? `查看报错 · Cell${slot}` : `View error · Cell${slot}`;
  }
  if (info.outputCount > 0) {
    return zh ? `查看结果 · Cell${slot}` : `View result · Cell${slot}`;
  }
  return zh ? `查看执行 · Cell${slot}` : `View execution · Cell${slot}`;
}

export function formatCellLinkTitle(info: ResolvedNotebookCell): string {
  const zh = LANG === "zh";
  const slot = info.cellIndex != null ? ` #${info.cellIndex}` : "";
  return zh
    ? `跳转到 Notebook 实际执行单元 Cell${slot}（${info.id}）`
    : `Jump to executed Notebook Cell${slot} (${info.id})`;
}

function prefersReducedMotion(): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return false;
  try {
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  } catch {
    return false;
  }
}

/**
 * Jump to a verified Notebook execution cell in the right dock.
 * Re-validates the ID against the live session store before navigating.
 */
export function openNotebookCell(cellId: string): boolean {
  const resolved = resolveNotebookCell(cellId);
  if (!resolved) return false;
  const navigation = _openGen.value;
  provMode.value = false;
  kernelFilter.value = null;

  const host = globalThis as unknown as {
    setActiveTab?: (tab: string) => void;
    renderNotebook?: () => void;
  };
  if (typeof host.setActiveTab === "function") host.setActiveTab("notebook");
  if (typeof host.renderNotebook === "function") host.renderNotebook();
  completeNotebookMount();

  const focusCell = (): void => {
    if (navigation !== _openGen.value || !resolveNotebookCell(resolved.id)) return;
    if (typeof document === "undefined") return;
    const root = document.getElementById("dock-notebook");
    if (!root || typeof root.querySelectorAll !== "function") return;
    const node = Array.from(root.querySelectorAll<HTMLElement>(".notebook-cell[data-producing-cell]")).find(
      (cell) => cell.getAttribute("data-producing-cell") === resolved.id,
    );
    if (!node) return;
    let parent = node.parentElement;
    while (parent && parent !== root) {
      if (parent.tagName === "DETAILS") (parent as HTMLDetailsElement).open = true;
      parent = parent.parentElement;
    }
    node.scrollIntoView?.({
      behavior: prefersReducedMotion() ? "auto" : "smooth",
      block: "center",
    });
    node.classList.add("flash");
    setTimeout(() => node.classList.remove("flash"), 1600);
  };

  if (typeof requestAnimationFrame === "function") requestAnimationFrame(focusCell);
  else focusCell();
  return true;
}

/**
 * Reconcile `.codeblock[data-cell-id]` buttons against the active session's Notebook cells.
 * Adds the link button ONLY when the ID matches a real recorded cell; removes it if unbacked.
 * Plain code blocks (without `data-cell-id`) are never touched.
 */
export function syncCodeBlockCellLinks(root: ParentNode | null | undefined = typeof document !== "undefined" ? document : null): void {
  if (!root || typeof root.querySelectorAll !== "function") return;
  const blocks = Array.from(root.querySelectorAll<HTMLElement>(".codeblock[data-cell-id]"));
  for (const block of blocks) {
    const cellId = block.getAttribute("data-cell-id");
    const resolved = resolveNotebookCell(cellId);
    const head = block.querySelector<HTMLElement>(".cb-head");
    if (!head) continue;
    let actions = head.querySelector<HTMLElement>(".cb-actions");
    const existing = head.querySelector<HTMLButtonElement>(".cb-exec-link");

    if (!resolved) {
      existing?.remove();
      continue;
    }

    if (!actions) {
      actions = document.createElement("div");
      actions.className = "cb-actions";
      const copyBtn = head.querySelector(".cb-copy");
      if (copyBtn) {
        head.insertBefore(actions, copyBtn);
        actions.appendChild(copyBtn);
      } else {
        head.appendChild(actions);
      }
    }

    const btn = existing ?? document.createElement("button");
    btn.type = "button";
    btn.className = "cb-exec-link" + (resolved.hasError ? " is-error" : "");
    btn.setAttribute("data-notebook-cell-id", resolved.id);
    btn.textContent = formatCellLinkLabel(resolved);
    btn.title = formatCellLinkTitle(resolved);
    if (!existing) {
      actions.insertBefore(btn, actions.firstChild);
    }
  }
}

let syncInstalled = false;
let syncDispose: (() => void) | null = null;

/** Subscribe once so async `loadExecutionLog` updates hydrate ID-backed code blocks cleanly. */
export function installCodeBlockCellSync(): void {
  if (syncInstalled || typeof document === "undefined") return;
  syncInstalled = true;
  syncDispose = effect(() => {
    void currentId.value;
    void cells.value;
    void liveCells.value;
    syncCodeBlockCellLinks(document);
  });
}

/** Test seam: tear down the reactive sync subscription. */
export function resetCodeBlockCellSync(): void {
  syncDispose?.();
  syncDispose = null;
  syncInstalled = false;
}
