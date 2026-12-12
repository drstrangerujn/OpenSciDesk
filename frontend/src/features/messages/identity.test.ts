import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLang } from "../../i18n/runtime";
import { localizeReviewTruth, reviewChip, setMessageReviewBadge, setTurnReviewBadge } from "./identity";

/** Just enough DOM for one badge (no jsdom here). */
class El {
  tagName = "";
  classes = new Set<string>();
  children: El[] = [];
  dataset: Record<string, string> = {};
  title = "";
  onclick: (() => unknown) | null = null;
  private parent: El | null = null;
  private text = "";
  constructor(tag = "div") {
    this.tagName = String(tag || "div").toUpperCase();
  }
  get className(): string {
    return [...this.classes].join(" ");
  }
  set className(value: string) {
    this.classes = new Set(String(value).split(/\s+/).filter(Boolean));
  }
  get classList(): { contains: (name: string) => boolean } {
    return { contains: (name: string) => this.classes.has(name) };
  }
  get textContent(): string {
    return this.children.length ? this.children.map((c) => c.textContent).join("") : this.text;
  }
  set textContent(value: string) {
    this.children = [];
    this.text = String(value ?? "");
  }
  appendChild(child: El): El {
    child.parent?.removeChild(child);
    this.children.push(child);
    child.parent = this;
    return child;
  }
  insertBefore(child: El, _ref?: El | null): El {
    child.parent?.removeChild(child);
    this.children.unshift(child);
    child.parent = this;
    return child;
  }
  removeChild(child: El): void {
    this.children = this.children.filter((c) => c !== child);
    if (child.parent === this) child.parent = null;
  }
  remove(): void {
    this.parent?.removeChild(this);
  }
  matchesClass(sel: string): boolean {
    return sel.split(".").filter(Boolean).every((k) => this.classes.has(k));
  }
  querySelector(sel: string): El | null {
    return this.querySelectorAll(sel)[0] ?? null;
  }
  querySelectorAll(sel: string): El[] {
    const scoped = sel.startsWith(":scope > .");
    const want = scoped ? sel.slice(":scope > .".length) : sel.startsWith(".") ? sel.slice(1) : null;
    if (!want) return [];
    const out: El[] = [];
    const walk = (node: El, rootScoped: boolean): void => {
      for (const child of node.children) {
        if (child.matchesClass(want)) out.push(child);
        if (!scoped || !rootScoped) walk(child, false);
      }
    };
    if (scoped) {
      for (const child of this.children) if (child.matchesClass(want)) out.push(child);
    } else walk(this, true);
    return out;
  }
}

describe("review badge localization", () => {
  beforeEach(async () => {
    vi.stubGlobal("document", {
      createElement: (tag: string) => new El(tag),
      querySelectorAll: () => [],
    });
    await setLang("zh");
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("maps the known English user_truth stamps back to the dictionary", () => {
    expect(localizeReviewTruth("candidate", "Candidate · provisional / not verified")).toBe(
      "候选 · 临时结论，未核验",
    );
    expect(localizeReviewTruth("verified", "Verified")).toBe("已验证");
    expect(
      localizeReviewTruth("completed_with_issues", "Completed · unverified · 3 unresolved issues"),
    ).toBe("完成 · 未核验 · 3 项未解决问题");
    expect(localizeReviewTruth("review_unavailable", "Unavailable · not verified")).toBe(
      "审阅不可用 · 未核验",
    );
    expect(localizeReviewTruth("candidate", "Same model, separate review call")).toBe(
      "同一模型，独立审阅调用",
    );
    expect(localizeReviewTruth("candidate", "delivery_manifest_review_mismatch")).toBe(
      "交付清单与审阅记录不一致",
    );
    expect(localizeReviewTruth("candidate", "loop_detected")).toBe("已停止：检测到循环");
    expect(localizeReviewTruth("candidate", "wall_time_s")).toBe("已停止：达到时间上限");
    expect(localizeReviewTruth("candidate", "budget_measurement_unavailable")).toBe(
      "已停止：预算计量不可用",
    );
    expect(localizeReviewTruth("candidate", "budget_stopped")).toBe("已停止：达到预算上限");
  });

  it("never shows raw English user_truth in a zh UI", () => {
    expect(localizeReviewTruth("candidate", "Some brand new English stamp")).toBe("候选 · 未验证");
    expect(localizeReviewTruth("candidate", "")).toBe("候选 · 未验证");
  });

  it("never claims verified when the status is not pass/verified", async () => {
    await setLang("en");
    expect(localizeReviewTruth("candidate", "Verified")).toBe("Candidate · not verified");
    expect(reviewChip("candidate", "Verified").tone).not.toBe("verified");
  });

  it("a verified record without coverage evidence is a historical record", () => {
    expect(reviewChip("verified", "Verified", {}).text).toBe("历史审阅记录");
    expect(reviewChip("verified", "Verified", { anchors: [{ kind: "pdf_page", index: 1 }] })).toEqual({
      text: "已验证",
      tone: "verified",
    });
  });

  it("the badge keeps its status class and shows the localized text", () => {
    const node = new El();
    setMessageReviewBadge(node as unknown as HTMLElement, "verified", "Verified", { anchors: [{}] });
    const badge = node.querySelector(".review-badge")!;
    expect(badge.classList.contains("review-badge-verified")).toBe(true);
    expect(badge.textContent).toBe("已验证");
    expect(node.dataset.reviewStatus).toBe("verified");
  });

  it("the badge is a clickable button that never throws in a minimal DOM", () => {
    const node = new El();
    setMessageReviewBadge(node as unknown as HTMLElement, "candidate", "Candidate · not verified");
    const badge = node.querySelector(":scope > .review-badge")!;
    expect(badge.tagName).toBe("BUTTON");
    expect(badge.onclick).toBeTypeOf("function");
    // The stub document has no #rightdock: opening the inspector is a no-op,
    // never a crash, and the verdict text survives.
    expect(() => badge.onclick!()).not.toThrow();
    expect(badge.textContent).toBe("候选 · 临时结论，未核验");
  });

  it("a settled verdict carries a descriptive title of what was audited", () => {
    const node = new El();
    setTurnReviewBadge(node as unknown as HTMLElement, {
      type: "review_status",
      status: "completed_with_issues",
      reviewed_artifacts: ["report.docx", "cohort.csv"],
    });
    const badge = node.querySelector(":scope > .review-badge")!;
    expect(badge.title).toContain("已核查");
    expect(badge.title).toContain("report.docx");
    expect(badge.title).toContain("cohort.csv");
  });

  it("paints the deduplicated inline findings list under the badge, never stacked", () => {
    const node = new El();
    const state = {
      type: "review_status",
      status: "completed_with_issues",
      findings: [
        {
          severity: "high",
          category: "citation",
          evidence: "Table says 42%, text says 58%.",
          suggested_fix: "Align the text with the table.",
          anchor: { kind: "markdown_line", target: "report.md", index: 12 },
        },
        {
          severity: "high",
          category: "citation",
          evidence: "Table says 42%, text says 58%.",
          suggested_fix: "Align the text with the table.",
          anchor: { kind: "markdown_line", target: "report.md", index: 12 },
        },
      ],
    };
    expect(setTurnReviewBadge(node as unknown as HTMLElement, state)).toBe(true);
    const details = node.querySelector(":scope > .review-findings-inline")!;
    expect(details).not.toBeNull();
    // The duplicate finding collapses to one row, and the summary counts it.
    expect(details.querySelectorAll(".review-finding-row")).toHaveLength(1);
    expect(details.textContent).toContain("1");
    const row = details.querySelector(".review-finding-row")!;
    expect(row.textContent).toContain("高");
    expect(row.textContent).toContain("report.md");
    expect(row.textContent).toContain("第 12 行");
    expect(row.textContent).toContain("Table says 42%, text says 58%.");
    expect(row.textContent).toContain("Align the text with the table.");

    // A repaint rebuilds the block in place instead of stacking a second one.
    setTurnReviewBadge(node as unknown as HTMLElement, state);
    expect(node.querySelectorAll(":scope > .review-findings-inline")).toHaveLength(1);
    expect(node.querySelectorAll(".review-finding-row")).toHaveLength(1);
  });

  it("no findings means no inline block: the badge DOM stays exactly as before", () => {
    const node = new El();
    setTurnReviewBadge(node as unknown as HTMLElement, {
      type: "review_status",
      status: "verified",
      anchors: ["a-1"],
      findings: [],
    });
    expect(node.querySelector(":scope > .review-findings-inline")).toBeNull();
    expect(node.querySelectorAll(":scope > .review-badge")).toHaveLength(1);
  });
});
