// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { asString } from "./payload";
import {
  requireOk,
  type ToolkitAction,
  type ToolkitRequest,
  useToolkitAction,
} from "./useToolkitAction";

let host: HTMLElement;
let action: ToolkitAction<string>;

beforeEach(() => {
  host = document.createElement("div");
});

afterEach(() => act(() => render(null, host)));

function Probe({ request, input }: { request: ToolkitRequest; input: string }) {
  action = useToolkitAction(request, "/probe", [input], (payload) =>
    asString(requireOk(payload).answer),
  );
  return null;
}

const show = (request: ToolkitRequest, input: string) =>
  act(() => render(<Probe request={request} input={input} />, host));

describe("useToolkitAction", () => {
  it("posts the body, is busy meanwhile, then holds the answer", async () => {
    let settle!: (payload: Record<string, unknown>) => void;
    const request = vi.fn<ToolkitRequest>(() => new Promise((resolve) => (settle = resolve)));
    await show(request, "a");
    await act(() => void action.run({ x: 1 }));
    expect(request).toHaveBeenCalledWith("/probe", { x: 1 }, "POST");
    expect(action).toMatchObject({ busy: true, result: null });
    await act(async () => settle({ ok: true, answer: "42" }));
    expect(action).toMatchObject({ busy: false, result: "42", outdated: false, error: null });
  });

  it("marks an answer that arrives after an edit as outdated, and restores it on undo", async () => {
    let settle!: (payload: Record<string, unknown>) => void;
    const request: ToolkitRequest = () => new Promise((resolve) => (settle = resolve));
    await show(request, "a");
    await act(() => void action.run({}));
    await show(request, "b");
    await act(async () => settle({ answer: "for a" }));
    expect(action).toMatchObject({ result: null, outdated: true });
    await show(request, "a");
    expect(action).toMatchObject({ result: "for a", outdated: false });
  });

  it("drops the old answer and reports a refused or failed request", async () => {
    const request = vi
      .fn<ToolkitRequest>()
      .mockResolvedValueOnce({ answer: "old" })
      .mockResolvedValueOnce({ ok: false, error: "refused" })
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce({ answer: "new" });
    await show(request, "a");
    await act(() => action.run({}));
    expect(action.result).toBe("old");
    await act(() => action.run({}));
    expect(action).toMatchObject({ result: null, busy: false, error: "refused" });
    await act(() => action.run({}));
    expect(action.error).toBe("offline");
    await act(() => action.run({}));
    expect(action).toMatchObject({ result: "new", error: null });
    await act(() => action.clear());
    expect(action.result).toBeNull();
  });
});
