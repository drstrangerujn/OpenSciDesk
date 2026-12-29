// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ResearchToolkitModal,
  type ResearchToolkitModalProps,
  type ToolkitRequest,
  type ToolkitTab,
} from "./ResearchToolkitModal";

let host: HTMLElement;

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
});

afterEach(async () => {
  await act(() => render(null, host));
  host.remove();
  Reflect.deleteProperty(navigator, "clipboard");
  vi.restoreAllMocks();
});

const FORBIDDEN_CLI = ["open", "ai", "4s"].join("");

const SAMPLE_FIXTURE: Record<string, unknown> = {
  ok: true,
  method: "survival_logrank",
  formula_name: "Schoenfeld log-rank events formula",
  params: { hr: 0.7, event_prob: 0.6, alpha: 0.05, power: 0.8 },
  n_group1: 102,
  n_group2: 102,
  n_total: 204,
  n_group1_with_dropout: 121,
  n_group2_with_dropout: 121,
  n_total_with_dropout: 242,
  required_events: 68,
  justification_zh: "采用双侧 α=0.05 的 Schoenfeld 公式估算所需事件数与样本量。",
  justification_en: "Using a two-sided alpha of 0.05, the Schoenfeld formula yields the required events.",
};

const STAT_FIXTURE: Record<string, unknown> = {
  ok: true,
  outcome_type: "continuous",
  group_count: 2,
  paired: false,
  study_design: "cross_sectional",
  multiple_comparisons: 3,
  primary_test: "Welch's t-test",
  alternative_tests: [
    "Student's t-test (only if equal variances are established)",
    "Mann-Whitney U test",
  ],
  effect_size_metric: "Hedges' g with 95% CI; mean difference with 95% CI",
  assumptions_to_check: [
    "Independent observations between groups",
    "Approximate normality within each group",
  ],
  python_call_hint: "from scipy import stats; stats.ttest_ind(a, b, equal_var=False)",
  r_call_hint: "t.test(a, b, var.equal = FALSE, conf.level = 0.95)",
  rationale_zh: "两组独立连续结局默认采用 Welch t 检验，并报告效应量及 95% CI。",
  rationale_en: "For two independent continuous groups, default to Welch's t-test and report effect size with 95% CI.",
  guards: [
    {
      code: "no_causal_claim",
      severity: "high",
      message_zh: "横断面研究只能报告关联，严禁因果性表述。",
      message_en: "Cross-sectional data support association only; avoid causal wording.",
    },
    {
      code: "effect_size_and_ci",
      severity: "high",
      message_zh: "必须同时报告效应量及其 95% 置信区间。",
      message_en: "Always report the effect size with its 95% confidence interval.",
    },
  ],
};

const FOOTNOTE_FIXTURE: Record<string, unknown> = {
  ok: true,
  footnote: "表 1 脚注：组间比较采用 Welch's t-test。所有效应量均报告 95% 置信区间（95% CI）。",
};

const JOURNALS_FIXTURE: Record<string, unknown> = {
  ok: true,
  journals: [
    {
      id: "nature",
      name_zh: "自然（Nature）",
      name_en: "Nature",
      single_col_mm: 89,
      double_col_mm: 183,
      single_col_in: 3.5039,
      double_col_in: 7.2047,
      max_height_mm: 247,
      min_dpi: { lineart: 1000, combo: 600, photo: 300 },
      preferred_formats: ["pdf", "svg", "eps"],
      font_policy: {
        sans_serif_families: ["Arial", "Helvetica", "DejaVu Sans"],
        min_font_pt: 5,
        embed_truetype: true,
      },
      palette: ["#000000", "#E69F00", "#0072B2"],
    },
  ],
};

const RC_FIXTURE: Record<string, unknown> = {
  ok: true,
  journal_id: "nature",
  layout: "double_column",
  snippet: 'import matplotlib as mpl\nmpl.rcParams.update({"savefig.dpi": 600})',
};

const CHECKLIST_FIXTURE: Record<string, unknown> = {
  ok: true,
  checklist_id: "strobe",
  total_items: 2,
  present_count: 1,
  missing_count: 1,
  required_missing_count: 1,
  coverage_pct: 50,
  items: [
    {
      id: "strobe_1",
      section: "title_abstract",
      required: true,
      status: "present",
      matched_line: 2,
      matched_excerpt: "Cohort study abstract",
      title: "Title and abstract: indicate the study design",
      guidance: "Use common terms identifying an observational study.",
    },
    {
      id: "strobe_2",
      section: "introduction",
      required: true,
      status: "missing",
      matched_line: null,
      matched_excerpt: null,
      title: "Background and rationale",
      guidance: "Explain the scientific background.",
    },
  ],
  red_flags: [
    {
      code: "cross_sectional_causality",
      severity: "warning",
      message_zh: "文本将横断面研究设计表述为因果推断；横断面数据通常只能支持关联。",
      message_en: "The text makes causal claims for a cross-sectional design.",
      line: 7,
    },
  ],
  markdown: "## EQUATOR 报告清单核查：STROBE\n- 覆盖率: 50%",
};

const BIB_FIXTURE: Record<string, unknown> = {
  ok: false,
  total_entries: 3,
  duplicate_keys: ["smith2020"],
  duplicate_dois: ["10.1000/xyz"],
  duplicate_titles: ["a cohort study"],
  missing_fields: [
    { citekey: "doe2021", entry_type: "article", missing: ["journal"], fields: ["journal"], line: 12 },
  ],
  malformed_years: [{ citekey: "lee2022", year: "20XX", value: "20XX", line: 18 }],
  malformed_dois: [{ citekey: "wu2023", doi: "not-a-doi", value: "not-a-doi", line: 24 }],
  placeholder_entries: [{ citekey: "todo2024", field: "title", value: "TODO", line: 30 }],
  missing_in_bib: ["missing2025"],
  uncited_in_manuscript: ["smith2020"],
};

const DEDUP_FIXTURE: Record<string, unknown> = {
  ok: true,
  kept: [{ citekey: "smith2020" }, { citekey: "doe2021" }],
  removed: [{ citekey: "smith2020-dup" }],
  duplicate_groups: [["smith2020", "smith2020-dup"]],
};

const REPRO_FIXTURE: Record<string, unknown> = {
  ok: true,
  passed: false,
  language: "python",
  filename: "analysis.py",
  score: 75,
  summary_zh: "发现 1 项风险（高 1、中 0、低 0），评分 75。",
  summary_en: "Found 1 risk(s) (high 1, medium 0, low 0); score 75.",
  findings: [
    {
      code: "missing_random_seed",
      severity: "high",
      line: 2,
      excerpt: "x = np.random.rand(3)",
      message_zh: "检测到随机性调用，但脚本未设置全局随机种子。",
      message_en: "Stochastic call detected without a global random seed.",
      fix_zh: "在脚本开头设置随机种子。",
      fix_en: "Set a global random seed near the top of the script.",
    },
  ],
};

const CLEAN_REPRO_FIXTURE: Record<string, unknown> = {
  ok: true,
  passed: true,
  language: "python",
  filename: "analysis.py",
  score: 100,
  summary_zh: "未发现可重复性或科学严谨性风险。",
  summary_en: "No reproducibility or scientific-rigor risks found.",
  findings: [],
};

type MockHandler = (
  body: Record<string, unknown> | undefined,
  method: string | undefined,
) => Record<string, unknown> | Promise<Record<string, unknown>>;

function defaultMockRequest(overrides: Record<string, MockHandler> = {}): ToolkitRequest {
  return vi.fn(
    async (
      path: string,
      body?: Record<string, unknown>,
      method?: "GET" | "POST",
    ): Promise<Record<string, unknown>> => {
      const custom = overrides[path];
      if (custom) return custom(body, method);
      switch (path) {
        case "/sample-size":
          return SAMPLE_FIXTURE;
        case "/stat-advisor":
          return STAT_FIXTURE;
        case "/stat-advisor/footnote":
          return FOOTNOTE_FIXTURE;
        case "/journals":
          return JOURNALS_FIXTURE;
        case "/journals/matplotlib-rc":
          return RC_FIXTURE;
        case "/checklists/audit":
          return CHECKLIST_FIXTURE;
        case "/bib-audit":
          return BIB_FIXTURE;
        case "/bib-audit/deduplicate":
          return DEDUP_FIXTURE;
        case "/repro-audit":
          return REPRO_FIXTURE;
        default:
          throw new Error(`Unexpected request path: ${path}`);
      }
    },
  );
}

async function mount(props: ResearchToolkitModalProps): Promise<void> {
  await act(() => {
    render(<ResearchToolkitModal {...props} />, host);
  });
}

async function flush(): Promise<void> {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

function button(text: string, within: ParentNode = host): HTMLButtonElement {
  const found = [...within.querySelectorAll("button")].find(
    (node) => node.textContent?.trim() === text,
  );
  if (!found) throw new Error(`Missing button: ${text}`);
  return found;
}

function assertNativeDialog(root: HTMLElement): HTMLDialogElement {
  const dialog = root.querySelector("dialog");
  expect(dialog).toBeTruthy();
  expect(dialog!.classList.contains("osd-dialog")).toBe(true);
  expect(dialog!.getAttribute("role")).toBeNull();
  expect(root.querySelector('[role="dialog"]')).toBeNull();
  expect(dialog!.hasAttribute("aria-modal")).toBe(false);
  expect(root.querySelector("[aria-modal]")).toBeNull();
  expect(dialog!.getAttribute("closedby")).toBe("any");
  const labelledBy = dialog!.getAttribute("aria-labelledby");
  expect(labelledBy).toBeTruthy();
  const heading = document.getElementById(labelledBy!);
  expect(heading).toBeTruthy();
  expect(heading!.tagName).toBe("H2");
  return dialog as HTMLDialogElement;
}

function accessibleLabel(el: HTMLElement): string {
  const aria = el.getAttribute("aria-label");
  if (aria && aria.trim()) return aria.trim();
  const id = el.id;
  if (id) {
    const labels = [...host.querySelectorAll("label")].filter(
      (label) => label.getAttribute("for") === id,
    );
    if (labels.length > 0) return labels.map((label) => label.textContent?.trim() ?? "").join(" ");
  }
  const wrapping = el.closest("label");
  if (wrapping) return wrapping.textContent?.trim() ?? "";
  return "";
}

function assertFormContracts(root: HTMLElement): void {
  for (const node of root.querySelectorAll("button")) {
    expect(["button", "submit"]).toContain(node.getAttribute("type"));
  }
  for (const control of root.querySelectorAll<HTMLElement>("input, select, textarea")) {
    expect(accessibleLabel(control).length).toBeGreaterThan(0);
  }
}

function assertNoLeaks(root: HTMLElement): void {
  const text = root.textContent ?? "";
  expect(text).not.toContain(FORBIDDEN_CLI);
  const ipv4s = text.match(/\b(?:\d{1,3}\.){3}\d{1,3}\b/g) ?? [];
  const invalid = ipv4s.filter(
    (address) =>
      !/^192\.0\.2\.\d{1,3}$/.test(address) &&
      !/^198\.51\.100\.\d{1,3}$/.test(address) &&
      !/^203\.0\.113\.\d{1,3}$/.test(address),
  );
  expect(invalid).toEqual([]);
}

function assertAccessibleTable(wrap: Element): void {
  expect(wrap.getAttribute("tabindex")).toBe("0");
  expect(wrap.getAttribute("role")).toBe("region");
  const captionId = wrap.getAttribute("aria-labelledby");
  expect(captionId).toBeTruthy();
  const table = wrap.querySelector("table");
  expect(table).toBeTruthy();
  const caption = table!.querySelector("caption");
  expect(caption?.id).toBe(captionId);
  expect(caption?.textContent?.trim().length).toBeGreaterThan(0);
  expect(table!.querySelectorAll("thead th[scope='col']").length).toBeGreaterThan(0);
  expect(table!.querySelectorAll("tbody th[scope='row']").length).toBeGreaterThan(0);
}

function mockClipboard(writeText: (text: string) => Promise<void>): ReturnType<typeof vi.fn> {
  const write = vi.fn(writeText);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    writable: true,
    value: { writeText: write },
  });
  return write;
}

async function setControlValue(
  control: HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement,
  value: string,
  eventName: "input" | "change",
): Promise<void> {
  await act(() => {
    control.value = value;
    control.dispatchEvent(new Event(eventName, { bubbles: true }));
  });
}

async function submitForm(): Promise<void> {
  const form = host.querySelector('[role="tabpanel"]:not([hidden]) form');
  if (!form) throw new Error("Missing form");
  await act(async () => {
    form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    await Promise.resolve();
    await Promise.resolve();
  });
}

describe("ResearchToolkitModal dialog shell", () => {
  it("returns null when closed, renders native dialog semantics, and resets returnValue", async () => {
    const request = defaultMockRequest();
    const onClose = vi.fn();
    await mount({ open: false, onClose, request, lang: "zh" });
    expect(host.querySelector("dialog")).toBeNull();

    await mount({ open: true, onClose, request, lang: "zh" });
    const dialog = assertNativeDialog(host);
    expect(dialog.hasAttribute("open")).toBe(true);
    expect(dialog.querySelector("h2")?.textContent).toBe("科研工具箱");
    assertFormContracts(host);
    assertNoLeaks(host);

    const headerClose = host.querySelector<HTMLButtonElement>(".osd-dialog-head button")!;
    expect(headerClose.getAttribute("type")).toBe("button");
    await act(() => {
      headerClose.click();
    });
    expect(onClose).toHaveBeenCalledTimes(1);
    await act(() => {
      button("关闭").click();
    });
    expect(onClose).toHaveBeenCalledTimes(2);

    const cancelEvent = new Event("cancel", { cancelable: true });
    await act(() => {
      dialog.dispatchEvent(cancelEvent);
    });
    expect(cancelEvent.defaultPrevented).toBe(true);
    expect(onClose).toHaveBeenCalledTimes(3);

    dialog.returnValue = "stale-value";
    expect(dialog.returnValue).toBe("stale-value");
    await act(() => {
      dialog.dispatchEvent(new Event("close"));
    });
    expect(dialog.returnValue).toBe("");
  });

  it("uses showModal and close when the native dialog methods exist", async () => {
    const showModal = vi.fn();
    const close = vi.fn();
    const proto = HTMLDialogElement.prototype as HTMLDialogElement & {
      showModal?: () => void;
      close?: () => void;
    };
    const originalShow = Object.getOwnPropertyDescriptor(proto, "showModal");
    const originalClose = Object.getOwnPropertyDescriptor(proto, "close");
    Object.defineProperty(proto, "showModal", {
      configurable: true,
      writable: true,
      value: showModal,
    });
    Object.defineProperty(proto, "close", {
      configurable: true,
      writable: true,
      value: close,
    });
    try {
      await mount({ open: true, onClose: vi.fn(), request: defaultMockRequest(), lang: "zh" });
      expect(showModal).toHaveBeenCalledTimes(1);
      expect(host.querySelector("dialog")!.hasAttribute("open")).toBe(false);
      await act(() => {
        render(null, host);
      });
      expect(close).toHaveBeenCalledTimes(1);
    } finally {
      if (originalShow) Object.defineProperty(proto, "showModal", originalShow);
      else Reflect.deleteProperty(proto, "showModal");
      if (originalClose) Object.defineProperty(proto, "close", originalClose);
      else Reflect.deleteProperty(proto, "close");
    }
  });

  it("renders pure English copy when lang is en", async () => {
    await mount({ open: true, onClose: vi.fn(), request: defaultMockRequest(), lang: "en" });
    assertNativeDialog(host);
    expect(host.querySelector("h2")?.textContent).toBe("Research Toolkit");
    expect(host.textContent).toContain("Sample Size");
    expect(host.textContent).toContain("Stat Advisor");
    expect(host.textContent).toContain("Journal Specs");
    expect(host.textContent).toContain("Reporting Checklists");
    expect(host.textContent).toContain("BibTeX & RIS Audit");
    expect(host.textContent).toContain("Repro Audit");
    expect(host.textContent).not.toMatch(/[\u4e00-\u9fff]/);
    assertFormContracts(host);
    assertNoLeaks(host);
  });
});

describe("ResearchToolkitModal tabs and API flows", () => {
  it("switches across all six tabs and lazy-loads journals only on first visit", async () => {
    const request = defaultMockRequest();
    await mount({ open: true, onClose: vi.fn(), request, lang: "zh" });

    const tabs = [...host.querySelectorAll<HTMLButtonElement>('[role="tab"]')];
    expect(tabs).toHaveLength(6);
    expect(tabs.map((tab) => tab.getAttribute("aria-selected"))).toEqual([
      "true",
      "false",
      "false",
      "false",
      "false",
      "false",
    ]);
    expect(request).not.toHaveBeenCalled();

    const labels = [
      "样本量计算",
      "统计顾问",
      "期刊图版",
      "EQUATOR 自查",
      "引文体检",
      "代码复现体检",
    ];
    for (let index = 0; index < tabs.length; index += 1) {
      await act(() => {
        tabs[index]!.click();
      });
      await flush();
      expect(tabs[index]!.getAttribute("aria-selected")).toBe("true");
      expect(tabs[index]!.textContent?.trim()).toBe(labels[index]);
      const panel = host.querySelector('[role="tabpanel"]:not([hidden])')!;
      expect(panel.getAttribute("aria-labelledby")).toBe(tabs[index]!.id);
      expect(tabs[index]!.getAttribute("aria-controls")).toBe(panel.id);
      assertFormContracts(host);
      assertNoLeaks(host);
    }

    expect(request).toHaveBeenCalledTimes(1);
    expect(request).toHaveBeenCalledWith("/journals", undefined, "GET");

    // Revisiting the journals tab uses the cached journal list.
    await act(() => {
      tabs[2]!.click();
    });
    await flush();
    expect(request).toHaveBeenCalledTimes(1);
  });

  it("calculates sample size, renders results, copies justification, and reports copy fallback", async () => {
    const request = defaultMockRequest();
    const onClose = vi.fn();
    await mount({ open: true, onClose, request, lang: "zh", initialTab: "sample_size" });

    const method = host.querySelector<HTMLSelectElement>(
      `select[name$="-method"]`,
    )!;
    await setControlValue(method, "survival_logrank", "change");
    const hrInput = host.querySelector<HTMLInputElement>(`input[name$="-hr"]`)!;
    await setControlValue(hrInput, "0.6", "input");
    await submitForm();

    expect(request).toHaveBeenCalledWith(
      "/sample-size",
      {
        method: "survival_logrank",
        alpha: 0.05,
        power: 0.8,
        two_sided: true,
        dropout_rate: 0,
        ratio: 1,
        hr: 0.6,
        event_prob: 0.6,
      },
      "POST",
    );

    const text = host.textContent ?? "";
    expect(text).toContain("样本量计算结果");
    expect(text).toContain("102");
    expect(text).toContain("204");
    expect(text).toContain("121");
    expect(text).toContain("242");
    expect(text).toContain("所需事件数");
    expect(text).toContain("68");
    expect(text).toContain("Schoenfeld log-rank events formula");
    expect(text).toContain(SAMPLE_FIXTURE.justification_zh as string);
    expect(host.querySelector("pre code")?.textContent).toContain("Schoenfeld");

    const writeText = mockClipboard(async () => undefined);
    await act(async () => {
      button("复制").click();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(writeText).toHaveBeenCalledWith(SAMPLE_FIXTURE.justification_zh);
    expect(host.textContent).toContain("已复制到剪贴板");

    const failingWrite = mockClipboard(async () => {
      throw new Error("denied");
    });
    await act(async () => {
      button("复制").click();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(failingWrite).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain("无法访问剪贴板");
    assertFormContracts(host);
    assertNoLeaks(host);
  });

  it("writes the Table 1 footnote for the entered alpha, sidedness and correction", async () => {
    const request = defaultMockRequest();
    await mount({ open: true, onClose: vi.fn(), request, lang: "en", initialTab: "stat_advisor" });
    const field = <T extends HTMLElement>(name: string) =>
      host.querySelector<T & { value: string }>(`[name$="-${name}"]`)! as T;
    await setControlValue(field<HTMLInputElement>("multiple_comparisons"), "12", "input");
    await submitForm();
    await setControlValue(field<HTMLInputElement>("footnote-alpha"), "0.01", "input");
    await setControlValue(field<HTMLSelectElement>("footnote-correction"), "Holm", "change");
    await act(() => field<HTMLInputElement>("footnote-two-sided").click());
    await act(async () => { button("Generate Table 1 footnote").click(); });
    await act(async () => undefined);
    const sent = () => vi.mocked(request).mock.calls.filter(([path]) => path === "/stat-advisor/footnote");
    expect(sent().at(-1)![1]).toEqual({
      tests_used: ["Welch's t-test"],
      alpha: 0.01,
      two_sided: false,
      fdr_method: "Holm",
      multiple_comparisons: 12,
      lang: "en",
    });
    expect(host.textContent).toContain(FOOTNOTE_FIXTURE.footnote as string);

    // The text states these settings, so it may not outlive a change to them.
    await setControlValue(field<HTMLInputElement>("footnote-alpha"), "0.05", "input");
    expect(host.textContent).not.toContain(FOOTNOTE_FIXTURE.footnote as string);
    assertFormContracts(host);
  });

  it("generates stat advice and Table 1 footnote, and renders guards with warning badges", async () => {
    const request = defaultMockRequest();
    await mount({ open: true, onClose: vi.fn(), request, lang: "zh", initialTab: "stat_advisor" });

    const design = host.querySelector<HTMLSelectElement>(`select[name$="-study_design"]`)!;
    await setControlValue(design, "cross_sectional", "change");
    const minGroupN = host.querySelector<HTMLInputElement>(`input[name$="-min_group_n"]`)!;
    await setControlValue(minGroupN, "10", "input");
    const comparisons = host.querySelector<HTMLInputElement>(
      `input[name$="-multiple_comparisons"]`,
    )!;
    await setControlValue(comparisons, "3", "input");
    await submitForm();

    expect(request).toHaveBeenCalledWith(
      "/stat-advisor",
      {
        outcome_type: "continuous",
        group_count: 2,
        study_design: "cross_sectional",
        paired: false,
        normal: true,
        equal_variance: false,
        min_group_n: 10,
        min_expected_cell: 5,
        multiple_comparisons: 3,
      },
      "POST",
    );

    const text = host.textContent ?? "";
    expect(text).toContain("Welch's t-test");
    expect(text).toContain("Mann-Whitney U test");
    expect(text).toContain("Hedges' g with 95% CI");
    expect(text).toContain("stats.ttest_ind");
    expect(text).toContain("t.test(a, b, var.equal = FALSE");
    expect(text).toContain("横断面研究只能报告关联");
    expect(text).toContain("必须同时报告效应量");
    const alerts = [...host.querySelectorAll('.osd-warning[role="alert"]')];
    expect(alerts.length).toBeGreaterThanOrEqual(2);
    expect(alerts[0]!.querySelector(".osd-badge")?.textContent).toContain("高风险");

    await act(async () => {
      button("生成 Table 1 脚注").click();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(request).toHaveBeenCalledWith(
      "/stat-advisor/footnote",
      {
        tests_used: ["Welch's t-test"],
        alpha: 0.05,
        two_sided: true,
        multiple_comparisons: 3,
        lang: "zh",
      },
      "POST",
    );
    expect(host.textContent).toContain(FOOTNOTE_FIXTURE.footnote as string);

    const writeText = mockClipboard(async () => undefined);
    await act(async () => {
      button("复制").click();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(writeText).toHaveBeenCalledWith(FOOTNOTE_FIXTURE.footnote);
    expect(host.textContent).toContain("已复制到剪贴板");
    assertFormContracts(host);
    assertNoLeaks(host);
  });

  it("loads journal specs lazily, renders widths/DPI/font policy, and copies rc snippet", async () => {
    const request = defaultMockRequest();
    await mount({ open: true, onClose: vi.fn(), request, lang: "zh", initialTab: "journals" });
    await flush();
    expect(request).toHaveBeenCalledWith("/journals", undefined, "GET");

    const text = host.textContent ?? "";
    expect(text).toContain("自然（Nature）");
    expect(text).toContain("89 mm");
    expect(text).toContain("183 mm");
    expect(text).toContain("247 mm");
    expect(text).toContain("1000");
    expect(text).toContain("600");
    expect(text).toContain("300");
    expect(text).toContain("Arial");
    expect(text).toContain("pdf");
    expect(text).toContain("#E69F00");

    const layout = host.querySelector<HTMLSelectElement>(`select[name$="-layout"]`)!;
    await setControlValue(layout, "double_column", "change");
    const includeCjk = host.querySelector<HTMLInputElement>(`input[name$="-include_cjk"]`)!;
    await act(() => {
      includeCjk.click();
    });
    await submitForm();

    expect(request).toHaveBeenCalledWith(
      "/journals/matplotlib-rc",
      { journal_id: "nature", layout: "double_column", include_cjk: true },
      "POST",
    );
    const snippet = host.querySelector("pre code")!.textContent ?? "";
    expect(snippet).toContain("mpl.rcParams.update");
    expect(snippet).toContain("savefig.dpi");

    const writeText = mockClipboard(async () => undefined);
    await act(async () => {
      button("复制").click();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(writeText).toHaveBeenCalledWith(RC_FIXTURE.snippet);
    expect(host.textContent).toContain("已复制到剪贴板");
    assertFormContracts(host);
    assertNoLeaks(host);
  });

  it("shows journal load errors and retries successfully", async () => {
    let attempts = 0;
    const request = defaultMockRequest({
      "/journals": () => {
        attempts += 1;
        if (attempts === 1) throw new Error("journals unavailable");
        return JOURNALS_FIXTURE;
      },
    });
    await mount({ open: true, onClose: vi.fn(), request, lang: "zh", initialTab: "journals" });
    await flush();
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("journals unavailable");

    await act(() => {
      button("重试").click();
    });
    await flush();
    expect(attempts).toBe(2);
    expect(host.textContent).toContain("89 mm");
    expect(host.querySelector('[role="alert"]')).toBeNull();
  });

  it("audits reporting checklists with accessible table and copyable markdown", async () => {
    const request = defaultMockRequest();
    await mount({ open: true, onClose: vi.fn(), request, lang: "zh", initialTab: "checklists" });

    await setControlValue(
      host.querySelector<HTMLTextAreaElement>(`textarea[name$="-text"]`)!,
      "Cohort study abstract. This proves causality in a cross-sectional design.",
      "input",
    );
    await submitForm();

    expect(request).toHaveBeenCalledWith(
      "/checklists/audit",
      {
        checklist_id: "strobe",
        text: "Cohort study abstract. This proves causality in a cross-sectional design.",
        lang: "zh",
      },
      "POST",
    );

    const text = host.textContent ?? "";
    expect(text).toContain("EQUATOR 自查结果");
    expect(text).toContain("50%");
    expect(text).toContain("1 / 2");
    expect(text).toContain("缺失的必报条目");
    expect(text).toContain("cross_sectional_causality");
    expect(text).toContain("文本将横断面研究设计表述为因果推断");
    expect(text).toContain("strobe_1");
    expect(text).toContain("Cohort study abstract");

    const wrap = host.querySelector(".osd-table-wrap")!;
    expect(wrap).toBeTruthy();
    assertAccessibleTable(wrap);
    const rows = [...wrap.querySelectorAll("tbody tr")];
    expect(rows).toHaveLength(2);
    expect(rows[0]!.querySelector('th[scope="row"]')?.textContent).toBe("strobe_1");
    expect(rows[1]!.textContent).toContain("未报告");

    const writeText = mockClipboard(async () => undefined);
    await act(async () => {
      button("复制").click();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(writeText).toHaveBeenCalledWith(CHECKLIST_FIXTURE.markdown);
    expect(host.textContent).toContain("已复制到剪贴板");
    assertFormContracts(host);
    assertNoLeaks(host);
  });

  it("audits BibTeX/RIS, renders all findings, and summarizes deduplication", async () => {
    const request = defaultMockRequest();
    await mount({ open: true, onClose: vi.fn(), request, lang: "zh", initialTab: "bib_audit" });

    await setControlValue(
      host.querySelector<HTMLTextAreaElement>(`textarea[name$="-content"]`)!,
      "@article{smith2020, title={A cohort study}, year={2020}}",
      "input",
    );
    await setControlValue(
      host.querySelector<HTMLTextAreaElement>(`textarea[name$="-manuscript"]`)!,
      "We cite \\cite{smith2020,missing2025}.",
      "input",
    );
    await submitForm();

    expect(request).toHaveBeenCalledWith(
      "/bib-audit",
      {
        format: "bibtex",
        content: "@article{smith2020, title={A cohort study}, year={2020}}",
        manuscript_text: "We cite \\cite{smith2020,missing2025}.",
      },
      "POST",
    );

    const text = host.textContent ?? "";
    expect(text).toContain("引文体检结果");
    expect(text).toContain("需修正");
    expect(text).toContain("smith2020");
    expect(text).toContain("10.1000/xyz");
    expect(text).toContain("a cohort study");
    expect(text).toContain("doe2021: journal");
    expect(text).toContain("lee2022: 20XX");
    expect(text).toContain("wu2023: not-a-doi");
    expect(text).toContain("todo2024.title: TODO");
    expect(text).toContain("missing2025");
    expect(text).toContain("未被正文引用");

    await act(async () => {
      button("一键去重").click();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(request).toHaveBeenCalledWith(
      "/bib-audit/deduplicate",
      {
        format: "bibtex",
        content: "@article{smith2020, title={A cohort study}, year={2020}}",
      },
      "POST",
    );
    expect(host.textContent).toContain("去重摘要");
    expect(host.textContent).toContain("保留条目（kept）");
    expect(host.textContent).toContain("移除条目（removed）");
    expect(host.textContent).toContain("重复组（duplicate_groups）");
    expect(host.textContent).toContain("smith2020, smith2020-dup");
    assertFormContracts(host);
    assertNoLeaks(host);
  });

  it("renders English response data and guards when lang is en", async () => {
    const request = defaultMockRequest();
    await mount({ open: true, onClose: vi.fn(), request, lang: "en", initialTab: "sample_size" });

    await submitForm();
    expect(host.textContent).toContain(SAMPLE_FIXTURE.justification_en as string);
    expect(host.textContent).not.toMatch(/[\u4e00-\u9fff]/);

    await act(() => {
      button("Stat Advisor").click();
    });
    await submitForm();
    expect(host.textContent).toContain("Cross-sectional data support association only");
    expect(host.textContent).toContain("Always report the effect size");
    expect(host.textContent).not.toMatch(/[\u4e00-\u9fff]/);
    assertFormContracts(host);
    assertNoLeaks(host);
  });

  it("audits Python and R scripts, switches default filenames, and renders findings and clean scores", async () => {
    const request = defaultMockRequest();
    await mount({ open: true, onClose: vi.fn(), request, lang: "zh", initialTab: "repro" });

    const language = host.querySelector<HTMLSelectElement>(`select[name$="-language"]`)!;
    const filename = host.querySelector<HTMLInputElement>(`input[name$="-filename"]`)!;
    expect(language.value).toBe("python");
    expect(filename.value).toBe("analysis.py");

    await setControlValue(language, "r", "change");
    expect(filename.value).toBe("analysis.R");

    await setControlValue(filename, "cohort_audit.R", "input");
    await setControlValue(language, "python", "change");
    expect(filename.value).toBe("cohort_audit.R");

    await setControlValue(filename, "analysis.py", "input");
    const source = `import numpy as np\nx = np.random.rand(3)\nprint(x)`;
    await setControlValue(
      host.querySelector<HTMLTextAreaElement>(`textarea[name$="-source"]`)!,
      source,
      "input",
    );
    await act(async () => {
      button("运行代码复现体检").click();
      await Promise.resolve();
      await Promise.resolve();
    });
    await flush();

    expect(request).toHaveBeenCalledWith(
      "/repro-audit",
      { source, filename: "analysis.py", language: "python" },
      "POST",
    );

    const text = host.textContent ?? "";
    expect(text).toContain("代码复现体检结果");
    expect(text).toContain("75");
    expect(text).toContain("需修正");
    expect(text).toContain(REPRO_FIXTURE.summary_zh as string);
    expect(text).toContain("高风险");
    expect(text).toContain("x = np.random.rand(3)");
    expect(text).toContain("检测到随机性调用");
    expect(text).toContain("在脚本开头设置随机种子");

    const wrap = host.querySelector(".osd-table-wrap")!;
    expect(wrap).toBeTruthy();
    assertAccessibleTable(wrap);
    const headers = [...wrap.querySelectorAll("thead th[scope='col']")].map((node) => node.textContent);
    expect(headers).toEqual(["严重程度", "行号", "代码摘录", "问题说明", "修复建议"]);
    const rows = [...wrap.querySelectorAll("tbody tr")];
    expect(rows).toHaveLength(1);
    expect(rows[0]!.querySelector('th[scope="row"]')?.textContent).toContain("高风险");
    expect(rows[0]!.textContent).toContain("2");

    await act(() => render(null, host));

    const cleanRequest = defaultMockRequest({
      "/repro-audit": () => CLEAN_REPRO_FIXTURE,
    });
    await mount({ open: true, onClose: vi.fn(), request: cleanRequest, lang: "zh", initialTab: "repro" });
    await setControlValue(
      host.querySelector<HTMLTextAreaElement>(`textarea[name$="-source"]`)!,
      "x = 1\nprint(x)",
      "input",
    );
    await act(async () => {
      button("运行代码复现体检").click();
      await Promise.resolve();
      await Promise.resolve();
    });
    await flush();
    expect(host.textContent).toContain("100");
    expect(host.textContent).toContain("通过");
    expect(host.textContent).toContain(CLEAN_REPRO_FIXTURE.summary_zh as string);
    assertFormContracts(host);
    assertNoLeaks(host);
  });

  it("renders English repro findings and localizes messages, fixes, and badges", async () => {
    const request = defaultMockRequest();
    await mount({ open: true, onClose: vi.fn(), request, lang: "en", initialTab: "repro" });

    const filename = host.querySelector<HTMLInputElement>(`input[name$="-filename"]`)!;
    expect(filename.value).toBe("analysis.py");
    const language = host.querySelector<HTMLSelectElement>(`select[name$="-language"]`)!;
    await setControlValue(language, "r", "change");
    expect(filename.value).toBe("analysis.R");
    await setControlValue(language, "python", "change");
    expect(filename.value).toBe("analysis.py");

    await setControlValue(
      host.querySelector<HTMLTextAreaElement>(`textarea[name$="-source"]`)!,
      "x = np.random.rand(3)",
      "input",
    );
    await act(async () => {
      button("Run repro audit").click();
      await Promise.resolve();
      await Promise.resolve();
    });
    await flush();

    expect(request).toHaveBeenCalledWith(
      "/repro-audit",
      { source: "x = np.random.rand(3)", filename: "analysis.py", language: "python" },
      "POST",
    );
    const text = host.textContent ?? "";
    expect(text).toContain("Repro audit result");
    expect(text).toContain("Needs fixes");
    expect(text).toContain(REPRO_FIXTURE.summary_en as string);
    expect(text).toContain("Stochastic call detected without a global random seed.");
    expect(text).toContain("Set a global random seed near the top of the script.");
    expect(text).not.toMatch(/[\u4e00-\u9fff]/);
    assertFormContracts(host);
    assertNoLeaks(host);
  });

  it("shows API error alerts on every tab", async () => {
    const fail = () => {
      throw new Error("backend rejected request");
    };
    const request = defaultMockRequest({
      "/sample-size": fail,
      "/stat-advisor": fail,
      "/journals": fail,
      "/checklists/audit": fail,
      "/bib-audit": fail,
      "/repro-audit": fail,
    });

    for (const tab of ["sample_size", "stat_advisor", "checklists", "bib_audit", "repro"] as const) {
      await mount({ open: true, onClose: vi.fn(), request, lang: "zh", initialTab: tab });
      if (tab === "checklists") {
        await setControlValue(
          host.querySelector<HTMLTextAreaElement>(`textarea[name$="-text"]`)!,
          "abstract",
          "input",
        );
      }
      if (tab === "bib_audit") {
        await setControlValue(
          host.querySelector<HTMLTextAreaElement>(`textarea[name$="-content"]`)!,
          "@article{a, title={T}}",
          "input",
        );
      }
      if (tab === "repro") {
        await setControlValue(
          host.querySelector<HTMLTextAreaElement>(`textarea[name$="-source"]`)!,
          "x = 1",
          "input",
        );
        await act(async () => {
          button("运行代码复现体检").click();
          await Promise.resolve();
          await Promise.resolve();
        });
        await flush();
      } else {
        await submitForm();
      }
      expect(host.querySelector('[role="alert"]')?.textContent).toContain(
        "backend rejected request",
      );
      await act(() => render(null, host));
    }

    await mount({ open: true, onClose: vi.fn(), request, lang: "zh", initialTab: "journals" });
    await flush();
    expect(host.querySelector('[role="alert"]')?.textContent).toContain(
      "backend rejected request",
    );
  });
});

describe("ResearchToolkitModal results belong to their inputs", () => {
  const CHANGED = "The inputs have changed since the last result";

  async function edit(name: string, value: string): Promise<void> {
    const control = host.querySelector<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>(
      `[name$="-${name}"]`,
    )!;
    await setControlValue(control, value, control.tagName === "SELECT" ? "change" : "input");
  }

  it("hides the sample size and its justification when a used input changes", async () => {
    const request = defaultMockRequest();
    await mount({ open: true, onClose: vi.fn(), request, lang: "en", initialTab: "sample_size" });
    const text = SAMPLE_FIXTURE.justification_en as string;
    await submitForm();
    expect(host.textContent).toContain(text);

    await edit("sd", "20");
    expect(host.textContent).not.toContain(text);
    expect(host.textContent).toContain(CHANGED);

    await edit("sd", "10");
    expect(host.textContent).toContain(text);
    expect(host.textContent).not.toContain(CHANGED);
  });

  it("does not show an answer that arrives after the inputs changed", async () => {
    let deliver: (value: Record<string, unknown>) => void = () => undefined;
    const request = vi.fn(
      () => new Promise<Record<string, unknown>>((resolve) => { deliver = resolve; }),
    );
    await mount({ open: true, onClose: vi.fn(), request, lang: "en", initialTab: "sample_size" });
    await submitForm();
    await edit("power", "0.90");
    await act(async () => deliver(SAMPLE_FIXTURE));
    await flush();
    expect(host.textContent).not.toContain(SAMPLE_FIXTURE.justification_en as string);
    expect(host.textContent).toContain(CHANGED);
  });

  it.each([
    ["stat_advisor", "outcome_type", "survival"],
    ["journals", "layout", "double_column"],
    ["checklists", "text", "Another manuscript."],
    ["bib_audit", "content", "@article{b, title={B}}"],
    ["repro", "source", "x = 1"],
  ] as const)("hides the %s result after an edit", async (tab, field, value) => {
    const request = defaultMockRequest();
    await mount({ open: true, onClose: vi.fn(), request, lang: "en", initialTab: tab });
    await flush();
    if (tab === "repro") {
      await act(async () => {
        host.querySelector<HTMLButtonElement>('[role="tabpanel"] .osd-primary')!.click();
      });
      await flush();
    } else {
      await submitForm();
    }
    const cards = host.querySelectorAll(".osd-card").length;
    expect(cards).toBeGreaterThan(0);
    expect(host.textContent).not.toContain(CHANGED);

    await edit(field, value);
    expect(host.querySelectorAll(".osd-card").length).toBeLessThan(cards);
    expect(host.textContent).toContain(CHANGED);
  });
});

describe("ResearchToolkitModal tab state", () => {
  const tab = (id: string) =>
    host.querySelector<HTMLButtonElement>(`[role="tab"][id$="-${id}"]`)!;

  it("keeps pasted text and results when another tab is opened", async () => {
    await mount({
      open: true,
      onClose: vi.fn(),
      request: defaultMockRequest(),
      lang: "en",
      initialTab: "checklists",
    });
    const field = () => host.querySelector<HTMLTextAreaElement>('textarea[name$="-text"]')!;
    await setControlValue(field(), "A long pasted manuscript.", "input");
    await submitForm();
    await act(() => tab("sample_size").click());
    expect(field().closest('[role="tabpanel"]')!.hasAttribute("hidden")).toBe(true);
    await act(() => tab("checklists").click());
    expect(field().value).toBe("A long pasted manuscript.");
    expect(field().closest('[role="tabpanel"]')!.hasAttribute("hidden")).toBe(false);
    expect(host.querySelector("table")).not.toBeNull();
  });

  it("moves between tabs with the arrow, Home and End keys", async () => {
    await mount({ open: true, onClose: vi.fn(), request: defaultMockRequest(), lang: "en" });
    const press = async (key: string) => {
      await act(() => {
        document.activeElement!.dispatchEvent(
          new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }),
        );
      });
      const selected = host.querySelector('[role="tab"][aria-selected="true"]')!;
      expect(document.activeElement).toBe(selected);
      return selected.id.replace(/^.*-tab-/, "");
    };
    tab("sample_size").focus();
    expect(await press("ArrowLeft")).toBe("repro");
    expect(await press("ArrowRight")).toBe("sample_size");
    expect(await press("ArrowRight")).toBe("stat_advisor");
    expect(await press("End")).toBe("repro");
    expect(await press("Home")).toBe("sample_size");
  });

  it("points every tab at a panel that exists", async () => {
    await mount({ open: true, onClose: vi.fn(), request: defaultMockRequest(), lang: "en" });
    for (const node of host.querySelectorAll('[role="tab"]')) {
      expect(document.getElementById(node.getAttribute("aria-controls")!)).not.toBeNull();
    }
  });
});

describe("ResearchToolkitModal universal accessibility contracts", () => {
  it("keeps explicit button types, labelled controls, accessible tables, and clean output in zh and en", async () => {
    for (const lang of ["zh", "en"] as const) {
      const request = defaultMockRequest();
      await mount({ open: true, onClose: vi.fn(), request, lang });
      const tabCount = host.querySelectorAll('[role="tab"]').length;
      expect(tabCount).toBe(6);

      for (const tab of [
        "sample_size",
        "stat_advisor",
        "journals",
        "checklists",
        "bib_audit",
        "repro",
      ] as ToolkitTab[]) {
        const label = host.querySelector<HTMLButtonElement>(
          `[role="tab"][id$="-${tab}"]`,
        )!;
        await act(() => {
          label.click();
        });
        await flush();
        assertFormContracts(host);
        assertNoLeaks(host);
      }

      // Render the checklist table and verify its accessible table markup.
      const checklistTab = host.querySelector<HTMLButtonElement>(
        '[role="tab"][id$="-checklists"]',
      )!;
      await act(() => {
        checklistTab.click();
      });
      await setControlValue(
        host.querySelector<HTMLTextAreaElement>(`textarea[name$="-text"]`)!,
        "Cohort study abstract",
        "input",
      );
      await submitForm();
      const tables = [...host.querySelectorAll(".osd-table-wrap")];
      expect(tables.length).toBeGreaterThan(0);
      for (const wrap of tables) assertAccessibleTable(wrap);
      assertNoLeaks(host);

      // Render the repro findings table and verify its accessible table markup.
      const reproTab = host.querySelector<HTMLButtonElement>('[role="tab"][id$="-repro"]')!;
      await act(() => {
        reproTab.click();
      });
      await setControlValue(
        host.querySelector<HTMLTextAreaElement>(`textarea[name$="-source"]`)!,
        "x = 1",
        "input",
      );
      await act(async () => {
        button(lang === "en" ? "Run repro audit" : "运行代码复现体检").click();
        await Promise.resolve();
        await Promise.resolve();
      });
      await flush();
      const reproWrap = host.querySelector(".osd-table-wrap")!;
      expect(reproWrap).toBeTruthy();
      assertAccessibleTable(reproWrap);
      assertFormContracts(host);
      assertNoLeaks(host);

      await act(() => render(null, host));
    }
  });
});
