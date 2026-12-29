// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LAB_STARTER_TASKS, LabHomeCards } from "./LabHomeCards";

let root: HTMLElement;

beforeEach(() => {
  root = document.createElement("div");
  document.body.append(root);
});

afterEach(() => {
  act(() => {
    render(null, root);
  });
  vi.unstubAllGlobals();
  root.remove();
});

function click(element: Element) {
  act(() => {
    (element as HTMLElement).click();
  });
}

describe("LabHomeCards", () => {
  it("renders all six starter tasks in Chinese and returns the selected prompt and id", () => {
    const onSelectPrompt = vi.fn();
    act(() => {
      render(<LabHomeCards onSelectPrompt={onSelectPrompt} lang="zh" />, root);
    });

    expect(root.querySelector(".osd-home-cards")).not.toBeNull();
    const cards = root.querySelectorAll<HTMLButtonElement>("button.osd-home-card");
    expect(cards).toHaveLength(6);
    expect(cards).toHaveLength(LAB_STARTER_TASKS.length);
    expect(LAB_STARTER_TASKS.map((task) => task.id)).toEqual([
      "clinical-table1",
      "pub-figure",
      "scrna-de",
      "zotero-docx",
      "figure-markup",
      "pubmed-review",
    ]);

    LAB_STARTER_TASKS.forEach((task, index) => {
      const card = cards[index]!;
      expect(card.type).toBe("button");
      expect(card.getAttribute("data-task-id")).toBe(task.id);
      expect(card.textContent).toContain(task.title_zh);
      expect(card.textContent).toContain(task.subtitle_zh);
      expect(card.textContent).toContain(task.deliverable_zh);
      expect(card.textContent).toContain(task.sample_hint_zh);
      expect(card.textContent).not.toContain(task.title_en);
    });

    const target = LAB_STARTER_TASKS.find((task) => task.id === "scrna-de")!;
    click(cards[2]!);
    expect(onSelectPrompt).toHaveBeenCalledTimes(1);
    expect(onSelectPrompt).toHaveBeenCalledWith(target.prompt_zh, "scrna-de");
  });

  it("renders all six starter tasks in English and returns the exact English prompt", () => {
    const onSelectPrompt = vi.fn();
    act(() => {
      render(<LabHomeCards onSelectPrompt={onSelectPrompt} lang="en" />, root);
    });

    const cards = root.querySelectorAll<HTMLButtonElement>("button.osd-home-card");
    expect(cards).toHaveLength(6);

    LAB_STARTER_TASKS.forEach((task, index) => {
      const card = cards[index]!;
      expect(card.textContent).toContain(task.title_en);
      expect(card.textContent).toContain(task.subtitle_en);
      expect(card.textContent).toContain(task.deliverable_en);
      expect(card.textContent).toContain(task.sample_hint_en);
      expect(card.textContent).not.toContain(task.title_zh);
    });

    const target = LAB_STARTER_TASKS.find((task) => task.id === "clinical-table1")!;
    click(cards[0]!);
    expect(onSelectPrompt).toHaveBeenCalledTimes(1);
    expect(onSelectPrompt).toHaveBeenCalledWith(target.prompt_en, "clinical-table1");
  });

  it("lazily loads methodology guards and previews starter code on first open", async () => {
    const onSelectPrompt = vi.fn();
    const loadTemplates = vi.fn(async () => [
      {
        id: "survival_km_cox",
        title_zh: "生存分析：Kaplan-Meier 与 Cox 回归",
        title_en: "Survival Analysis",
        summary_zh: "示例摘要",
        summary_en: "Example summary",
        category: "clinical_stats",
        language: "python",
        required_packages: ["pandas"],
        methodology_guards: [
          {
            id: "effect_size_ci",
            zh: "必须报告效应量与 95% 置信区间",
            en: "Report effect sizes with 95% confidence intervals",
          },
          {
            id: "no_fabricated_values",
            zh: "不得编造数据",
            en: "Never fabricate data",
          },
        ],
        starter_code: "# TODO: load cohort\nprint('hello')\n",
        expected_deliverables: ["KM figure"],
      },
    ]);
    act(() => {
      render(
        <LabHomeCards
          onSelectPrompt={onSelectPrompt}
          lang="zh"
          loadTemplates={loadTemplates}
        />,
        root,
      );
    });

    expect(loadTemplates).not.toHaveBeenCalled();
    expect(root.querySelector("#osd-research-template-panel")).toBeNull();
    const toggle = Array.from(root.querySelectorAll("button")).find((button) =>
      button.textContent?.includes("查看方法学守卫与模板"),
    );
    expect(toggle).not.toBeNull();
    expect(toggle?.getAttribute("aria-expanded")).toBe("false");

    act(() => {
      toggle!.click();
    });
    await vi.waitFor(() => expect(loadTemplates).toHaveBeenCalledTimes(1));
    await vi.waitFor(() =>
      expect(root.querySelector("pre code")?.textContent).toContain(
        "# TODO: load cohort",
      ),
    );
    expect(root.querySelector("#osd-research-template-panel")).not.toBeNull();
    expect(root.textContent).toContain("必须报告效应量与 95% 置信区间");
    expect(root.textContent).toContain("不得编造数据");

    const insert = root.querySelector<HTMLButtonElement>(
      '[data-insert-template-id="survival_km_cox"]',
    );
    expect(insert).not.toBeNull();
    click(insert!);
    expect(onSelectPrompt).toHaveBeenCalledTimes(1);
    const [prompt, id] = onSelectPrompt.mock.calls[0]!;
    expect(id).toBe("survival_km_cox");
    expect(prompt).toContain("方法学护栏");
    expect(prompt).toContain("必须报告效应量与 95% 置信区间");
    expect(prompt).toContain("# TODO: load cohort");

    act(() => {
      toggle!.click();
    });
    expect(root.querySelector("#osd-research-template-panel")).toBeNull();
    act(() => {
      toggle!.click();
    });
    expect(loadTemplates).toHaveBeenCalledTimes(1);
  });

  it("a failed template request can be tried again, by button or by reopening", async () => {
    let online = false;
    const loadTemplates = vi.fn(async () => {
      if (!online) throw new Error("offline");
      return [{ id: "survival_km_cox", title_en: "Survival Analysis", starter_code: "print(1)" }];
    });
    act(() => {
      render(<LabHomeCards onSelectPrompt={vi.fn()} lang="en" loadTemplates={loadTemplates} />, root);
    });
    const button = (text: string) =>
      Array.from(root.querySelectorAll("button")).find((node) => node.textContent === text)!;
    click(button("View guards & template"));
    await vi.waitFor(() => expect(root.textContent).toContain("Template API unavailable"));
    await vi.waitFor(() => expect(button("Retry").disabled).toBe(false));

    click(button("View guards & template"));
    click(button("View guards & template"));
    await vi.waitFor(() => expect(loadTemplates).toHaveBeenCalledTimes(2));
    await vi.waitFor(() => expect(button("Retry").disabled).toBe(false));

    online = true;
    click(button("Retry"));
    click(button("Retry"));
    await vi.waitFor(() => expect(root.querySelector("pre code")?.textContent).toBe("print(1)"));
    expect(loadTemplates).toHaveBeenCalledTimes(3);
    expect(root.textContent).not.toContain("Template API unavailable");
  });

  it("falls back to built-in starter tasks when the template API fails", async () => {
    const onSelectPrompt = vi.fn();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new Error("offline");
      }),
    );
    act(() => {
      render(<LabHomeCards onSelectPrompt={onSelectPrompt} lang="en" />, root);
    });
    const toggle = Array.from(root.querySelectorAll("button")).find((button) =>
      button.textContent?.includes("View guards & template"),
    );
    expect(toggle).not.toBeNull();
    act(() => {
      toggle!.click();
    });

    await vi.waitFor(() =>
      expect(root.textContent).toContain(
        "Template API unavailable; falling back to built-in lab starter tasks.",
      ),
    );
    expect(root.textContent).toContain("Methodology guards");
    expect(root.querySelector("pre code")?.textContent).toContain(
      LAB_STARTER_TASKS[0]!.prompt_en,
    );

    const insert = root.querySelector<HTMLButtonElement>(
      `[data-insert-template-id="${LAB_STARTER_TASKS[0]!.id}"]`,
    );
    expect(insert).not.toBeNull();
    click(insert!);
    expect(onSelectPrompt).toHaveBeenCalledTimes(1);
    expect(onSelectPrompt).toHaveBeenCalledWith(
      LAB_STARTER_TASKS[0]!.prompt_en,
      LAB_STARTER_TASKS[0]!.id,
    );
  });
});

