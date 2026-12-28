import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

/**
 * Blink builds one invalidation set per `:has()`. When the element a rule
 * styles has no class, id, attribute or tag to look for (`:has(...) > *`,
 * `:has(...) > :first-child`), that set means "restyle everything", and it is
 * applied on every node inserted below any `:has()` anchor -- each streamed
 * token, each Notebook output line. Ask such a question of the styled element
 * itself instead: `> :first-child:has(...)`.
 */

function cssFiles(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    return entry.isDirectory() ? cssFiles(path) : path.endsWith(".css") ? [path] : [];
  });
}

/** Split on `sep` characters that sit outside brackets. */
function splitTop(text: string, sep: RegExp): string[] {
  const parts = [""];
  let depth = 0;
  for (const ch of text) {
    if (ch === "(" || ch === "[") depth += 1;
    if (ch === ")" || ch === "]") depth -= 1;
    if (depth === 0 && sep.test(ch)) parts.push("");
    else parts[parts.length - 1] += ch;
  }
  return parts.map((part) => part.trim()).filter(Boolean);
}

function universalSubjectAfterHas(css: string): string[] {
  const bare = css.replace(/\/\*[\s\S]*?\*\//g, "");
  const found: string[] = [];
  for (const [, prelude] of bare.matchAll(/([^{};]+)\{/g)) {
    if (!prelude || prelude.trim().startsWith("@")) continue;
    for (const selector of splitTop(prelude, /,/)) {
      const compounds = splitTop(selector, /[\s>+~]/);
      const subject = compounds.pop() || "";
      if (!compounds.some((compound) => compound.includes(":has("))) continue;
      // What is left once the functional pseudos (and their arguments) are gone.
      const own = subject.replace(/:[\w-]+\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)/g, "");
      if (!/[.#[]|^[a-z]/i.test(own)) found.push(selector.replace(/\s+/g, " "));
    }
  }
  return found;
}

describe("selectors that restyle the whole page", () => {
  it("recognises a universal subject after :has()", () => {
    expect(universalSubjectAfterHas("#a:has(.b:not([c])) > :first-child { x: y }")).toHaveLength(1);
    expect(universalSubjectAfterHas("@media (x) { .p, #a:has(.b) * { x: y } }")).toEqual(["#a:has(.b) *"]);
    expect(universalSubjectAfterHas("#a:has(.b) > .c:first-child, #a:has(.b) > li { x: y }")).toEqual([]);
    expect(universalSubjectAfterHas("#a > :first-child:has(.b, ~ .b) { x: y }")).toEqual([]);
    expect(universalSubjectAfterHas("#a:has(.b) { x: y }")).toEqual([]);
  });

  it("has none in the app's stylesheets", () => {
    const files = cssFiles("src");
    expect(files.length).toBeGreaterThan(5);
    expect(files.flatMap((file) => universalSubjectAfterHas(readFileSync(file, "utf8")))).toEqual([]);
  });

  it("keeps the compact reading bar's first-child gap for the shell itself, inside, and after", () => {
    const css = readFileSync("src/styles/osd.css", "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    const rule = /(#messages > \.osd-reading-shell[^{]*)\{\s*margin-top: 16px;\s*\}/.exec(css)?.[1] || "";
    const shell = '.osd-reading-shell[data-nav-mode="compact"]:not([data-nav-suppressed="true"])';
    expect(splitTop(rule, /,/).map((s) => s.replace(/\s+/g, " "))).toEqual([
      `#messages > ${shell}:first-child`,
      `#messages > :first-child:has( ${shell}, ~ ${shell}, ~ * ${shell} )`,
    ]);
  });

  it("keeps the section gap out of the transcript and the Notebook only", () => {
    const css = readFileSync("src/styles/osd.css", "utf8");
    expect(css).toContain(
      ".osd-section + :not(.osd-section):where(:not(#messages *, #dock-notebook *)) { margin-top: 8px; }",
    );
  });
});
