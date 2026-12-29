import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import en from "../../i18n/en";
import zh from "../../i18n/zh";

const ZH_SOURCE = readFileSync("src/i18n/zh.ts", "utf8");
const EN_SOURCE = readFileSync("src/i18n/en.ts", "utf8");
const PLAIN_COPY_SOURCE = readFileSync("src/features/osd/plain-copy.ts", "utf8");
const OSD_CSS = readFileSync("src/styles/osd.css", "utf8");

function symmetricKeyDiff(
  a: Record<string, string>,
  b: Record<string, string>,
): { onlyZh: string[]; onlyEn: string[] } {
  const zhKeys = new Set(Object.keys(a));
  const enKeys = new Set(Object.keys(b));
  return {
    onlyZh: [...zhKeys].filter((key) => !enKeys.has(key)).sort(),
    onlyEn: [...enKeys].filter((key) => !zhKeys.has(key)).sort(),
  };
}

function placeholders(value: string): string[] {
  return [...value.matchAll(/\{(\d+)\}/g)].map((match) => match[1] ?? "").sort();
}

describe("zh/en dictionary parity", () => {
  it("keeps an exact symmetric key set and equal key counts", () => {
    expect(Object.keys(zh).length).toBeGreaterThan(0);
    expect(Object.keys(en).length).toBe(Object.keys(zh).length);
    expect(symmetricKeyDiff(zh, en)).toEqual({ onlyZh: [], onlyEn: [] });
  });

  it("preserves every placeholder across the two locales", () => {
    const mismatches = Object.keys(zh).filter((key) => {
      const zhValue = zh[key] ?? "";
      const enValue = en[key] ?? "";
      return placeholders(zhValue).join(",") !== placeholders(enValue).join(",");
    });
    expect(mismatches).toEqual([]);
  });
});

describe("research UI language", () => {
  it("has no leaked python3 -m openai4s CLI invocations", () => {
    for (const source of [ZH_SOURCE, EN_SOURCE, PLAIN_COPY_SOURCE]) {
      expect(source).not.toMatch(/python3\s+-m\s+openai4s/i);
      expect(source).not.toMatch(/\bopenai4s\s+(serve|doctor|init|start|stop)\b/i);
    }
    expect(zh["annot.save.err404"]).toContain("openscidesk serve");
    expect(en["annot.save.err404"]).toContain("openscidesk serve");
  });

  it("keeps plain-copy free of upstream CLI references", () => {
    expect(PLAIN_COPY_SOURCE).not.toMatch(/openai4s/i);
  });

  it("uses consistent Chinese terms for branch checkpoints", () => {
    expect(zh["timeline.noBranch"]).toContain("分支与存档点");
    expect(zh["timeline.panel.branches"]).toBe("分支 · 存档点");
    expect(zh["branch.checkpoint"]).toBe("创建存档点");
    expect(zh["recovery.action.restore"]).toBe("恢复存档点");
    expect(zh["recovery.checkpoint"]).toBe("存档点 {0}");
    expect(zh["branch.forked"]).toBe("已从存档点 {0} 创建分支");
    expect(zh["branch.internalCheckpoints"]).toBe("内部存档点（{0}）");
    expect(placeholders(zh["recovery.checkpoint"] ?? "")).toEqual(["0"]);
    expect(placeholders(zh["branch.forked"] ?? "")).toEqual(["0"]);
    expect(placeholders(zh["branch.internalCheckpoints"] ?? "")).toEqual(["0"]);
  });

  it("uses 成果文件 instead of Artifact in Chinese UI prose", () => {
    for (const value of Object.values(zh)) {
      expect(value).not.toMatch(/\bArtifacts?\b/);
      expect(value).not.toMatch(/checkpoint/i);
    }
    expect(zh["nb.action.promote"]).toBe("提升为成果文件");
    expect(zh["nb.action.promoted"]).toBe("已提升为成果文件 · {0}");
    expect(zh["branch.diff"]).toContain("成果文件 +{4}/-{5}");
    expect(zh["recovery.freshConfirm"]).toContain("成果文件");
    expect(zh["context.artifacts"]).toBe("{0} 个成果文件引用");
    expect(zh["projectResearch.lineageSummary"]).toContain("个成果文件");
    expect(zh["nb.exec.note"]).toContain("成果文件");
  });
});

describe("osd.css motion polish", () => {
  const start = OSD_CSS.indexOf("/* --- Motion polish:");
  const end = OSD_CSS.indexOf("/* --- End motion polish --- */");
  const motionCss = start >= 0 && end > start ? OSD_CSS.slice(start, end) : "";

  it("keeps the reduced-motion override and uses GPU-friendly easing", () => {
    expect(OSD_CSS).toContain("@media (prefers-reduced-motion: reduce)");
    expect(motionCss).toContain("@media (prefers-reduced-motion: reduce)");
    expect(motionCss).toContain("cubic-bezier(0.22, 1, 0.36, 1)");
    expect(motionCss).toContain("@starting-style");
    expect(motionCss).toContain("transition-behavior: allow-discrete");
  });

  it("styles the dialog, home card, pill, doctor tray, and usage bar", () => {
    for (const selector of [
      ".osd-dialog",
      ".osd-home-card",
      ".osd-pill",
      ".osd-doctor-tray",
      ".osd-usage-bar",
    ]) {
      expect(motionCss, selector).toContain(selector);
    }
  });

  it("never animates layout properties in the motion polish block", () => {
    expect(motionCss).not.toMatch(
      /transition(?:-property)?\s*:[^;]*\b(width|height|top|left|margin)\b/,
    );
  });

  it("adds no :has() selector", () => {
    // Pre-existing :has() rules elsewhere in osd.css are required by
    // universal-subject.test.ts; the motion polish block must add none.
    expect(motionCss.length).toBeGreaterThan(0);
    expect(motionCss).not.toContain(":has(");
    expect(OSD_CSS).not.toMatch(/:has\([^)]*\)\s*>\s*\*/);
  });
});
