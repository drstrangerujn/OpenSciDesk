// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLang } from "../../i18n/runtime";
import { cells, liveCells } from "../../stores/notebook";
import { currentId } from "../../stores/session";
import { resetStoreFields } from "../../stores/signal-field";
import { bindCodeCopy, resetCodeCopyBinding } from "./copy";
import {
  openNotebookCell,
  parseFenceCellId,
  resolveNotebookCell,
  syncCodeBlockCellLinks,
} from "./code-cell";
import { mdCodeBlock, renderMd } from "./render";

beforeEach(async () => {
  await setLang("zh");
  resetStoreFields();
  resetCodeCopyBinding();
  document.body.innerHTML = "";
});

afterEach(() => {
  resetStoreFields();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

describe("Code Block language/copy and ID-backed notebook execution link", () => {
  it("retains plain example code as plain code without execution links even when source matches a notebook cell", () => {
    currentId.value = "frame-1";
    cells.value = [
      {
        producing_cell_id: "cell-42",
        cell_index: 3,
        language: "python",
        source: "import numpy as np\nprint(np.mean([1, 2, 3]))",
        status: "ok",
        stdout: "2.0\n",
      },
    ];

    const md = "```python\nimport numpy as np\nprint(np.mean([1, 2, 3]))\n```";
    const html = renderMd(md);
    const root = document.createElement("div");
    root.innerHTML = html;

    expect(root.querySelector(".cb-lang")?.textContent).toBe("python");
    expect(root.querySelector(".cb-copy")).toBeTruthy();
    expect(root.querySelector(".cb-exec-link")).toBeNull();
    expect(root.querySelector(".codeblock")?.hasAttribute("data-cell-id")).toBe(false);
  });

  it("does not emit an execution link when cell_id does not resolve to an actual session notebook cell", () => {
    currentId.value = "frame-1";
    cells.value = [{ producing_cell_id: "cell-real", cell_index: 1, source: "x = 1", status: "ok" }];

    const html = renderMd("```python cell_id=cell-missing\nx = 1\n```");
    const root = document.createElement("div");
    root.innerHTML = html;

    expect(root.querySelector(".codeblock")?.getAttribute("data-cell-id")).toBe("cell-missing");
    expect(root.querySelector(".cb-exec-link")).toBeNull();
    expect(resolveNotebookCell("cell-missing")).toBeNull();
  });

  it("links to the actual notebook cell ONLY when backed by an explicit verified ID, hydrates async, and jumps on click", () => {
    currentId.value = "frame-1";
    expect(parseFenceCellId("cell_id=cell-99")).toBe("cell-99");
    expect(parseFenceCellId("producing_cell_id=cell_abc-1")).toBe("cell_abc-1");
    expect(parseFenceCellId("title=example")).toBeNull();

    // Render before execution log arrives -> no link yet
    const root = document.createElement("div");
    root.innerHTML = renderMd("```python producing_cell_id=cell-99\ndf.describe()\n```");
    document.body.appendChild(root);
    expect(root.querySelector(".cb-exec-link")).toBeNull();

    // Execution log arrives -> sync hydrates the verified cell link
    cells.value = [
      {
        producing_cell_id: "cell-99",
        cell_index: 7,
        language: "python",
        source: "df.describe()",
        status: "ok",
        stdout: "count 100",
      },
    ];
    syncCodeBlockCellLinks(root);

    const btn = root.querySelector<HTMLButtonElement>(".cb-exec-link")!;
    expect(btn).toBeTruthy();
    expect(btn.getAttribute("data-notebook-cell-id")).toBe("cell-99");
    expect(btn.textContent).toContain("Cell #7");

    // Clicking the delegated button opens Notebook and focuses the real cell DOM node
    const setActiveTab = vi.fn();
    const renderNotebook = vi.fn();
    vi.stubGlobal("setActiveTab", setActiveTab);
    vi.stubGlobal("renderNotebook", renderNotebook);
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
      cb(0);
      return 1;
    });

    const nbPane = document.createElement("div");
    nbPane.id = "dock-notebook";
    const cellNode = document.createElement("div");
    cellNode.className = "notebook-cell";
    cellNode.setAttribute("data-producing-cell", "cell-99");
    const scrollSpy = vi.fn();
    cellNode.scrollIntoView = scrollSpy;
    nbPane.appendChild(cellNode);
    document.body.appendChild(nbPane);

    bindCodeCopy(document);
    btn.click();

    expect(setActiveTab).toHaveBeenCalledWith("notebook");
    expect(renderNotebook).toHaveBeenCalledTimes(1);
    expect(scrollSpy).toHaveBeenCalledTimes(1);
    expect(cellNode.classList.contains("flash")).toBe(true);

    // Session cleared -> link removed and openNotebookCell refuses
    currentId.value = null;
    syncCodeBlockCellLinks(root);
    expect(root.querySelector(".cb-exec-link")).toBeNull();
    expect(openNotebookCell("cell-99")).toBe(false);
  });

  it("never emits execution links in resource-free notebook preview mode", () => {
    currentId.value = "frame-1";
    liveCells.value = [{ producing_cell_id: "cell-7", cell_index: 2, status: "running" }];
    const html = mdCodeBlock("x = 1", "python", { cellId: "cell-7", resources: "none" });
    expect(html).not.toContain("cb-exec-link");
    expect(html).not.toContain("data-cell-id");
  });
});
