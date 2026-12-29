// @vitest-environment jsdom
import { render, type ComponentChildren } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ResearchToolkitModal } from "./ResearchToolkitModal";
import { Dialog } from "./ui";

let host: HTMLElement;
const show = HTMLDialogElement.prototype.showModal;
const hide = HTMLDialogElement.prototype.close;

beforeEach(() => {
  HTMLDialogElement.prototype.showModal = function () { this.setAttribute("open", ""); };
  HTMLDialogElement.prototype.close = function () { this.removeAttribute("open"); };
  host = document.createElement("div");
  document.body.append(host);
});

afterEach(async () => {
  await act(() => { render(null, host); });
  host.remove();
  HTMLDialogElement.prototype.showModal = show;
  HTMLDialogElement.prototype.close = hide;
  vi.restoreAllMocks();
});

const mount = (node: ComponentChildren) => act(() => { render(node, host); });
const dialog = () => host.querySelector("dialog")!;

async function type(control: HTMLInputElement | HTMLTextAreaElement, value: string) {
  await act(() => {
    control.value = value;
    control.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function escape() {
  await act(() => { dialog().dispatchEvent(new Event("cancel", { cancelable: true })); });
}

describe.each([
  [
    "toolkit",
    (close: () => void) => (
      <ResearchToolkitModal open initialTab="bib_audit" lang="en" onClose={close} request={vi.fn()} />
    ),
  ],
  ["dialog", (close: () => void) => <Dialog title="t" close={close}><textarea /></Dialog>],
])("closing the %s", (_name, view) => {
  it("needs no question while nothing was typed", async () => {
    const close = vi.fn();
    const ask = vi.spyOn(window, "confirm");
    await mount(view(close));
    expect(dialog().getAttribute("closedby")).toBe("any");
    await escape();
    expect(close).toHaveBeenCalledTimes(1);
    expect(ask).not.toHaveBeenCalled();
  });

  it("keeps pasted text from a stray Escape or backdrop click", async () => {
    const close = vi.fn();
    const ask = vi.spyOn(window, "confirm").mockReturnValue(false);
    await mount(view(close));
    const box = host.querySelector("textarea")!;
    await type(box, "@article{smith2024, title={A long manuscript}}");
    // "closerequest" is the browser's word for: Escape yes, backdrop no.
    expect(dialog().getAttribute("closedby")).toBe("closerequest");
    await act(() => { dialog().dispatchEvent(new MouseEvent("click", { bubbles: true })); });
    await escape();
    expect(ask).toHaveBeenCalledTimes(1);
    expect(close).not.toHaveBeenCalled();
    expect(host.querySelector("textarea")!.value).toContain("A long manuscript");

    ask.mockReturnValue(true);
    await escape();
    expect(close).toHaveBeenCalledTimes(1);
  });

  it("closes at once by its button, and again freely once the text is removed", async () => {
    const close = vi.fn();
    const ask = vi.spyOn(window, "confirm").mockReturnValue(false);
    await mount(view(close));
    const box = host.querySelector("textarea")!;
    await type(box, "text");
    await act(() => { host.querySelector<HTMLButtonElement>(".osd-dialog-head button")!.click(); });
    expect(close).toHaveBeenCalledTimes(1);
    await type(box, "  ");
    expect(dialog().getAttribute("closedby")).toBe("any");
    await escape();
    expect(close).toHaveBeenCalledTimes(2);
    expect(ask).not.toHaveBeenCalled();
  });
});

it("text typed in one toolkit tab still counts after switching to another", async () => {
  const close = vi.fn();
  const ask = vi.spyOn(window, "confirm").mockReturnValue(false);
  await mount(
    <ResearchToolkitModal open initialTab="bib_audit" lang="en" onClose={close} request={vi.fn()} />,
  );
  await type(host.querySelector("textarea")!, "@article{x}");
  await act(() => { host.querySelector<HTMLButtonElement>('[role="tab"]')!.click(); });
  await escape();
  expect(ask).toHaveBeenCalledTimes(1);
  expect(close).not.toHaveBeenCalled();
});

it("a tick box or a search filter is not worth a question", async () => {
  const close = vi.fn();
  await mount(
    <Dialog title="t" close={close}><input type="checkbox" /><input type="search" /></Dialog>,
  );
  await type(host.querySelector<HTMLInputElement>('[type="search"]')!, "p53");
  await type(host.querySelector<HTMLInputElement>('[type="checkbox"]')!, "on");
  await escape();
  expect(close).toHaveBeenCalledTimes(1);
});
