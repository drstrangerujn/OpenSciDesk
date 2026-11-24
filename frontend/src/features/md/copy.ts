/**
 * The Copy button on every rendered code block (`mdCodeBlock`).
 *
 * One delegated click listener, as app.js had (13872-13885): code blocks are
 * produced as HTML strings by `renderMd`, in chat answers, step bodies and
 * anywhere else markdown is shown, so no per-node binding can reach them.
 * The port dropped the listener, and the button did nothing.
 *
 * The label says "Copied" only for a confirmed write (`copyText`). A refused
 * copy says so and selects the code, so Ctrl/Cmd+C is one keystroke away.
 */

import { LANG, t } from "../../i18n/runtime";
import { copyFailedText, copyText } from "../chrome/clipboard";
import { openNotebookCell } from "./code-cell";

/** Feature-local copy: `i18n/en.ts` / `zh.ts` are generated extracts of app.js. */
const FAILED_LABEL: Record<"en" | "zh", string> = { en: "Copy failed", zh: "复制失败" };

const COPIED_MS = 1400;
const FAILED_MS = 4000;

type Closest = { closest?: (selector: string) => Element | null };

const resets = new WeakMap<Element, ReturnType<typeof setTimeout>>();

function selectForManualCopy(node: Element): void {
  try {
    const selection = typeof window !== "undefined" ? window.getSelection() : null;
    if (!selection || typeof document === "undefined" || typeof document.createRange !== "function") return;
    const range = document.createRange();
    range.selectNodeContents(node);
    selection.removeAllRanges();
    selection.addRange(range);
  } catch {
    /* selection is a convenience */
  }
}

const CHECK_ICON_PATH = '<polyline points="20 6 9 17 4 12"/>';
const COPY_ICON_PATHS = '<rect width="14" height="14" x="8" y="8" rx="2" ry="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/>';

/** Copy the code of the block `button` belongs to, and say how it went. */
export async function copyCodeBlock(button: Element): Promise<boolean> {
  const block = button.closest(".codeblock");
  const code = block ? block.querySelector("pre code") : null;
  const ok = await copyText(code ? code.textContent || "" : "");
  const label = button.querySelector(".cb-copy-t");
  const iconSvg = button.querySelector(".ic-svg");
  if (label && !label.getAttribute("data-o")) label.setAttribute("data-o", label.textContent || "");
  const previous = resets.get(button);
  if (previous) clearTimeout(previous);
  button.classList.toggle("copied", ok);
  if (iconSvg) iconSvg.innerHTML = ok ? CHECK_ICON_PATH : COPY_ICON_PATHS;
  if (label) label.textContent = ok ? t("code.copied") : FAILED_LABEL[LANG === "zh" ? "zh" : "en"];
  (button as HTMLElement).title = ok ? t("code.copy.title") : copyFailedText();
  if (!ok && code) selectForManualCopy(code);
  resets.set(
    button,
    setTimeout(
      () => {
        resets.delete(button);
        button.classList.remove("copied");
        if (iconSvg) iconSvg.innerHTML = COPY_ICON_PATHS;
        (button as HTMLElement).title = t("code.copy.title");
        if (label) label.textContent = label.getAttribute("data-o") || t("msgAction.copy");
      },
      ok ? COPIED_MS : FAILED_MS,
    ),
  );
  return ok;
}

let bound = false;

/** Idempotent. `md/index.ts` binds `document` at import; no node is needed yet. */
export function bindCodeCopy(root: Pick<Document, "addEventListener">): void {
  if (bound) return;
  bound = true;
  root.addEventListener("click", (event) => {
    const target = event.target as Closest | null;
    const button = target && typeof target.closest === "function" ? target.closest(".cb-copy") : null;
    if (button) {
      void copyCodeBlock(button);
      return;
    }
    const execLink =
      target && typeof target.closest === "function"
        ? target.closest(".cb-exec-link[data-notebook-cell-id]")
        : null;
    const cellId = execLink?.getAttribute("data-notebook-cell-id");
    if (cellId) {
      openNotebookCell(cellId);
      return;
    }
    const artRef =
      target && typeof target.closest === "function"
        ? target.closest(".osd-art-ref[data-artifact-ref]")
        : null;
    const refId = artRef?.getAttribute("data-artifact-ref");
    if (refId) {
      const opener = (globalThis as { openArtifactRef?: (id: string) => unknown }).openArtifactRef;
      if (typeof opener === "function") void opener(refId);
    }
  });
}

/** Test seam: forget the one-time bind. */
export function resetCodeCopyBinding(): void {
  bound = false;
}
