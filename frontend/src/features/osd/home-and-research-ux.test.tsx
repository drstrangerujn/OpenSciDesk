// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LAB_STARTER_TASKS, LabHomeCards } from "./LabHomeCards";
import {
  PlanAutoToggle,
  StaleCellsBanner,
  VariableInspector,
  type InspectedVariable,
} from "./ResearchModeBar";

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

function pressKey(element: Element, key: string) {
  const event = new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true });
  act(() => {
    element.dispatchEvent(event);
  });
  return event;
}

function typeInto(input: HTMLInputElement, value: string) {
  input.value = value;
  act(() => {
    input.dispatchEvent(new Event("input", { bubbles: true }));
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

describe("PlanAutoToggle", () => {
  it("renders a bilingual radio group with mode explanations and handles clicks", () => {
    const onChange = vi.fn();
    act(() => {
      render(<PlanAutoToggle mode="plan" onChange={onChange} lang="zh" />, root);
    });

    const group = root.querySelector('[role="radiogroup"]');
    expect(group).not.toBeNull();
    expect(group?.getAttribute("aria-label")).toBeTruthy();
    const radios = root.querySelectorAll<HTMLButtonElement>('[role="radio"]');
    expect(radios).toHaveLength(2);
    expect(radios[0]!.textContent).toBe("先定方案");
    expect(radios[1]!.textContent).toBe("自动执行");
    expect(radios[0]!.getAttribute("aria-checked")).toBe("true");
    expect(radios[1]!.getAttribute("aria-checked")).toBe("false");
    expect(radios[0]!.type).toBe("button");
    expect(radios[0]!.getAttribute("aria-label")).toContain("先定方案");
    expect(root.textContent).toContain("确认后再执行");

    click(radios[1]!);
    expect(onChange).toHaveBeenCalledTimes(1);
    expect(onChange).toHaveBeenLastCalledWith("auto");

    click(radios[0]!);
    expect(onChange).toHaveBeenCalledTimes(1);
  });

  it("supports English labels and arrow-key switching with focus movement", () => {
    const onChange = vi.fn();
    act(() => {
      render(<PlanAutoToggle mode="plan" onChange={onChange} lang="en" />, root);
    });
    let radios = root.querySelectorAll<HTMLButtonElement>('[role="radio"]');
    expect(radios[0]!.textContent).toBe("Plan First");
    expect(radios[1]!.textContent).toBe("Auto Run");
    expect(root.textContent).toContain("confirm");

    pressKey(radios[0]!, "ArrowRight");
    expect(onChange).toHaveBeenLastCalledWith("auto");
    expect(document.activeElement).toBe(radios[1]);

    onChange.mockClear();
    act(() => {
      render(<PlanAutoToggle mode="auto" onChange={onChange} lang="en" />, root);
    });
    radios = root.querySelectorAll<HTMLButtonElement>('[role="radio"]');
    expect(radios[1]!.getAttribute("aria-checked")).toBe("true");
    radios[1]!.focus();
    pressKey(radios[1]!, "ArrowLeft");
    expect(onChange).toHaveBeenLastCalledWith("plan");
    expect(document.activeElement).toBe(radios[0]);

    onChange.mockClear();
    pressKey(radios[0]!, "ArrowRight");
    expect(onChange).toHaveBeenLastCalledWith("plan");
  });

  it("blocks click and keyboard changes while disabled", () => {
    const onChange = vi.fn();
    act(() => {
      render(<PlanAutoToggle mode="plan" onChange={onChange} disabled lang="zh" />, root);
    });

    const radios = root.querySelectorAll<HTMLButtonElement>('[role="radio"]');
    expect(radios[0]!.disabled).toBe(true);
    expect(radios[1]!.disabled).toBe(true);

    click(radios[1]!);
    radios[0]!.focus();
    pressKey(radios[0]!, "ArrowRight");
    pressKey(radios[0]!, "ArrowLeft");

    expect(onChange).not.toHaveBeenCalled();
    expect(document.activeElement).not.toBe(radios[1]);
  });
});

describe("StaleCellsBanner", () => {
  it("renders nothing when there are no stale cells", () => {
    const onRerunAffected = vi.fn();
    act(() => {
      render(
        <StaleCellsBanner staleCellIds={[]} onRerunAffected={onRerunAffected} lang="zh" />,
        root,
      );
    });
    expect(root.querySelector('[role="status"]')).toBeNull();
    expect(root.textContent).toBe("");
  });

  it("shows the exact downstream count and reruns all affected cells", () => {
    const onRerunAffected = vi.fn();
    const staleCellIds = ["cell-a", "cell-b", "cell-c"];
    act(() => {
      render(
        <StaleCellsBanner
          staleCellIds={staleCellIds}
          onRerunAffected={onRerunAffected}
          lang="zh"
        />,
        root,
      );
    });

    const banner = root.querySelector('[role="status"]');
    expect(banner).not.toBeNull();
    expect(banner?.textContent).toContain("上游数据或代码已更新，影响 3 处下游统计/图表");

    const button = root.querySelector<HTMLButtonElement>(".osd-stale-banner-action");
    expect(button).not.toBeNull();
    expect(button?.type).toBe("button");
    expect(button?.getAttribute("aria-label")).toContain("3");

    click(button!);
    expect(onRerunAffected).toHaveBeenCalledTimes(1);
    expect(onRerunAffected).toHaveBeenCalledWith(staleCellIds);

    onRerunAffected.mockClear();
    act(() => {
      render(
        <StaleCellsBanner
          staleCellIds={staleCellIds}
          onRerunAffected={onRerunAffected}
          busy
          lang="en"
        />,
        root,
      );
    });
    const busyBanner = root.querySelector('[role="status"]');
    expect(busyBanner?.textContent).toContain("3 downstream");
    const busyButton = root.querySelector<HTMLButtonElement>(".osd-stale-banner-action");
    expect(busyButton?.disabled).toBe(true);
    click(busyButton!);
    expect(onRerunAffected).not.toHaveBeenCalled();
  });
});

describe("VariableInspector", () => {
  const variables: InspectedVariable[] = [
    {
      name: "age",
      kind: "numeric",
      shape: "412 × 1",
      missing_pct: 1.5,
      memory_mb: 0.012,
      preview_columns: [
        { name: "age", dtype: "float64", missing_pct: 1.5, sample: "58.0" },
      ],
    },
    {
      name: "cohort",
      kind: "categorical",
      shape: "412 × 1",
      missing_pct: 0,
      memory_mb: 0.02,
      preview_columns: [
        { name: "cohort", dtype: "category", missing_pct: 0, sample: "treatment" },
      ],
    },
  ];

  it("renders semantic responsive table markup with caption and scoped headers", () => {
    act(() => {
      render(<VariableInspector variables={variables} lang="zh" />, root);
    });

    const region = root.querySelector<HTMLElement>(".osd-table-wrap");
    expect(region).not.toBeNull();
    expect(region?.getAttribute("role")).toBe("region");
    expect(region?.getAttribute("tabindex")).toBe("0");
    const captionId = region?.getAttribute("aria-labelledby");
    expect(captionId).toBeTruthy();

    const table = region?.querySelector("table");
    expect(table).not.toBeNull();
    const caption = root.querySelector(`#${captionId}`);
    expect(caption?.tagName).toBe("CAPTION");
    expect(caption?.textContent).toBeTruthy();
    expect(table?.querySelector("thead")).not.toBeNull();
    expect(table?.querySelector("tbody")).not.toBeNull();

    const columnHeaders = table?.querySelectorAll('thead th[scope="col"]') ?? [];
    expect(columnHeaders.length).toBeGreaterThanOrEqual(5);
    const rowHeaders = table?.querySelectorAll('tbody th[scope="row"]') ?? [];
    expect(Array.from(rowHeaders).map((node) => node.textContent)).toEqual(["age", "cohort"]);
  });

  it("filters variables and expands or collapses column details", () => {
    act(() => {
      render(<VariableInspector variables={variables} lang="en" />, root);
    });

    const input = root.querySelector<HTMLInputElement>('input[type="search"]');
    expect(input).not.toBeNull();
    expect(input?.getAttribute("aria-label")).toBeTruthy();

    typeInto(input!, "cohort");
    let rows = root.querySelectorAll('tbody th[scope="row"]');
    expect(Array.from(rows).map((node) => node.textContent)).toEqual(["cohort"]);

    typeInto(input!, "float64");
    rows = root.querySelectorAll('tbody th[scope="row"]');
    expect(Array.from(rows).map((node) => node.textContent)).toEqual(["age"]);

    typeInto(input!, "");
    rows = root.querySelectorAll('tbody th[scope="row"]');
    expect(rows).toHaveLength(2);

    const toggle = root.querySelector<HTMLButtonElement>(".osd-variable-toggle");
    expect(toggle).not.toBeNull();
    const detailId = toggle?.getAttribute("aria-controls");
    expect(detailId).toBeTruthy();
    expect(toggle?.getAttribute("aria-expanded")).toBe("false");
    expect(root.querySelector(`#${detailId}`)).toBeNull();

    click(toggle!);
    const refreshedToggle = root.querySelector<HTMLButtonElement>(".osd-variable-toggle");
    expect(refreshedToggle?.getAttribute("aria-expanded")).toBe("true");
    const details = root.querySelector(`#${detailId}`);
    expect(details).not.toBeNull();
    expect(details?.textContent).toContain("float64");
    expect(details?.textContent).toContain("58.0");
    expect(details?.textContent).toContain("1.5%");

    click(refreshedToggle!);
    expect(root.querySelector(`#${detailId}`)).toBeNull();
  });

  it("invokes onInspect with the selected variable name", () => {
    const onInspect = vi.fn();
    act(() => {
      render(<VariableInspector variables={variables} onInspect={onInspect} lang="zh" />, root);
    });

    const inspectButtons = root.querySelectorAll<HTMLButtonElement>(".osd-variable-inspect");
    expect(inspectButtons).toHaveLength(2);
    expect(inspectButtons[0]!.getAttribute("aria-label")).toContain("age");

    click(inspectButtons[1]!);
    expect(onInspect).toHaveBeenCalledTimes(1);
    expect(onInspect).toHaveBeenCalledWith("cohort");
  });
});
