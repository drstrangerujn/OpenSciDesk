// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  EnvDoctorBar,
  FriendlyErrorBanner,
  type DoctorReport,
  type ErrorRecoveryAction,
  type TranslatedError,
} from "./EnvDoctorBar";
import { ApiError } from "../artifacts/api";
import { currentId } from "../../stores/session";
import { resetStoreFields } from "../../stores/signal-field";
import { running } from "../../stores/stream";
import { DualSlotBar } from "./DualSlotBar";
import {
  UsagePanel,
  UsagePill,
  formatTokenCount,
  type PricingPayload,
  type SessionUsagePayload,
  type UsageDailyPoint,
  type UsageSummaryPayload,
  type UsageTotals,
} from "./UsagePanel";

function bucket(total: number, overrides: Partial<UsageTotals> = {}): UsageTotals {
  return {
    input_tokens: total,
    cached_tokens: 0,
    output_tokens: 0,
    total_tokens: total,
    event_count: 1,
    estimated_cost_usd: null,
    unpriced_tokens: 0,
    ...overrides,
  };
}

function daily(date: string, total: number, cost: number | null): UsageDailyPoint {
  return {
    date,
    input_tokens: total,
    cached_tokens: 0,
    output_tokens: 0,
    total_tokens: total,
    estimated_cost_usd: cost,
  };
}

function makeSummary(overrides: Partial<UsageSummaryPayload> = {}): UsageSummaryPayload {
  return {
    window: "month",
    input_tokens: 9000,
    cached_tokens: 2000,
    output_tokens: 3400,
    total_tokens: 12400,
    event_count: 5,
    estimated_cost_usd: 0.123456,
    unpriced_tokens: 2500,
    by_model: {
      "gpt-4o-mini": bucket(12400, {
        input_tokens: 9000,
        cached_tokens: 2000,
        output_tokens: 3400,
        event_count: 5,
        estimated_cost_usd: 0.123456,
        unpriced_tokens: 2500,
      }),
    },
    by_role: {
      author: bucket(9000, { input_tokens: 7000, cached_tokens: 1500, output_tokens: 2000, estimated_cost_usd: 0.1 }),
      reviewer: bucket(3400, { input_tokens: 2000, cached_tokens: 500, output_tokens: 1400, estimated_cost_usd: 0.023456 }),
    },
    by_billing_mode: {
      api_key: bucket(12400, { estimated_cost_usd: 0.123456, unpriced_tokens: 2500 }),
    },
    daily_series: [
      daily("2026-12-26", 5000, 0.05),
      daily("2026-12-27", 7400, 0.073456),
    ],
    ...overrides,
  };
}

function makeSession(overrides: Partial<SessionUsagePayload> = {}): SessionUsagePayload {
  return {
    session_id: "sess-1",
    input_tokens: 9000,
    cached_tokens: 2000,
    output_tokens: 3400,
    total_tokens: 12400,
    event_count: 5,
    estimated_cost_usd: 0.123456,
    unpriced_tokens: 2500,
    by_model: {
      "gpt-4o-mini": bucket(12400, { estimated_cost_usd: 0.123456 }),
    },
    by_role: {
      author: bucket(9000),
      reviewer: bucket(3400),
    },
    by_billing_mode: {
      api_key: bucket(12400, { estimated_cost_usd: 0.123456 }),
    },
    daily_series: [daily("2026-12-27", 12400, 0.123456)],
    ...overrides,
  };
}

const pricingFixture: PricingPayload = {
  default_pricing: {
    "gpt-4o-mini": { input: 0.15, cached_input: 0.075, output: 0.6 },
  },
  custom_pricing: {
    "gpt-5": { input: 1.25, cached_input: 0.125, output: 10 },
  },
};

function fill(input: HTMLInputElement, value: string) {
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

function submit(form: HTMLFormElement) {
  form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
}

function buttonByText(root: ParentNode, text: string): HTMLButtonElement {
  const found = [...root.querySelectorAll("button")].find((node) => node.textContent?.trim() === text);
  if (!found) throw new Error(`Missing button: ${text}`);
  return found;
}

let host: HTMLElement;

beforeEach(() => {
  host = document.createElement("div");
  document.body.appendChild(host);
});

afterEach(async () => {
  await act(() => {
    render(null, host);
  });
  host.remove();
  vi.restoreAllMocks();
});

describe("formatTokenCount", () => {
  it("formats small, thousands and millions compactly", () => {
    expect(formatTokenCount(850)).toBe("850");
    expect(formatTokenCount(12400)).toBe("12.4k");
    expect(formatTokenCount(1250000)).toBe("1.25M");
    expect(formatTokenCount(1000)).toBe("1k");
    expect(formatTokenCount(0)).toBe("0");
    expect(formatTokenCount(-20)).toBe("0");
  });
});

describe("UsagePill", () => {
  it("shows session tokens and a metered cost, and opens the panel on click", async () => {
    const onOpenPanel = vi.fn();
    await act(() => {
      render(<UsagePill sessionId="sess-1" data={makeSession()} lang="zh" onOpenPanel={onOpenPanel} />, host);
    });
    const button = host.querySelector<HTMLButtonElement>("button.osd-usage-pill")!;
    expect(button).toBeTruthy();
    expect(button.textContent).toContain("12.4k tokens");
    expect(button.textContent).toContain("$0.1235");
    await act(() => {
      button.click();
    });
    expect(onOpenPanel).toHaveBeenCalledTimes(1);
  });

  it("labels subscription and local usage instead of fabricating a dollar amount", async () => {
    const session = makeSession({
      total_tokens: 850,
      estimated_cost_usd: null,
      unpriced_tokens: 850,
      by_billing_mode: { subscription: bucket(850) },
    });
    await act(() => {
      render(<UsagePill sessionId="sess-1" data={session} lang="zh" />, host);
    });
    expect(host.textContent).toContain("850 tokens");
    expect(host.textContent).toContain("订阅/本地");
    expect(host.textContent).not.toContain("$0.00");

    await act(() => {
      render(<UsagePill sessionId="sess-1" data={session} lang="en" />, host);
    });
    expect(host.textContent).toContain("Plan / Local");
  });

  it("labels an unpriced api_key model as 未定价 / Unpriced", async () => {
    const session = makeSession({
      total_tokens: 3400,
      estimated_cost_usd: null,
      unpriced_tokens: 3400,
      by_billing_mode: { api_key: bucket(3400) },
    });
    await act(() => {
      render(<UsagePill sessionId="sess-1" data={session} lang="zh" />, host);
    });
    expect(host.textContent).toContain("未定价");
    expect(host.textContent).not.toContain("$0.00");

    await act(() => {
      render(<UsagePill sessionId="sess-1" data={session} lang="en" />, host);
    });
    expect(host.textContent).toContain("Unpriced");
  });

  it("loads session usage when data is not supplied", async () => {
    const loadSession = vi.fn(async () => makeSession());
    await act(() => {
      render(<UsagePill sessionId="sess-1" loadSession={loadSession} lang="en" />, host);
    });
    await vi.waitFor(() => expect(host.textContent).toContain("12.4k tokens"));
    expect(loadSession).toHaveBeenCalledWith("sess-1");
    expect(host.textContent).toContain("$0.1235");
  });
});

describe("usage requests", () => {
  const reads = (fetchMock: ReturnType<typeof vi.fn>) =>
    fetchMock.mock.calls.filter(([url]) => String(url).includes("/usage/session")).length;
  const settle = () => act(async () => { await new Promise((done) => setTimeout(done, 5)); });

  afterEach(async () => {
    await act(() => { render(null, host); });
    resetStoreFields();
    vi.unstubAllGlobals();
  });

  it("a parent that renders again does not ask for the same usage again", async () => {
    const calls = vi.fn(async () => makeSession());
    for (let i = 0; i < 4; i += 1) {
      await act(() => {
        render(<UsagePill sessionId="sess-1" loadSession={() => calls()} lang="en" />, host);
      });
    }
    await settle();
    expect(calls).toHaveBeenCalledTimes(1);

    const pricing = vi.fn(async () => pricingFixture);
    for (let i = 0; i < 4; i += 1) {
      await act(() => {
        render(<UsagePanel summary={makeSummary()} loadPricing={() => pricing()} lang="en" />, host);
      });
    }
    await settle();
    expect(pricing).toHaveBeenCalledTimes(1);
  });

  it("the composer pill follows the turn: one read per finished message", async () => {
    let total = 100;
    const fetchMock = vi.fn(async (url: RequestInfo | URL) =>
      Response.json(String(url).includes("/usage/session") ? makeSession({ total_tokens: total }) : {}));
    vi.stubGlobal("fetch", fetchMock);
    currentId.value = "sess-1";
    await act(() => { render(<DualSlotBar />, host); });
    await vi.waitFor(() => expect(host.textContent).toContain("100 tokens"));
    expect(reads(fetchMock)).toBe(1);

    await act(() => { running.value = true; });
    await settle();
    expect(reads(fetchMock)).toBe(1);

    total = 250;
    await act(() => { running.value = false; });
    await vi.waitFor(() => expect(host.textContent).toContain("250 tokens"));
    expect(reads(fetchMock)).toBe(2);

    // The reviewer spends tokens after the turn; other sessions do not count.
    total = 300;
    const review = (session_id: string) => act(() => {
      window.dispatchEvent(new CustomEvent("osd:review-updated", { detail: { session_id } }));
    });
    await review("sess-2");
    await settle();
    expect(reads(fetchMock)).toBe(2);
    await review("sess-1");
    await vi.waitFor(() => expect(host.textContent).toContain("300 tokens"));
    expect(reads(fetchMock)).toBe(3);
  });
});

describe("UsagePanel", () => {
  it("renders window switcher, KPIs, daily bars and an accessible per-model table", async () => {
    const loadSummary = vi.fn(async (window: "day" | "week" | "month" | "all") =>
      makeSummary({ window, total_tokens: 900, input_tokens: 600, output_tokens: 300, unpriced_tokens: 0 }),
    );
    await act(() => {
      render(<UsagePanel summary={makeSummary()} loadSummary={loadSummary} lang="zh" />, host);
    });

    for (const label of ["今日", "7天", "30天", "全部"]) {
      expect(buttonByText(host, label)).toBeTruthy();
    }
    expect(buttonByText(host, "30天").getAttribute("aria-pressed")).toBe("true");
    expect(buttonByText(host, "7天").getAttribute("aria-pressed")).toBe("false");

    expect(host.textContent).toContain("总 Token 数");
    expect(host.textContent).toContain("12.4k");
    expect(host.textContent).toContain("输入 / 缓存 / 输出");
    expect(host.textContent).toContain("作者 / 审阅");
    expect(host.textContent).toContain("估算费用");
    expect(host.textContent).toContain("$0.1235");
    expect(host.textContent).toContain("2.5k tokens 未计入估算");

    const bars = host.querySelectorAll<HTMLElement>(".osd-usage-bar");
    expect(bars).toHaveLength(2);
    expect(bars[0]?.dataset.date).toBe("2026-12-26");
    expect(bars[0]?.style.height).toBe("68%");
    expect(bars[1]?.style.height).toBe("100%");

    const wrap = host.querySelector<HTMLElement>("div.osd-table-wrap")!;
    expect(wrap.getAttribute("role")).toBe("region");
    expect(wrap.getAttribute("tabindex")).toBe("0");
    const caption = wrap.querySelector("caption")!;
    expect(caption.id).toBeTruthy();
    expect(wrap.getAttribute("aria-labelledby")).toBe(caption.id);
    expect(caption.textContent).toContain("按模型统计");
    expect(wrap.querySelectorAll("thead th[scope='col']")).toHaveLength(7);
    const rowHeader = wrap.querySelector("tbody th[scope='row']")!;
    expect(rowHeader.textContent).toBe("gpt-4o-mini");
    expect(wrap.textContent).toContain("$0.1235");

    await act(async () => {
      buttonByText(host, "7天").click();
    });
    expect(loadSummary).toHaveBeenCalledWith("week");
    await vi.waitFor(() => {
      expect(buttonByText(host, "7天").getAttribute("aria-pressed")).toBe("true");
      expect(host.textContent).toContain("900");
    });
  });

  it("never shows the numbers of one range under the name of another", async () => {
    const answers: Record<string, (value: UsageSummaryPayload | Error) => void> = {};
    const loadSummary = (window: "day" | "week" | "month" | "all") =>
      new Promise<UsageSummaryPayload>((resolve, reject) => {
        answers[window] = (value) => (value instanceof Error ? reject(value) : resolve(value));
      });
    await act(() => {
      render(<UsagePanel summary={makeSummary()} loadSummary={loadSummary} lang="en" />, host);
    });
    expect(host.textContent).toContain("12.4k");

    await act(async () => buttonByText(host, "Today").click());
    expect(host.textContent).not.toContain("12.4k");
    expect(host.textContent).toContain("Loading usage…");

    // A load that failed must not bring the old numbers back either.
    await act(async () => answers.day!(new Error("offline")));
    expect(host.querySelector('[role="alert"]')).toBeTruthy();
    expect(host.textContent).not.toContain("12.4k");
    expect(host.textContent).not.toContain("No usage data yet.");

    await act(async () => buttonByText(host, "Today").click());
    await act(async () => answers.day!(makeSummary({ window: "day", total_tokens: 777 })));
    expect(host.textContent).toContain("777");

    // Refreshing the range on screen keeps its numbers in place.
    await act(async () => buttonByText(host, "Today").click());
    expect(host.textContent).toContain("777");
    expect(host.textContent).toContain("Refreshing usage…");
  });

  it("shows plan/local or unpriced copy instead of $0.00 when the estimate is null", async () => {
    const planSummary = makeSummary({
      estimated_cost_usd: null,
      unpriced_tokens: 12400,
      by_billing_mode: { subscription: bucket(12400) },
      by_model: {
        "gpt-5": bucket(12400),
      },
    });
    await act(() => {
      render(<UsagePanel summary={planSummary} lang="zh" />, host);
    });
    expect(host.textContent).toContain("订阅/本地");
    expect(host.textContent).not.toContain("$0.00");

    await act(() => {
      render(<UsagePanel summary={planSummary} lang="en" />, host);
    });
    expect(host.textContent).toContain("Plan / Local");
    expect(host.textContent).toContain("Today");
    expect(host.textContent).not.toContain("$0.00");

    const unpricedSummary = makeSummary({
      estimated_cost_usd: null,
      unpriced_tokens: 12400,
      by_billing_mode: { api_key: bucket(12400) },
    });
    await act(() => {
      render(<UsagePanel summary={unpricedSummary} lang="en" />, host);
    });
    expect(host.textContent).toContain("Unpriced");
    expect(host.textContent).not.toContain("$0.00");
  });

  it("validates the pricing form only after interaction and saves merged overrides", async () => {
    const loadPricing = vi.fn(async () => pricingFixture);
    const savePricing = vi.fn(async (pricing: PricingPayload["custom_pricing"]) => ({
      default_pricing: pricingFixture.default_pricing,
      custom_pricing: pricing,
    }));
    await act(() => {
      render(
        <UsagePanel
          summary={makeSummary()}
          loadPricing={loadPricing}
          savePricing={savePricing}
          lang="zh"
        />,
        host,
      );
    });
    await vi.waitFor(() => expect(loadPricing).toHaveBeenCalledTimes(1));

    expect(host.querySelector("details.osd-usage-pricing")).toBeTruthy();
    const form = host.querySelector<HTMLFormElement>("form.osd-usage-pricing-form")!;
    const model = form.querySelector<HTMLInputElement>("input[name='model']")!;
    const input = form.querySelector<HTMLInputElement>("input[name='input']")!;
    const cached = form.querySelector<HTMLInputElement>("input[name='cached_input']")!;
    const output = form.querySelector<HTMLInputElement>("input[name='output']")!;
    const fields = [model, input, cached, output];

    for (const field of fields) {
      expect(field.getAttribute("aria-invalid")).toBe("false");
    }
    expect(host.querySelectorAll(".osd-field-error")).toHaveLength(0);
    expect(model.required).toBe(true);
    for (const field of [input, cached, output]) {
      expect(field.type).toBe("number");
      expect(field.min).toBe("0");
      expect(field.step).toBe("any");
      expect(field.required).toBe(true);
    }

    // Format hints sit above inputs and are linked before any error appears.
    for (const field of fields) {
      const described = field.getAttribute("aria-describedby") ?? "";
      const hintId = described.split(" ")[0]!;
      const hint = form.querySelector<HTMLElement>(`#${hintId}`)!;
      expect(hint).toBeTruthy();
      expect(hint.compareDocumentPosition(field) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    }

    // Blur alone reveals only the interacted field's error.
    await act(() => {
      model.dispatchEvent(new FocusEvent("blur"));
    });
    expect(model.getAttribute("aria-invalid")).toBe("true");
    expect(form.querySelectorAll(".osd-field-error")).toHaveLength(1);
    const modelError = form.querySelector<HTMLElement>(".osd-field-error")!;
    expect(model.getAttribute("aria-describedby")).toContain(modelError.id);
    expect(input.getAttribute("aria-invalid")).toBe("false");
    expect(input.getAttribute("aria-describedby")).not.toContain("err");

    // Submitting an empty form reveals all four errors and does not save.
    await act(async () => {
      submit(form);
    });
    expect(form.querySelectorAll(".osd-field-error")).toHaveLength(4);
    for (const field of fields) {
      expect(field.getAttribute("aria-invalid")).toBe("true");
      const errorId = field.getAttribute("aria-describedby")?.split(" ").at(-1)!;
      expect(form.querySelector(`#${errorId}`)).toBeTruthy();
    }
    expect(savePricing).not.toHaveBeenCalled();

    await act(() => {
      fill(model, "My-Model");
      fill(input, "1.25");
      fill(cached, "0.125");
      fill(output, "10");
    });
    await act(async () => {
      submit(form);
    });
    await vi.waitFor(() => expect(savePricing).toHaveBeenCalledTimes(1));
    expect(savePricing).toHaveBeenCalledWith({
      "gpt-5": { input: 1.25, cached_input: 0.125, output: 10 },
      "my-model": { input: 1.25, cached_input: 0.125, output: 10 },
    });
    await vi.waitFor(() => expect(host.textContent).toContain("自定义价格已保存。"));
    expect(host.querySelectorAll(".osd-field-error")).toHaveLength(0);
  });

  async function saveOnePrice(loadPricing: () => Promise<PricingPayload>) {
    const savePricing = vi.fn(async (custom: PricingPayload["custom_pricing"]) => ({
      default_pricing: {},
      custom_pricing: custom,
    }));
    await act(() => {
      render(
        <UsagePanel
          summary={makeSummary()}
          loadPricing={loadPricing}
          savePricing={savePricing}
          lang="en"
        />,
        host,
      );
    });
    const form = host.querySelector<HTMLFormElement>("form.osd-usage-pricing-form")!;
    await act(() => {
      const values = { model: "new-model", input: "1", cached_input: "0.1", output: "2" };
      for (const [name, value] of Object.entries(values)) {
        fill(form.querySelector<HTMLInputElement>(`input[name='${name}']`)!, value);
      }
    });
    await act(async () => submit(form));
    return savePricing;
  }

  it("does not replace saved prices it could not load", async () => {
    const savePricing = await saveOnePrice(async () => {
      throw new Error("offline");
    });
    await vi.waitFor(() => expect(host.textContent).toContain("Could not save custom pricing"));
    expect(savePricing).not.toHaveBeenCalled();
    // The form keeps what was typed, and can be sent again.
    const model = host.querySelector<HTMLInputElement>("input[name='model']")!;
    expect(model.value).toBe("new-model");
    expect(host.querySelector<HTMLButtonElement>("button[type='submit']")!.disabled).toBe(false);
  });

  it("keeps a price that was added in another window meanwhile", async () => {
    const other = { input: 3, cached_input: 1, output: 4 };
    const lists: PricingPayload["custom_pricing"][] = [{}, { "other-window": other }];
    const savePricing = await saveOnePrice(async () => ({
      default_pricing: {},
      custom_pricing: lists.shift()!,
    }));
    await vi.waitFor(() => expect(savePricing).toHaveBeenCalledTimes(1));
    expect(savePricing).toHaveBeenCalledWith({
      "other-window": other,
      "new-model": { input: 1, cached_input: 0.1, output: 2 },
    });
  });
});

const doctorReport: DoctorReport = {
  ok: true,
  overall: "red",
  lights: [
    {
      id: "model",
      status: "red",
      title_zh: "模型与认证",
      title_en: "Model & Auth",
      detail_zh: "未检测到模型 API Key、已保存的模型配置或 ChatGPT 登录授权。",
      detail_en: "No model API key, saved model profile, or ChatGPT authorization was found.",
      fix_action: "open_model_settings",
    },
    {
      id: "runtime",
      status: "green",
      title_zh: "运行环境",
      title_en: "Runtime",
      detail_zh: "Python 3.12；所需 Python 模块齐全，Rscript 可用。",
      detail_en: "Python 3.12; all requested Python modules are available, and Rscript is available.",
      fix_action: null,
    },
    {
      id: "scholarly",
      status: "yellow",
      title_zh: "学术写作与文献",
      title_en: "Scholarly Tools",
      detail_zh: "PubMed/MCP 文献能力未配置。",
      detail_en: "PubMed/MCP literature readiness: missing.",
      fix_action: "open_mcp_settings",
    },
    {
      id: "storage",
      status: "green",
      title_zh: "存储空间",
      title_en: "Storage",
      detail_zh: "数据目录可写，可用空间 42.0 GB。",
      detail_en: "The data directory is writable with 42.0 GB free.",
      fix_action: null,
    },
  ],
};

describe("EnvDoctorBar", () => {
  it("renders four status pills with icon, text and color status plus an expandable fix tray", async () => {
    const onAction = vi.fn();
    await act(() => {
      render(<EnvDoctorBar report={doctorReport} onAction={onAction} lang="zh" />, host);
    });

    const pills = [...host.querySelectorAll<HTMLButtonElement>(".osd-doctor-pill")];
    expect(pills).toHaveLength(4);
    expect(pills.map((pill) => pill.querySelector(".osd-doctor-label")?.textContent)).toEqual([
      "模型",
      "本地环境",
      "学术工具",
      "存储空间",
    ]);
    expect(pills.map((pill) => pill.dataset.status)).toEqual(["red", "green", "yellow", "green"]);
    expect(pills[0]?.querySelector(".osd-doctor-icon")?.textContent).toBe("×");
    expect(pills[0]?.querySelector(".osd-doctor-status")?.textContent).toBe("异常");
    expect(pills[1]?.querySelector(".osd-doctor-icon")?.textContent).toBe("✓");
    expect(pills[1]?.querySelector(".osd-doctor-status")?.textContent).toBe("正常");
    expect(pills[2]?.querySelector(".osd-doctor-icon")?.textContent).toBe("!");
    expect(pills[2]?.querySelector(".osd-doctor-status")?.textContent).toBe("注意");
    expect(host.textContent).toContain("整体：异常");

    expect(host.querySelector(".osd-doctor-detail")).toBeNull();
    await act(() => {
      pills[0]!.click();
    });
    const detail = host.querySelector<HTMLElement>(".osd-doctor-detail")!;
    expect(detail).toBeTruthy();
    expect(detail.textContent).toContain("模型与认证");
    expect(detail.textContent).toContain(doctorReport.lights[0]!.detail_zh);
    const fix = detail.querySelector<HTMLButtonElement>("[data-fix-action]")!;
    expect(fix.textContent).toBe("打开模型设置");
    await act(() => {
      fix.click();
    });
    expect(onAction).toHaveBeenCalledWith("open_model_settings");

    await act(() => {
      pills[0]!.click();
    });
    expect(host.querySelector(".osd-doctor-detail")).toBeNull();
  });

  it("switches to English labels and details", async () => {
    await act(() => {
      render(<EnvDoctorBar report={doctorReport} lang="en" />, host);
    });
    expect(host.textContent).toContain("Model");
    expect(host.textContent).toContain("Local Runtime");
    expect(host.textContent).toContain("Scholarly Tools");
    expect(host.textContent).toContain("Storage");
    expect(host.textContent).toContain("Error");
    await act(() => {
      host.querySelector<HTMLButtonElement>(".osd-doctor-pill[data-light='scholarly']")!.click();
    });
    expect(host.textContent).toContain(doctorReport.lights[2]!.detail_en);
    expect(host.textContent).toContain("Open scholarly tool settings");
  });

  it("loads a report when none is supplied and refreshes on demand", async () => {
    const refreshed: DoctorReport = {
      overall: "green",
      lights: doctorReport.lights.map((light) => ({
        ...light,
        status: "green",
        fix_action: null,
      })),
    };
    const loadReport = vi.fn(async () => refreshed);
    await act(() => {
      render(<EnvDoctorBar loadReport={loadReport} lang="zh" />, host);
    });
    await vi.waitFor(() => expect(loadReport).toHaveBeenCalledTimes(1));
    await vi.waitFor(() => expect(host.querySelectorAll(".osd-doctor-pill")).toHaveLength(4));

    const refresh = buttonByText(host, "刷新");
    await act(async () => {
      refresh.click();
    });
    await vi.waitFor(() => expect(loadReport).toHaveBeenCalledTimes(2));
    await vi.waitFor(() => expect(host.querySelector(".osd-doctor-bar")?.getAttribute("data-overall")).toBe("green"));
  });
});

const translatedError: TranslatedError = {
  ok: true,
  code: "missing_python_module",
  title_zh: "缺少 Python 依赖包",
  title_en: "Missing Python package",
  explanation_zh: "当前 Python 环境未安装代码所需的依赖包。请在隔离环境或环境向导中安装后重试。",
  explanation_en: "A Python package required by the code is not installed in the current environment.",
  message: "当前 Python 环境未安装代码所需的依赖包。请在隔离环境或环境向导中安装后重试。",
  actions: [
    {
      id: "install_python_module",
      label_zh: "安装到隔离环境",
      label_en: "Install in isolated environment",
      payload: "scanpy",
    },
    {
      id: "open_env_wizard",
      label_zh: "打开环境向导",
      label_en: "Open Environment Wizard",
      payload: null,
    },
  ],
  raw_excerpt: "ModuleNotFoundError: No module named 'scanpy'",
};

describe("FriendlyErrorBanner", () => {
  it("renders localized title, explanation, recovery actions, dismiss and raw details", async () => {
    const onAction = vi.fn();
    const onDismiss = vi.fn();
    await act(() => {
      render(
        <FriendlyErrorBanner
          error={translatedError}
          onAction={onAction}
          onDismiss={onDismiss}
          lang="zh"
        />,
        host,
      );
    });

    const banner = host.querySelector<HTMLElement>("[role='alert']")!;
    expect(banner).toBeTruthy();
    expect(banner.textContent).toContain("缺少 Python 依赖包");
    expect(banner.textContent).toContain("当前 Python 环境未安装代码所需的依赖包。");

    const actions = [...banner.querySelectorAll<HTMLButtonElement>("[data-action-id]")];
    expect(actions.map((item) => item.textContent)).toEqual(["安装到隔离环境", "打开环境向导"]);
    await act(() => {
      actions[0]!.click();
    });
    expect(onAction).toHaveBeenCalledWith(translatedError.actions[0]);
    expect(onAction.mock.calls[0]![0]).toEqual(translatedError.actions[0] as ErrorRecoveryAction);

    await act(() => {
      buttonByText(banner, "忽略").click();
    });
    expect(onDismiss).toHaveBeenCalledTimes(1);

    const details = banner.querySelector<HTMLDetailsElement>("details.osd-error-raw")!;
    expect(details.open).toBe(false);
    expect(details.querySelector("summary")?.textContent).toBe("查看原始错误");
    expect(details.querySelector("pre")?.textContent).toContain("ModuleNotFoundError: No module named 'scanpy'");
  });

  it("renders English recovery copy and nothing for a missing error", async () => {
    await act(() => {
      render(<FriendlyErrorBanner error={translatedError} lang="en" />, host);
    });
    expect(host.textContent).toContain("Missing Python package");
    expect(host.textContent).toContain("A Python package required by the code is not installed");
    expect(host.textContent).toContain("Install in isolated environment");
    expect(host.textContent).toContain("Dismiss");
    expect(host.textContent).toContain("Show original error");

    await act(() => {
      render(<FriendlyErrorBanner error={null} lang="en" />, host);
    });
    expect(host.textContent).toBe("");
  });
});

describe("team members without admin rights", () => {
  const refuse = async (): Promise<never> => {
    throw new ApiError({ error: "admin only", code: "admin_only" }, 403);
  };

  it("the environment check explains itself instead of reporting a failure", async () => {
    await act(() => {
      render(<EnvDoctorBar loadReport={refuse} lang="en" />, host);
    });
    await vi.waitFor(() => expect(host.textContent).toContain("available to the administrator only"));
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.querySelector("button")).toBeNull();
  });

  it("the usage panel points to the session's own usage and offers nothing that is refused", async () => {
    const close = vi.fn();
    await act(() => {
      render(
        <UsagePanel loadSummary={refuse} loadPricing={async () => pricingFixture} close={close} lang="en" />,
        host,
      );
    });
    await vi.waitFor(() => expect(host.textContent).toContain("available to the administrator only"));
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.querySelector("form")).toBeNull();
    expect([...host.querySelectorAll("button")].map((node) => node.textContent)).toEqual(["Close"]);
  });

  it("any other refusal or failure is still an error that can be retried", async () => {
    for (const error of [new ApiError({ error: "no", code: "forbidden" }, 403), new Error("offline")]) {
      const fail = async (): Promise<never> => { throw error; };
      await act(() => { render(<EnvDoctorBar loadReport={fail} lang="en" />, host); });
      await vi.waitFor(() => expect(host.querySelector('[role="alert"]')).toBeTruthy());
      expect(buttonByText(host, "Refresh").disabled).toBe(false);
      await act(() => { render(<UsagePanel loadSummary={fail} lang="en" />, host); });
      await vi.waitFor(() => expect(host.querySelector('[role="alert"]')).toBeTruthy());
      expect(buttonByText(host, "Today")).toBeTruthy();
      await act(() => { render(null, host); });
    }
  });
});

describe("EnvDoctorBar pills", () => {
  it("are disclosure buttons that only point at a detail that exists", async () => {
    await act(() => {
      render(<EnvDoctorBar report={doctorReport} lang="en" />, host);
    });
    const pills = [...host.querySelectorAll<HTMLButtonElement>(".osd-doctor-pill")];
    const state = () => pills.map((pill) => {
      const id = pill.getAttribute("aria-controls");
      expect(pill.hasAttribute("aria-pressed")).toBe(false);
      if (id) expect(document.getElementById(id)).toBeTruthy();
      return [pill.getAttribute("aria-expanded"), Boolean(id)];
    });
    expect(state()).toEqual([["false", false], ["false", false], ["false", false], ["false", false]]);
    await act(() => pills[1]!.click());
    expect(state()).toEqual([["false", false], ["true", true], ["false", false], ["false", false]]);
  });
});
