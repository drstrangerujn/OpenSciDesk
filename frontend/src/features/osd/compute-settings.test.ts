import { describe, expect, it } from "vitest";
import { hostNeedsBadge, parseRunbookMemory } from "./ComputeSettings";

describe("host drawer helpers", () => {
  it("only badges hosts with something to report", () => {
    expect(hostNeedsBadge(undefined)).toBe(false);
    expect(hostNeedsBadge("已配置")).toBe(false);
    expect(hostNeedsBadge("configured")).toBe(false);
    expect(hostNeedsBadge("unreachable")).toBe(true);
  });

  it("parses the runbook note into key/value sections", () => {
    const sections = parseRunbookMemory(
      "## Settings\nscratch_root: /home/data/x\n\n## Resources\ncpus: 96\ngpus: 0\npackage_managers: apptainer\nfree text line",
    );
    expect(sections).not.toBeNull();
    expect(sections!.map((s) => s.title)).toEqual(["Settings", "Resources"]);
    expect(sections![0]!.rows).toEqual([["scratch_root", "/home/data/x"]]);
    expect(sections![1]!.rows).toContainEqual(["cpus", "96"]);
    expect(sections![1]!.notes).toEqual(["free text line"]);
  });

  it("falls back to raw text when nothing looks like key: value", () => {
    expect(parseRunbookMemory("just a sentence")).toBeNull();
    expect(parseRunbookMemory("")).toBeNull();
  });
});
