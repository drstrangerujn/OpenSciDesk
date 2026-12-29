// @vitest-environment jsdom
/** A failed cell of the user's own reaches the banner that explains errors. */
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { currentId } from "../../stores/session";
import { pendingReplIdentity } from "../../stores/notebook";
import { resetStoreFields } from "../../stores/signal-field";
import { errorSummary, explainCellError } from "../notebook/friendly-error";
import { registerNotebookHandlers } from "../notebook/install";
import { onEvent, resetWsHandlers } from "../ws/registry";
import { WorkbenchOverlays } from "./WorkbenchOverlays";

const traceback = (last: string) =>
  `Traceback (most recent call last):\n  File "<cell>", line 401, in <module>\n    import scanpy\n${last}`;
const failed = {
  type: "notebook_cell_finished",
  origin: "user",
  status: "error",
  error: traceback("ModuleNotFoundError: No module named 'scanpy'"),
};

let root: HTMLElement;
let code = "missing_python_module";
let asked: string[] = [];

beforeEach(async () => {
  root = document.createElement("div");
  document.body.append(root);
  resetStoreFields();
  code = "missing_python_module";
  asked = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (!String(url).includes("/doctor/translate-error")) return Response.json({});
      asked.push(JSON.parse(String(init?.body)).error);
      if (code === "down") return Response.json({ error: "down" }, { status: 500 });
      return Response.json({ ok: true, code, title_en: "Explained", title_zh: "Explained", actions: [] });
    }),
  );
  currentId.value = "session-1";
  pendingReplIdentity.value = { frame_id: "session-1", execution_id: "repl-1" };
  await act(() => render(<WorkbenchOverlays />, root));
});

afterEach(async () => {
  await act(() => render(null, root));
  root.remove();
  vi.unstubAllGlobals();
});

const banner = () => root.querySelector(".osd-error-banner");
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 30))));

describe("a failed Notebook cell", () => {
  it("is explained when the user ran it in this window", async () => {
    resetWsHandlers();
    registerNotebookHandlers();
    await act(() => onEvent({ ...failed, root_frame_id: "session-1", producing_cell_id: "cell-1" }));
    resetWsHandlers();
    await vi.waitFor(() => expect(banner()?.textContent).toContain("Explained"));
    expect(asked).toEqual(["ModuleNotFoundError: No module named 'scanpy'"]);
  });

  it.each([
    ["an agent's cell", { ...failed, origin: "agent" }],
    ["an interrupted cell", { ...failed, status: "interrupted" }],
  ])("is left alone: %s", async (_name, event) => {
    await act(() => explainCellError(event));
    await settle();
    expect(asked).toEqual([]);
  });

  it("is left alone when it was replayed or run by somebody else", async () => {
    pendingReplIdentity.value = null;
    await act(() => explainCellError(failed));
    await settle();
    expect(asked).toEqual([]);
  });

  it.each(["unknown", "down"])("is not repeated when there is nothing to add: %s", async (answer) => {
    code = answer;
    await act(() => explainCellError(failed));
    await vi.waitFor(() => expect(asked).toHaveLength(1));
    await settle();
    expect(banner()).toBeNull();
  });
});

it("the summary leaves out the stack, whose line numbers look like status codes", () => {
  expect(errorSummary(traceback("KeyError: 'dose'"))).toBe("KeyError: 'dose'");
  expect(errorSummary(traceback("pkg.errors.LoadError: no file\nTry again.\n"))).toBe(
    "pkg.errors.LoadError: no file\nTry again.",
  );
  const r = "Error in library(limma) : there is no package called 'limma'";
  expect(errorSummary(r)).toBe(r);
});
