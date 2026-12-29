import { useRef, useState } from "preact/hooks";
import { LANG } from "../../i18n/runtime";

type Lang = "zh" | "en";
type TextControl = HTMLInputElement | HTMLTextAreaElement;

// A search box is excluded: a filter is quicker to type again than to confirm.
const NOT_TYPED = new Set([
  "checkbox", "radio", "button", "submit", "range", "color", "file", "search",
]);

function isTextControl(target: EventTarget | null): target is TextControl {
  if (target instanceof HTMLTextAreaElement) return true;
  return target instanceof HTMLInputElement && !NOT_TYPED.has(target.type);
}

/**
 * Keeps typed or pasted text from being lost by accident in a `<dialog>`.
 *
 * While the dialog holds text the user entered, a click on the backdrop does
 * nothing and Escape asks first. The close buttons stay as they are: pressing
 * one is deliberate.
 */
export function useCloseGuard(close: () => void, lang?: Lang) {
  const typed = useRef(new Set<TextControl>());
  const [, repaint] = useState(false);
  const isDirty = () =>
    [...typed.current].some((node) => node.isConnected && node.value.trim() !== "");
  return {
    isDirty,
    dialogProps: {
      closedby: isDirty() ? "closerequest" : "any",
      onInput: (event: Event) => {
        if (!isTextControl(event.target)) return;
        typed.current.add(event.target);
        repaint(isDirty());
      },
      onCancel: (event: Event) => {
        event.preventDefault();
        const english = (lang ?? LANG) === "en";
        const question = english ? "Discard what you typed and close?" : "放弃这份草稿？未保存的修改将被删除。";
        if (!isDirty() || window.confirm(question)) close();
      },
    } as Record<string, unknown>,
  };
}
