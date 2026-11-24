// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { renderMd } from "../render";
import { bindRichMarkdown } from "../rich";
import { mdStableCut } from "../stable-cut";

function render(source: string, resources?: "none") {
  const root = document.createElement("div");
  root.innerHTML = renderMd(source, { resources });
  return root;
}

describe("scientific Markdown", () => {
  it("renders display and inline equations while preserving currency, shell variables and code", () => {
    const root = render("USD $100, $48.95 and $5 to $10. $HOME stays. `$h$` and $x^2$.\n$$\nE = mc^2\n$$");
    expect(root.querySelectorAll(".katex")).toHaveLength(2);
    expect(root.querySelector(".katex-display")).toBeTruthy();
    expect(root.querySelector("code")?.textContent).toBe("$h$");
    expect(root.textContent).toContain("USD $100, $48.95 and $5 to $10. $HOME stays.");
  });

  it("keeps trusted-only math commands and diagram markup inert in notebook mode", () => {
    const root = render("$\\href{/external}{click}$ and $\\includegraphics{/image}$\n\n" +
      '```mermaid\nflowchart LR\nA["<script>oops</script>"] --> B{Safe}\n```', "none");
    expect(root.querySelectorAll("a, img, script, foreignObject")).toHaveLength(0);
    expect(root.querySelector(".osd-mermaid-card svg")?.textContent).toContain("<script>oops</script>");
  });

  it("renders a diagram only once the fence closes and falls back on unsupported syntax", () => {
    const prefix = "```mermaid\nsequenceDiagram\nactor U as User\nU->>U: Think\nNote right of U: Local";
    expect(render(prefix).querySelector("svg.osd-diagram")).toBeNull();
    expect(render(prefix + "\n```").querySelector("svg.osd-diagram")?.textContent).toContain("Local");
    const unsupported = render("```mermaid\npie\n```");
    expect(unsupported.querySelector("svg.osd-diagram")).toBeNull();
    expect(unsupported.querySelector("pre")?.textContent).toBe("pie");
  });
});

describe("block settlement and delegated controls", () => {
  it("does not seal across a blank line inside an open display equation", () => {
    const prefix = "Settled preamble. ".repeat(5) + "\n\n";
    const display = "$$\nx = y\n\n" + "z ".repeat(90);
    const open = mdStableCut(prefix + display);
    expect(open.stable).toBe(prefix.length);
    const completed = display + "\n$$\n";
    const next = mdStableCut(prefix + completed + "continuation ".repeat(30), open);
    expect(next.stable).toBe(prefix.length + completed.length);
  });

  it("toggles source for Mermaid cards inserted after binding", () => {
    const root = document.createElement("div");
    bindRichMarkdown(root);
    root.innerHTML = renderMd(["~~~mermaid", "stateDiagram-v2", "[*] --> Waiting", "Waiting --> [*]: Finished", "~~~"].join("\n"));
    const toggle = root.querySelector<HTMLButtonElement>('[data-mermaid-action="toggle"]')!;
    const source = root.querySelector<HTMLElement>(".osd-mermaid-source")!;
    expect(root.querySelector(".osd-diagram")?.textContent).toContain("Finished");
    expect(source.hidden).toBe(true);
    toggle.click();
    expect(source.hidden).toBe(false);
    expect(toggle.getAttribute("aria-pressed")).toBe("true");
    toggle.click();
    expect(source.hidden).toBe(true);
  });
});
