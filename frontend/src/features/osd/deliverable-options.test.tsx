// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { resetStoreFields } from "../../stores/signal-field";
import { osdOverlay, WorkbenchOverlays } from "./WorkbenchOverlays";

vi.mock("../customize", () => ({ openCustomize: vi.fn(async () => undefined) }));

let root: HTMLElement;

beforeEach(() => {
  root = document.createElement("div");
  document.body.append(root);
  resetStoreFields();
});

afterEach(async () => {
  osdOverlay.value = null;
  await act(() => render(null, root));
  root.remove();
  vi.unstubAllGlobals();
});

it("sends the sections the user left ticked", async () => {
  const bodies: Record<string, unknown>[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_url: unknown, init?: RequestInit) => {
      if (init?.body) bodies.push(JSON.parse(String(init.body)));
      return Response.json({ ok: true, warnings: [], file_count: 1 });
    }),
  );
  await act(() => render(<WorkbenchOverlays />, root));
  await act(() => {
    osdOverlay.value = "deliverable";
  });
  const box = (name: string) => {
    const input = document.querySelector<HTMLInputElement>(`input[name="${name}"]`);
    if (!input) throw new Error(`missing ${name}`);
    return input;
  };
  // The dialog is loaded on demand.
  await vi.waitFor(() => box("includeMethods"));
  await act(() => {
    box("includeMethods").checked = false;
    box("includeMethods").dispatchEvent(new Event("change", { bubbles: true }));
  });
  await act(() => {
    box("includeMethods").form?.dispatchEvent(
      new Event("submit", { bubbles: true, cancelable: true }),
    );
  });
  await vi.waitFor(() => expect(bodies).toHaveLength(1));
  expect(bodies[0]).toMatchObject({
    include_figures: true,
    include_tables: true,
    include_methods: false,
  });
});
