import { describe, expect, it } from "vitest";
import { parseNotebook } from "./notebook";

function outputText(output: Record<string, unknown>): string {
  const parsed = parseNotebook(
    JSON.stringify({
      nbformat: 4,
      nbformat_minor: 5,
      metadata: {},
      cells: [{ cell_type: "code", source: "x", metadata: {}, execution_count: 1, outputs: [output] }],
    }),
  );
  if (!parsed.ok) throw new Error(parsed.reason);
  const shown = parsed.notebook.cells[0]?.outputs[0];
  if (shown?.kind !== "text") throw new Error("not a text output");
  return shown.text;
}

describe("text saved by Jupyter", () => {
  it("keeps the lines of a traceback apart and drops its colours", () => {
    // As IPython writes it: one string per block, no line end after it.
    const traceback = [
      "\u001b[31m-----------\u001b[39m",
      "\u001b[31mZeroDivisionError\u001b[39m      Traceback (most recent call last)",
      "\u001b[36mCell\u001b[39m\u001b[36m \u001b[39m\u001b[32mIn[1]\u001b[39m\n----> \u001b[39m1\u001b[39m 1/0",
      "\u001b[31mZeroDivisionError\u001b[39m: division by zero",
    ];
    expect(
      outputText({ output_type: "error", ename: "ZeroDivisionError", evalue: "division by zero", traceback }),
    ).toBe(
      [
        "ZeroDivisionError: division by zero",
        "-----------",
        "ZeroDivisionError      Traceback (most recent call last)",
        "Cell In[1]",
        "----> 1 1/0",
        "ZeroDivisionError: division by zero",
      ].join("\n"),
    );
  });

  it("does not double the lines of a traceback whose items end with one", () => {
    const traceback = ["Traceback (most recent call last):\n", '  File "a.py", line 1\n', "KeyError: 'x'"];
    expect(outputText({ output_type: "error", ename: "KeyError", evalue: "'x'", traceback })).toBe(
      "KeyError: 'x'\nTraceback (most recent call last):\n  File \"a.py\", line 1\nKeyError: 'x'",
    );
  });

  it("drops colours from printed text and results, and nothing else", () => {
    expect(outputText({ output_type: "stream", name: "stdout", text: ["\u001b[1mp\u001b[0m = 0.03\n", "[1, 2]\n"] })).toBe(
      "p = 0.03\n[1, 2]\n",
    );
    expect(
      outputText({ output_type: "execute_result", execution_count: 1, metadata: {}, data: { "text/plain": "\u001b[32mok\u001b[0m [0m" } }),
    ).toBe("ok [0m");
  });
});
