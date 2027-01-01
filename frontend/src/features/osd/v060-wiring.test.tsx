// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { currentId, project } from "../../stores/session";
import { artifacts, artifactsFrameId } from "../../stores/artifacts";
import { activeTab, dock } from "../../stores/ui";
import { resetStoreFields } from "../../stores/signal-field";
import { setLang } from "../../i18n/runtime";
import { clearToasts } from "../chrome/toast";
import { setCustomizeExpertMode } from "../customize/state";
import { DualSlotBar } from "./DualSlotBar";
import { LabHomeCards } from "./LabHomeCards";
import { OsdInspector } from "./OsdInspector";
import { osdOverlay, WorkbenchOverlays } from "./WorkbenchOverlays";

const { openCustomizeMock } = vi.hoisted(() => ({
  openCustomizeMock: vi.fn(async (_tab?: string) => undefined),
}));
vi.mock("../customize", () => ({ openCustomize: openCustomizeMock }));

type MockReply = unknown | ((init?: RequestInit, url?: string) => unknown);

function requestUrl(input: unknown): string {
  if (typeof input === "string") return input;
  if (input instanceof URL) return input.href;
  if (input && typeof input === "object" && "url" in input) {
    return String((input as { url?: unknown }).url ?? "");
  }
  return String(input);
}

function mockRoutes(routes: Record<string, MockReply>) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const raw = requestUrl(input);
    const path = raw.replace(/^\/(?:api\/v1(?:\/osd)?|osd|v2)/, "").split("?")[0] ?? "";
    const route = routes[path];
    const value = typeof route === "function"
      ? (route as (init?: RequestInit, url?: string) => unknown)(init, raw)
      : route ?? {};
    if (value instanceof Response) return value;
    return Response.json(value);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function calledUrls(fetchMock: ReturnType<typeof mockRoutes>): string[] {
  return fetchMock.mock.calls.map(([input]) => requestUrl(input));
}

function buttonByText(root: ParentNode, text: string): HTMLButtonElement {
  const found = [...root.querySelectorAll<HTMLButtonElement>("button")].find(
    (node) => node.textContent?.trim() === text,
  );
  if (!found) throw new Error(`Missing button: ${text}`);
  return found;
}

const healthReport = {
  kind: "table",
  size_bytes: 512,
  encoding: "utf-8",
  delimiter: ",",
  row_count: 3,
  sampled: false,
  col_count: 2,
  missing_cells_pct: 0,
  duplicate_rows_sampled: 0,
  columns: [
    {
      name: "name",
      inferred_type: "text",
      missing_count: 0,
      missing_pct: 0,
      unique_count: 3,
      min: null,
      max: null,
      median: null,
    },
  ],
  warnings: [],
  pii: {
    has_pii: true,
    risk_level: "high",
    scanned_rows: 3,
    findings: [
      { column: "name", categories: ["patient_name"], match_count: 3, sample_masked: "张*" },
    ],
    warning_zh: "检测到高风险个人身份信息（PII），请先在工作区本地匿名化后再继续分析。",
    warning_en: "High-risk personal identifying information (PII) detected.",
  },
};

const translatedError = {
  ok: true,
  code: "missing_python_module",
  title_zh: "缺少 Python 依赖包",
  title_en: "Missing Python package",
  explanation_zh: "当前 Python 环境未安装代码所需的依赖包。请在隔离环境或环境向导中安装后重试。",
  explanation_en: "A Python package required by the code is not installed.",
  message: "当前 Python 环境未安装代码所需的依赖包。请在隔离环境或环境向导中安装后重试。",
  actions: [
    {
      id: "open_env_wizard",
      label_zh: "打开环境向导",
      label_en: "Open Environment Wizard",
      payload: null,
    },
    {
      id: "open_model_settings",
      label_zh: "打开模型设置",
      label_en: "Open model settings",
      payload: null,
    },
  ],
  raw_excerpt: "ModuleNotFoundError: No module named 'scanpy'",
};

let root: HTMLElement;

beforeEach(async () => {
  root = document.createElement("div");
  document.body.append(root);
  resetStoreFields();
  setCustomizeExpertMode(false);
  clearToasts();
  document.getElementById("workbench-toast")?.remove();
  openCustomizeMock.mockClear();
  await setLang("zh");
});

afterEach(async () => {
  await act(() => render(null, root));
  clearToasts();
  document.getElementById("workbench-toast")?.remove();
  resetStoreFields();
  setCustomizeExpertMode(false);
  osdOverlay.value = null;
  root.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("v0.6.0 workbench wiring", () => {
  it("shows usage for non-expert sessions, without a second plan switch that nothing reads", async () => {
    currentId.value = "sess-wiring-1";
    const fetchMock = mockRoutes({
      "/models/slots": {
        slots: {
          author_profile_id: "a",
          reviewer_profile_id: "",
          review_mode: "off",
          reviewer_token_ratio_cap: 0.15,
          max_repair_rounds: 2,
        },
        reviewer: null,
      },
      "/usage/session": {
        session_id: "sess-wiring-1",
        input_tokens: 80,
        cached_tokens: 0,
        output_tokens: 40,
        total_tokens: 120,
        event_count: 1,
        estimated_cost_usd: 0.0123,
        unpriced_tokens: 0,
        by_model: {},
        by_role: {},
        by_billing_mode: {},
        daily_series: [],
      },
    });

    await act(() => render(<DualSlotBar />, root));

    await vi.waitFor(() => expect(root.querySelector(".osd-usage-pill")).toBeTruthy());
    await vi.waitFor(() => expect(root.textContent).toContain("120 tokens"));
    // Plan mode belongs to the composer (#plan-toggle, read by send()). A switch
    // here showed "Plan First" while messages ran directly.
    expect(root.querySelector(".osd-plan-auto")).toBeNull();
    expect(root.querySelector('[role="radio"]')).toBeNull();
    expect(root.querySelector(".osd-specialist-pill")).toBeNull();
    expect(root.querySelector('button[popovertarget="osd-review-popover"]')).toBeNull();
    expect(root.querySelector(".osd-async-review-pill")).toBeNull();

    expect(calledUrls(fetchMock).some((url) => url === "/osd/usage/session?session_id=sess-wiring-1")).toBe(true);
  });

  it("opens DataHealthModal from osd:data-health, loads the report, and anonymizes with a toast", async () => {
    const fetchMock = mockRoutes({
      "/preview/data-health": healthReport,
      "/preview/anonymize": {
        ok: true,
        out_path: "/tmp/cohort.anonymized.csv",
        mapping_sha256: "abc123",
        anonymized_columns: ["name"],
        row_count: 3,
        unique_values_mapped: 3,
      },
    });

    await act(() => render(<WorkbenchOverlays />, root));
    const detail = {
      path: "cohort.csv",
      session_id: "sess-dh-1",
      project_id: "proj-dh-1",
      artifact_id: "art-dh-1",
      version_id: "ver-dh-1",
    };
    await act(() => {
      window.dispatchEvent(new CustomEvent("osd:data-health", { detail }));
    });

    await vi.waitFor(() => expect(root.querySelector(".osd-data-health-dialog")).toBeTruthy());
    await vi.waitFor(() => expect(root.textContent).toContain("检测到临床隐私信息"));
    expect(root.textContent).toContain("张*");

    const healthCall = fetchMock.mock.calls.find(([input]) =>
      requestUrl(input).includes("/preview/data-health"),
    );
    expect(healthCall).toBeTruthy();
    const params = new URL(requestUrl(healthCall![0]), "http://localhost").searchParams;
    expect(params.get("path")).toBe("cohort.csv");
    expect(params.get("session_id")).toBe("sess-dh-1");
    expect(params.get("project_id")).toBe("proj-dh-1");
    expect(params.get("artifact_id")).toBe("art-dh-1");
    expect(params.get("version_id")).toBe("ver-dh-1");

    await act(async () => {
      buttonByText(root, "一键本地匿名化后再分析（映射表仅存本机）").click();
    });

    await vi.waitFor(() =>
      expect(calledUrls(fetchMock).some((url) => url.includes("/preview/anonymize"))).toBe(true),
    );
    const anonCall = fetchMock.mock.calls.find(([input]) =>
      requestUrl(input).includes("/preview/anonymize"),
    );
    expect(anonCall?.[1]?.method).toBe("POST");
    expect(JSON.parse(String(anonCall?.[1]?.body))).toEqual({
      session_id: "sess-dh-1",
      path: "cohort.csv",
    });
    await vi.waitFor(() =>
      expect(document.getElementById("workbench-toast")?.textContent).toContain("已在本机完成匿名化"),
    );
    await vi.waitFor(() => expect(root.querySelector(".osd-data-health-dialog")).toBeNull());
  });

  it("translates osd:friendly-error, routes recovery actions, and dismisses the banner", async () => {
    const fetchMock = mockRoutes({ "/doctor/translate-error": translatedError });

    await act(() => render(<WorkbenchOverlays />, root));
    await act(() => {
      window.dispatchEvent(new CustomEvent("osd:friendly-error", {
        detail: { error: "ModuleNotFoundError: No module named 'scanpy'" },
      }));
    });

    await vi.waitFor(() =>
      expect(calledUrls(fetchMock).some((url) => url.includes("/doctor/translate-error"))).toBe(true),
    );
    const translateCall = fetchMock.mock.calls.find(([input]) =>
      requestUrl(input).includes("/doctor/translate-error"),
    );
    expect(translateCall?.[1]?.method).toBe("POST");
    expect(JSON.parse(String(translateCall?.[1]?.body))).toEqual({
      error: "ModuleNotFoundError: No module named 'scanpy'",
      lang: "zh",
    });

    await vi.waitFor(() => expect(root.querySelector(".osd-error-banner")).toBeTruthy());
    expect(root.textContent).toContain("缺少 Python 依赖包");
    const action = root.querySelector<HTMLButtonElement>('.osd-error-banner [data-action-id="open_env_wizard"]');
    expect(action).toBeTruthy();
    await act(() => action!.click());
    expect(openCustomizeMock).toHaveBeenCalledWith("compute");

    await act(() => buttonByText(root.querySelector(".osd-error-banner")!, "忽略").click());
    expect(root.querySelector(".osd-error-banner")).toBeNull();
  });

  it("falls back to the raw error banner when error translation fails", async () => {
    mockRoutes({
      "/doctor/translate-error": () => Response.json({ error: "translation unavailable" }, { status: 500 }),
    });

    await act(() => render(<WorkbenchOverlays />, root));
    await act(() => {
      window.dispatchEvent(new CustomEvent("osd:friendly-error", {
        detail: { error: "Traceback: unexpected kaboom" },
      }));
    });

    await vi.waitFor(() => expect(root.querySelector(".osd-error-banner")).toBeTruthy());
    expect(root.textContent).toContain("操作未能完成");
    expect(root.textContent).toContain("Traceback: unexpected kaboom");
    await act(() => buttonByText(root.querySelector(".osd-error-banner")!, "忽略").click());
    expect(root.querySelector(".osd-error-banner")).toBeNull();
  });

  it("shows Data Health triggers for tabular, matrix and PDF files and dispatches their detail", async () => {
    currentId.value = "sess-insp-1";
    project.value = "proj-insp-1";
    artifactsFrameId.value = "sess-insp-1";
    artifacts.value = [
      {
        id: "art-csv",
        artifact_id: "art-csv",
        filename: "cohort.csv",
        latest_version_id: "v-csv",
        root_frame_id: "sess-insp-1",
        project_id: "proj-insp-1",
        priority: 0,
      },
      {
        id: "art-h5ad",
        artifact_id: "art-h5ad",
        filename: "single_cell.h5ad",
        latest_version_id: "v-h5ad",
        root_frame_id: "sess-insp-1",
        project_id: "proj-insp-1",
        priority: 0,
      },
      {
        id: "art-pdf",
        artifact_id: "art-pdf",
        filename: "paper.pdf",
        latest_version_id: "v-pdf",
        root_frame_id: "sess-insp-1",
        project_id: "proj-insp-1",
        priority: 0,
      },
      {
        id: "art-md",
        artifact_id: "art-md",
        filename: "notes.md",
        latest_version_id: "v-md",
        root_frame_id: "sess-insp-1",
        project_id: "proj-insp-1",
        priority: 0,
      },
    ];
    activeTab.value = "osd-docs";
    dock.value = { open: true, tab: "notebook" };
    mockRoutes({
      "/review/session-latest": { status: "not_reviewed" },
    });

    const seen: unknown[] = [];
    const onHealth = (event: Event) => seen.push((event as CustomEvent).detail);
    window.addEventListener("osd:data-health", onHealth);
    try {
      await act(() => render(<OsdInspector />, root));
      await vi.waitFor(() => expect(root.querySelectorAll(".osd-data-health-trigger")).toHaveLength(3));
      const triggers = [...root.querySelectorAll<HTMLButtonElement>(".osd-data-health-trigger")];
      expect(triggers.map((node) => node.dataset.healthFile)).toEqual([
        "cohort.csv",
        "single_cell.h5ad",
        "paper.pdf",
      ]);
      expect(triggers.every((node) => node.textContent?.trim() === "数据体检")).toBe(true);
      expect(root.querySelector('[data-health-file="notes.md"]')).toBeNull();

      for (const trigger of triggers) {
        await act(() => trigger.click());
      }
      expect(seen).toEqual([
        {
          path: "cohort.csv",
          session_id: "sess-insp-1",
          project_id: "proj-insp-1",
          artifact_id: "art-csv",
          version_id: "v-csv",
        },
        {
          path: "single_cell.h5ad",
          session_id: "sess-insp-1",
          project_id: "proj-insp-1",
          artifact_id: "art-h5ad",
          version_id: "v-h5ad",
        },
        {
          path: "paper.pdf",
          session_id: "sess-insp-1",
          project_id: "proj-insp-1",
          artifact_id: "art-pdf",
          version_id: "v-pdf",
        },
      ]);
    } finally {
      window.removeEventListener("osd:data-health", onHealth);
    }
  });

  it("dispatches osd:research-toolkit from the lab home trigger", async () => {
    const events: unknown[] = [];
    const onToolkit = (event: Event) => events.push((event as CustomEvent).detail);
    window.addEventListener("osd:research-toolkit", onToolkit);
    try {
      await act(() =>
        render(
          <LabHomeCards
            onSelectPrompt={vi.fn()}
            lang="zh"
          />,
          root,
        ),
      );
      const trigger = root.querySelector<HTMLButtonElement>(".osd-toolkit-trigger");
      expect(trigger).toBeTruthy();
      expect(trigger!.getAttribute("type")).toBe("button");
      expect(trigger!.textContent?.trim()).toBe("科研工具箱（离线零 Token）");

      await act(() => trigger!.click());
      expect(events).toEqual([{}]);

      await act(() =>
        render(<LabHomeCards onSelectPrompt={vi.fn()} lang="en" />, root),
      );
      const englishTrigger = root.querySelector<HTMLButtonElement>(".osd-toolkit-trigger");
      expect(englishTrigger!.textContent?.trim()).toBe(
        "Research Toolkit (Offline · 0 tokens)",
      );
      await act(() => englishTrigger!.click());
      expect(events).toEqual([{}, {}]);
    } finally {
      window.removeEventListener("osd:research-toolkit", onToolkit);
    }
  });

  it("opens the research toolkit from osd:research-toolkit and osd:overlay and closes cleanly", async () => {
    await act(() => render(<WorkbenchOverlays />, root));

    await act(() => {
      window.dispatchEvent(
        new CustomEvent("osd:research-toolkit", { detail: { tab: "repro" } }),
      );
    });
    await vi.waitFor(() => expect(root.querySelector("dialog.osd-dialog")).toBeTruthy());
    expect(root.querySelector("h2")?.textContent).toBe("科研工具箱");
    await vi.waitFor(() =>
      expect(
        root.querySelector('[role="tab"][aria-selected="true"]')?.textContent?.trim(),
      ).toBe("代码复现体检"),
    );

    const headerClose = root.querySelector<HTMLButtonElement>(".osd-dialog-head button")!;
    expect(headerClose.getAttribute("type")).toBe("button");
    await act(() => headerClose.click());
    await vi.waitFor(() => expect(root.querySelector("dialog.osd-dialog")).toBeNull());
    expect(osdOverlay.value).toBeNull();

    await act(() => {
      window.dispatchEvent(
        new CustomEvent("osd:research-toolkit", { detail: { tab: "not-a-tab" } }),
      );
    });
    await vi.waitFor(() => expect(root.querySelector("dialog.osd-dialog")).toBeTruthy());
    await vi.waitFor(() =>
      expect(
        root.querySelector('[role="tab"][aria-selected="true"]')?.textContent?.trim(),
      ).toBe("样本量计算"),
    );
    await act(() => buttonByText(root, "关闭").click());
    await vi.waitFor(() => expect(root.querySelector("dialog.osd-dialog")).toBeNull());

    await act(() => {
      window.dispatchEvent(new CustomEvent("osd:overlay", { detail: "toolkit" }));
    });
    await vi.waitFor(() => expect(root.querySelector("dialog.osd-dialog")).toBeTruthy());
    expect(
      root.querySelector('[role="tab"][aria-selected="true"]')?.textContent?.trim(),
    ).toBe("样本量计算");

    await act(() => {
      window.dispatchEvent(new CustomEvent("osd:overlay", { detail: null }));
    });
    await vi.waitFor(() => expect(root.querySelector("dialog.osd-dialog")).toBeNull());
    expect(osdOverlay.value).toBeNull();
  });

  it("renders the Data Health trigger in English when lang is en", async () => {
    await setLang("en");
    try {
      currentId.value = "sess-insp-2";
      project.value = "proj-insp-2";
      artifactsFrameId.value = "sess-insp-2";
      artifacts.value = [
        {
          id: "art-csv",
          artifact_id: "art-csv",
          filename: "cohort.csv",
          latest_version_id: "v-csv",
          root_frame_id: "sess-insp-2",
          project_id: "proj-insp-2",
          priority: 0,
        },
      ];
      activeTab.value = "osd-docs";
      dock.value = { open: true, tab: "notebook" };
      mockRoutes({ "/review/session-latest": { status: "not_reviewed" } });

      await act(() => render(<OsdInspector />, root));
      await vi.waitFor(() => expect(root.querySelector(".osd-data-health-trigger")).toBeTruthy());
      expect(root.querySelector(".osd-data-health-trigger")?.textContent?.trim()).toBe("Data Health");
    } finally {
      await setLang("zh");
    }
  });
});
