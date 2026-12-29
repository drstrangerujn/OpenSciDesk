import { describe, expect, it } from "vitest";

import { mdInline, renderMd } from "./render";

const href = (html: string) => /href="([^"]*)"/.exec(html)?.[1];

describe("links", () => {
  it("keeps a DOI with parentheses whole", () => {
    const doi = "https://doi.org/10.1016/S0140-6736(20)30183-5";
    const html = mdInline(`See [Lancet](${doi}) for (more).`);
    expect(href(html)).toBe(doi);
    expect(html.replace(/<[^>]*>/g, "")).toBe("See Lancet for (more).");
    expect(mdInline(`[Lancet](${doi})`, { resources: "none" })).toBe(`Lancet (${doi})`);
    expect(mdInline(`(see [a](https://x.org/b))`)).toContain('href="https://x.org/b"');
  });

  it("applies no emphasis to an address", () => {
    expect(href(mdInline("[p](https://x.org/_raw_/a*b*/c~~d~~)"))).toBe("https://x.org/_raw_/a*b*/c~~d~~");
    expect(mdInline("![p](https://x.org/_raw_/a.png)")).toContain('src="https://x.org/_raw_/a.png"');
  });

  it("does not pair an underscore of the text with the one in _blank", () => {
    const html = mdInline("[docs](https://x.org) describe the coef_ attribute");
    expect(html).toContain('target="_blank"');
    expect(html).toContain("describe the coef_ attribute");
    expect(html).not.toContain("<em>");
  });

  it("still formats the text of a link and around it", () => {
    const html = mdInline("**[p53](https://x.org/a)**, [*in vivo*](/b) and `x_`");
    expect(html).toBe(
      '<strong><a href="https://x.org/a" target="_blank" rel="noopener">p53</a></strong>, ' +
        '<a href="/b" target="_blank" rel="noopener"><em>in vivo</em></a> and <code>x_</code>',
    );
  });

  it("lets nothing out of an attribute", () => {
    for (const source of [
      '[a](https://x.org/"onmouseover=alert(1))',
      '![`"><script>`](https://x.org/a.png)',
      "[a](https://x.org/`<img src=x onerror=alert(1)>`)",
      "[a](javascript:alert(1))",
    ]) {
      const html = mdInline(source);
      expect(html).not.toMatch(/<script|<img src=x|href="javascript/);
      expect(html).not.toMatch(/"\s*onmouseover/);
    }
  });
});

describe("tables", () => {
  it("reads an escaped bar as part of the cell", () => {
    const html = renderMd("| rule | genes |\n|---|---|\n| \\|log2FC\\| > 1 | 12 |\n| `a\\|b` | 3 |");
    expect(html).toContain("<td>|log2FC| &gt; 1</td><td>12</td>");
    expect(html).toContain("<td><code>a|b</code></td><td>3</td>");
  });
});

describe("numbered lists", () => {
  it("goes on counting after a code block", () => {
    const html = renderMd("1. Align\n\n```sh\nbwa mem\n```\n\n2. Sort\n3. Index");
    expect(html.startsWith("<ol><li>Align</li></ol>")).toBe(true);
    expect(html).toContain('<ol start="2"><li>Sort</li><li>Index</li></ol>');
  });

  it("adds nothing to a list that starts at one", () => {
    expect(renderMd("1. a\n2. b")).toBe("<ol><li>a</li><li>b</li></ol>");
  });
});
