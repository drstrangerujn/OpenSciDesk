// @vitest-environment jsdom
import { beforeAll, describe, expect, it, vi } from "vitest";
import { renderMd } from "../render";
import { bindRichMarkdown, ensureKatexLoaded, renderMath } from "../rich";
import { mdStableCut } from "../stable-cut";

// KaTeX is a lazy chunk now: preload it once so the synchronous `.katex`
// assertions below keep asserting real rendered markup.
beforeAll(async () => {
  await ensureKatexLoaded();
});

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

describe("on-demand KaTeX (bundle split)", () => {
  it("emits an escaped pending placeholder before the load, then hydrates it", async () => {
    // A fresh module instance has no KaTeX yet; the placeholder path and the
    // hydration swap are observable without touching the loaded singleton.
    vi.resetModules();
    const fresh = await import("../rich");
    const inline = fresh.renderMath("x^2", false);
    expect(inline).toContain('class="osd-math-pending"');
    expect(inline).toContain('data-tex="x^2"');
    expect(inline).toContain('data-display="0"');
    const display = fresh.renderMath("E=mc^2", true);
    expect(display).toContain('data-display="1"');
    // Hostile source stays escaped: it cannot close the span or its attribute.
    const hostile = fresh.renderMath('a"onerror="alert(1) < img', false);
    expect(hostile).toContain("osd-math-pending");
    expect(hostile).not.toContain('onerror="alert(1)');
    expect(hostile).toContain("&lt; img");

    const holder = document.createElement("div");
    holder.innerHTML = hostile + display;
    document.body.appendChild(holder);
    try {
      await fresh.ensureKatexLoaded();
      expect(holder.querySelectorAll(".osd-math-pending")).toHaveLength(0);
      expect(holder.querySelector(".katex-display")).toBeTruthy();
      // A second call resolves from the singleton without re-importing.
      await fresh.ensureKatexLoaded();
      expect(holder.querySelector(".katex")).toBeTruthy();
    } finally {
      holder.remove();
    }
  });

  it("re-renders formulas from the bounded cache with display and inline keys apart", () => {
    const inline = renderMath("a_1", false);
    expect(inline).toContain("katex");
    expect(renderMath("a_1", false)).toBe(inline);
    expect(renderMath("a_1", true)).not.toBe(inline);
    // Push well past the 256-entry bound: the oldest entries evict, and a
    // re-render still produces the same markup.
    for (let i = 0; i < 600; i++) void renderMath(`a_{${i}}`, false);
    expect(renderMath("a_1", false)).toBe(inline);
  });
});
