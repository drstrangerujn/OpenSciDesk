// @vitest-environment jsdom
import { render } from "preact";
import type { ComponentChildren } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLang, type Lang } from "../../i18n/runtime";
import { HelpFaq, type FaqTopic } from "../../components/onboarding/HelpFaq";
import {
  DataHealthModal,
  type ColumnHealth,
  type DataHealthReport,
  type PiiFinding,
} from "./DataHealthModal";
import {
  DeliverableExportModal,
  type DeliverableExportResult,
} from "./DeliverableExportModal";
import {
  EnvDoctorBar,
  FriendlyErrorBanner,
  type DoctorReport,
  type TranslatedError,
} from "./EnvDoctorBar";
import {
  LabHomeCards,
} from "./LabHomeCards";
import {
  LabMcpTemplatesCard,
  type LabMcpTemplate,
} from "./LabMcpTemplatesCard";
import {
  LabProfileCard,
  type LabProfileBundle,
  type LabProfileImportResult,
} from "./LabProfileCard";
import {
  PlanAutoToggle,
  StaleCellsBanner,
  VariableInspector,
  type InspectedVariable,
} from "./ResearchModeBar";
import {
  ResearchToolkitModal,
  type ToolkitRequest,
  type ToolkitTab,
} from "./ResearchToolkitModal";
import {
  SshBootstrapWizard,
  type EnvCatalog,
  type RemoteEnvProbe,
  type SshDeployInput,
  type SshDeployResult,
} from "./SshBootstrapWizard";
import {
  UsagePanel,
  UsagePill,
  type PricingPayload,
  type SessionUsagePayload,
  type UsageDailyPoint,
  type UsageSummaryPayload,
  type UsageTotals,
} from "./UsagePanel";

const ALLOWED_IPV4 = new Set(["203.0.113.10"]);
const UPSTREAM_CLI_LEAK = /openai4s/i;
const UPSTREAM_PY_CLI_LEAK = /python3\s+-m\s+openai4s/i;
const IPV4_PATTERN = /\b(?:\d{1,3}\.){3}\d{1,3}\b/g;

const SYNTHETIC_RAW_NAME = "SYNTHETIC_RAW_NAME_VALUE_0001";
const SYNTHETIC_RAW_ID = "SYNTHETIC_RAW_ID_VALUE_0002";

const envCatalogFixture: EnvCatalog = {
  mirrors: [{
    id: "official",
    title_zh: "官方源",
    title_en: "Official Upstream Repositories",
    pypi_index_url: "https://pypi.org/simple",
    cran_url: "https://cloud.r-project.org/",
  }],
  presets: [{
    id: "clinical_stats",
    title_zh: "临床统计与论文绘图",
    title_en: "Clinical Statistics & Publication Plotting",
    description_zh: "临床研究常用的统计分析、生存分析、Excel/Word 处理与出版级绘图环境。",
    description_en: "Statistical analysis and plotting for clinical research.",
    estimated_disk_gb: 3,
    python_packages: ["numpy"],
    r_packages: ["survival"],
    python_version: "3.11",
  }],
};

let host: HTMLElement;

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
});

afterEach(async () => {
  await act(() => {
    render(null, host);
  });
  host.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function mountNode(node: ComponentChildren, target: HTMLElement): Promise<void> {
  await act(() => {
    render(node, target);
  });
}

function buttonContaining(root: ParentNode, text: string): HTMLButtonElement {
  const found = [...root.querySelectorAll<HTMLButtonElement>("button")].find((button) =>
    (button.textContent ?? "").includes(text),
  );
  if (!found) throw new Error(`Missing button containing: ${text}`);
  return found;
}

function accessibleLabel(control: Element): string {
  const ariaLabel = control.getAttribute("aria-label")?.trim();
  if (ariaLabel) return ariaLabel;

  const labelledBy = control.getAttribute("aria-labelledby");
  if (labelledBy) {
    const text = labelledBy
      .split(/\s+/)
      .map((id) => control.ownerDocument.getElementById(id)?.textContent?.trim() ?? "")
      .filter(Boolean)
      .join(" ")
      .trim();
    if (text) return text;
  }

  const id = control.getAttribute("id");
  if (id) {
    const labelText = [...control.ownerDocument.querySelectorAll("label")]
      .filter((label) => label.getAttribute("for") === id)
      .map((label) => label.textContent?.trim() ?? "")
      .filter(Boolean)
      .join(" ")
      .trim();
    if (labelText) return labelText;
  }

  const wrapping = control.closest("label");
  if (wrapping) {
    const text = wrapping.textContent?.trim() ?? "";
    if (text) return text;
  }

  return "";
}

function describeControl(control: Element): string {
  const tag = control.tagName.toLowerCase();
  const type = control.getAttribute("type");
  const name = control.getAttribute("name");
  return `<${tag}${type ? ` type="${type}"` : ""}${name ? ` name="${name}"` : ""}>`;
}

function assertUniversalContracts(root: HTMLElement, label: string): void {
  expect(root.childElementCount, `${label}: mounted tree is empty`).toBeGreaterThan(0);

  for (const button of root.querySelectorAll("button")) {
    const type = button.getAttribute("type");
    expect(
      type === "button" || type === "submit",
      `${label}: <button> "${(button.textContent ?? "").trim()}" must declare type="button" or type="submit"`,
    ).toBe(true);
  }

  for (const dialog of root.querySelectorAll("dialog")) {
    expect(
      dialog.getAttribute("role"),
      `${label}: native <dialog> must not set role="dialog"`,
    ).not.toBe("dialog");
    expect(
      dialog.hasAttribute("aria-modal"),
      `${label}: native <dialog> must not set aria-modal`,
    ).toBe(false);

    const labelledBy = dialog.getAttribute("aria-labelledby");
    expect(labelledBy, `${label}: <dialog> must set aria-labelledby`).toBeTruthy();
    const labelText = labelledBy!
      .split(/\s+/)
      .filter(Boolean)
      .map((id) => root.querySelector(`[id="${id}"]`)?.textContent?.trim() ?? "")
      .join(" ")
      .trim();
    expect(
      labelText.length,
      `${label}: <dialog> aria-labelledby must resolve to non-empty text`,
    ).toBeGreaterThan(0);
  }

  for (const table of root.querySelectorAll("table")) {
    const caption = table.querySelector("caption");
    expect(caption, `${label}: <table> must contain a <caption>`).not.toBeNull();
    expect(
      caption!.textContent?.trim().length ?? 0,
      `${label}: <caption> must have text`,
    ).toBeGreaterThan(0);

    const scopedHeaders = table.querySelectorAll('th[scope="col"], th[scope="row"]');
    expect(
      scopedHeaders.length,
      `${label}: <table> must use <th scope="col"> or <th scope="row">`,
    ).toBeGreaterThan(0);

    const wrapper = table.closest('[role="region"][tabindex="0"]');
    expect(
      wrapper,
      `${label}: <table> must sit inside a [role="region"][tabindex="0"] scroll wrapper`,
    ).not.toBeNull();
  }

  for (const control of root.querySelectorAll("input, select, textarea")) {
    if (control.tagName === "INPUT" && (control as HTMLInputElement).type === "hidden") {
      continue;
    }
    expect(
      accessibleLabel(control),
      `${label}: ${describeControl(control)} has no accessible label`,
    ).not.toBe("");
  }

  const renderedText = root.textContent ?? "";
  expect(renderedText, `${label}: upstream CLI leak`).not.toMatch(UPSTREAM_CLI_LEAK);
  expect(renderedText, `${label}: upstream python CLI leak`).not.toMatch(UPSTREAM_PY_CLI_LEAK);

  const ips = [...renderedText.matchAll(IPV4_PATTERN)].map((match) => match[0]);
  const disallowedIps = [...new Set(ips)].filter((ip) => !ALLOWED_IPV4.has(ip));
  expect(
    disallowedIps,
    `${label}: rendered text contains non-RFC5737 IPv4 addresses`,
  ).toEqual([]);
}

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

function summaryFixture(): UsageSummaryPayload {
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
      author: bucket(9000),
      reviewer: bucket(3400),
    },
    by_billing_mode: {
      api_key: bucket(12400, { estimated_cost_usd: 0.123456, unpriced_tokens: 2500 }),
    },
    daily_series: [
      daily("2026-12-26", 5000, 0.05),
      daily("2026-12-27", 7400, 0.073456),
    ],
  };
}

function sessionFixture(): SessionUsagePayload {
  return {
    session_id: "session-fixture",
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

const doctorReportFixture: DoctorReport = {
  ok: true,
  overall: "red",
  lights: [
    {
      id: "model",
      status: "red",
      title_zh: "模型与认证",
      title_en: "Model & Auth",
      detail_zh: "未检测到模型配置或登录授权。",
      detail_en: "No model profile or authorization was found.",
      fix_action: "open_model_settings",
    },
    {
      id: "runtime",
      status: "green",
      title_zh: "运行环境",
      title_en: "Runtime",
      detail_zh: "Python 与 Rscript 均可用。",
      detail_en: "Python and Rscript are available.",
      fix_action: null,
    },
    {
      id: "scholarly",
      status: "yellow",
      title_zh: "学术写作与文献",
      title_en: "Scholarly Tools",
      detail_zh: "文献检索工具尚未配置。",
      detail_en: "Literature tools are not configured yet.",
      fix_action: "open_mcp_settings",
    },
    {
      id: "storage",
      status: "green",
      title_zh: "存储空间",
      title_en: "Storage",
      detail_zh: "数据目录可写。",
      detail_en: "The data directory is writable.",
      fix_action: null,
    },
  ],
};

const translatedErrorFixture: TranslatedError = {
  ok: true,
  code: "missing_python_module",
  title_zh: "缺少 Python 依赖包",
  title_en: "Missing Python package",
  explanation_zh: "当前 Python 环境未安装代码所需的依赖包。",
  explanation_en: "A Python package required by the code is not installed.",
  message: "A required Python package is missing.",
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

const profileBundleFixture: LabProfileBundle = {
  format: "openscidesk-lab-profile",
  schema_version: 1,
  name: "Shared Lab Profile",
  description: "Synthetic profile fixture",
  domain_pack_id: "clinical",
  enabled_skills: ["cn-academic-writing"],
};

const profileImportResultFixture: LabProfileImportResult = {
  ok: true,
  summary: {
    name: "Shared Lab Profile",
    description: "Synthetic profile fixture",
    domain_pack_id: "clinical",
    enabled_skills_count: 2,
    has_mcp_presets: false,
    has_writing_profile: true,
  },
  profile: profileBundleFixture,
  stripped_fields: ["mcp_presets[0].secret_field"],
  applied: {
    writing_profile: true,
    domain_pack: false,
    settings: ["osd.lab_profile.active"],
  },
};

const probeFixture = (alias: string): RemoteEnvProbe => ({
  ok: true,
  alias,
  os: "Linux 6.8.0 x86_64",
  cpus: 16,
  cpu_cores: 16,
  mem_mb: 65536,
  ram_gb: 64,
  gpus: [],
  gpu_names: [],
  gpu_count: 0,
  gpu_summary: null,
  gpus_summary: null,
  has_gpu: false,
  python_version: "Python 3.11.8",
  python: "Python 3.11.8",
  python_exe: "/opt/conda/bin/python",
  r_version: "R version 4.4.1",
  r: "R version 4.4.1",
  has_r: true,
  conda_exe: "/opt/conda/bin/conda",
  environments: ["base"],
  has_conda: true,
});

const columnFixture: ColumnHealth[] = [
  {
    name: "group",
    inferred_type: "categorical",
    missing_count: 0,
    missing_pct: 0,
    unique_count: 2,
    min: null,
    max: null,
    median: null,
  },
  {
    name: "age",
    inferred_type: "integer",
    missing_count: 1,
    missing_pct: 2.5,
    unique_count: 40,
    min: 18,
    max: 85,
    median: 54,
  },
];

function cleanHealthReport(): DataHealthReport {
  return {
    kind: "table",
    size_bytes: 2048,
    encoding: "utf-8-sig",
    delimiter: ",",
    row_count: 40,
    sampled: false,
    col_count: 2,
    missing_cells_pct: 1.25,
    duplicate_rows_sampled: 0,
    columns: columnFixture,
    warnings: [],
    pii: {
      has_pii: false,
      risk_level: "none",
      scanned_rows: 40,
      findings: [],
      warning_zh: "未检测到明显个人身份信息。",
      warning_en: "No obvious personal identifying information detected.",
    },
  };
}

function highPiiHealthReport(): DataHealthReport {
  const findings: Array<PiiFinding & { raw_value: string }> = [
    {
      column: "patient_name",
      categories: ["patient_name"],
      match_count: 12,
      sample_masked: "S***",
      raw_value: SYNTHETIC_RAW_NAME,
    },
    {
      column: "patient_id",
      categories: ["prc_national_id"],
      match_count: 12,
      sample_masked: "9999**********0000",
      raw_value: SYNTHETIC_RAW_ID,
    },
  ];
  return {
    kind: "table",
    size_bytes: 1536,
    encoding: "gb18030",
    delimiter: ",",
    row_count: 120,
    sampled: false,
    col_count: 4,
    missing_cells_pct: 2.5,
    duplicate_rows_sampled: 3,
    columns: [
      {
        name: "patient_name",
        inferred_type: "text",
        missing_count: 0,
        missing_pct: 0,
        unique_count: 120,
        min: null,
        max: null,
        median: null,
      },
      {
        name: "patient_id",
        inferred_type: "text",
        missing_count: 1,
        missing_pct: 0.83,
        unique_count: 119,
        min: null,
        max: null,
        median: null,
      },
      ...columnFixture,
    ],
    warnings: ["Synthetic warning: column 'group' is constant."],
    pii: {
      has_pii: true,
      risk_level: "high",
      scanned_rows: 120,
      findings,
      warning_zh: "检测到高风险个人身份信息，请先在工作区本地匿名化后再继续。",
      warning_en: "High-risk personal identifying information detected. Anonymize locally before sharing.",
    },
  };
}

const deliverableResultFixture: DeliverableExportResult = {
  out_dir: "/workspace/deliverables/out",
  zip_path: "/workspace/deliverables/out.zip",
  manifest_path: "/workspace/deliverables/out/MANIFEST.json",
  file_count: 3,
  warnings: ["Low PNG DPI (<300 DPI): figures/panel.png (72 DPI)"],
  methods_detected: {
    packages: ["scipy.stats"],
    tests: ["mannwhitneyu"],
    languages: ["Python"],
    markdown: "# methods draft",
  },
};

const variablesFixture: InspectedVariable[] = [
  {
    name: "age",
    kind: "numeric",
    shape: "120 × 1",
    missing_pct: 1.5,
    memory_mb: 0.012,
    preview_columns: [
      { name: "age", dtype: "float64", missing_pct: 1.5, sample: "58.0" },
    ],
  },
  {
    name: "cohort",
    kind: "categorical",
    shape: "120 × 1",
    missing_pct: 0,
    memory_mb: 0.02,
    preview_columns: [
      { name: "cohort", dtype: "category", missing_pct: 0, sample: "control" },
    ],
  },
];

const mcpTemplatesFixture: LabMcpTemplate[] = [
  {
    id: "pubverify",
    title_zh: "PubVerify 引文核验",
    title_en: "PubVerify Citation Verification",
    description_zh: "核验引文元数据。",
    description_en: "Verify citation metadata.",
    category: "literature",
    transport: "stdio",
    command: "uvx",
    args: ["pubverify-mcp"],
    requires_api_key: false,
    optional_env_keys: ["SAMPLE_ENV_KEY"],
  },
];

const ALL_FAQ_TOPICS: FaqTopic[] = [
  "plan",
  "models",
  "updates",
  "install",
  "usage",
  "env",
  "ssh",
  "privacy",
  "writing",
];

interface ContractCase {
  name: string;
  lang: Lang;
  mount: (root: HTMLElement, lang: Lang) => Promise<void>;
}

const contractCases: ContractCase[] = [];

for (const lang of ["zh", "en"] as const) {
  contractCases.push(
    {
      name: "UsagePill",
      lang,
      mount: async (root, activeLang) => {
        await mountNode(
          <UsagePill
            sessionId="session-fixture"
            data={sessionFixture()}
            onOpenPanel={vi.fn()}
            lang={activeLang}
          />,
          root,
        );
      },
    },
    {
      name: "UsagePanel",
      lang,
      mount: async (root, activeLang) => {
        const loadPricing = vi.fn(async () => pricingFixture);
        await mountNode(
          <UsagePanel
            summary={summaryFixture()}
            loadPricing={loadPricing}
            savePricing={vi.fn(async () => undefined)}
            close={vi.fn()}
            lang={activeLang}
          />,
          root,
        );
        await vi.waitFor(() => expect(root.textContent).toContain("gpt-5"));
      },
    },
    {
      name: "EnvDoctorBar",
      lang,
      mount: async (root, activeLang) => {
        await mountNode(
          <EnvDoctorBar
            report={doctorReportFixture}
            onAction={vi.fn()}
            lang={activeLang}
          />,
          root,
        );
        const pill = root.querySelector<HTMLButtonElement>(".osd-doctor-pill");
        expect(pill, "EnvDoctorBar should render status pills").not.toBeNull();
        await act(() => {
          pill!.click();
        });
      },
    },
    {
      name: "FriendlyErrorBanner",
      lang,
      mount: async (root, activeLang) => {
        await mountNode(
          <FriendlyErrorBanner
            error={translatedErrorFixture}
            onAction={vi.fn()}
            onDismiss={vi.fn()}
            lang={activeLang}
          />,
          root,
        );
      },
    },
    {
      name: "LabProfileCard",
      lang,
      mount: async (root, activeLang) => {
        await mountNode(
          <LabProfileCard
            onExport={async () => profileBundleFixture}
            onImport={async () => profileImportResultFixture}
            writingPresetStatus={{
              bundled_skill: {
                skill_md: true,
                cn_writing_check: true,
                humanizer_check: true,
                references: true,
                complete: true,
              },
              current_profile: { default_tone: "academic" },
              active: true,
            }}
            onApplyWritingPreset={async () => undefined}
            lang={activeLang}
          />,
          root,
        );
        const pasteToggle = buttonContaining(
          root,
          activeLang === "en" ? "Paste JSON" : "粘贴 JSON 内容",
        );
        await act(() => {
          pasteToggle.click();
        });
      },
    },
    {
      name: "SshBootstrapWizard (SSH tab)",
      lang,
      mount: async (root, activeLang) => {
        await mountNode(
          <SshBootstrapWizard
            onDeploy={async (input: SshDeployInput): Promise<SshDeployResult> => ({
              ok: true,
              alias: input.alias,
              hostname: input.hostname,
              user: input.user,
              port: input.port,
              key_deployed: true,
              passwordless_verified: true,
              detail: "Synthetic deploy result.",
            })}
            onProbe={async (alias) => probeFixture(alias)}
            onInstallPreset={async () => ({ ok: true })}
            loadCatalog={async () => envCatalogFixture}
            lang={activeLang}
          />,
          root,
        );
      },
    },
    {
      name: "SshBootstrapWizard (Local tab)",
      lang,
      mount: async (root, activeLang) => {
        await mountNode(
          <SshBootstrapWizard
            onDeploy={async (input: SshDeployInput): Promise<SshDeployResult> => ({
              ok: true,
              alias: input.alias,
              hostname: input.hostname,
              user: input.user,
              port: input.port,
              key_deployed: true,
              passwordless_verified: true,
              detail: "Synthetic deploy result.",
            })}
            onProbe={async (alias) => probeFixture(alias)}
            onInstallPreset={async () => ({ ok: true })}
            loadCatalog={async () => envCatalogFixture}
            lang={activeLang}
          />,
          root,
        );
        const tabs = root.querySelectorAll<HTMLButtonElement>('[role="tab"]');
        expect(tabs.length, "SshBootstrapWizard should render two setup tabs").toBe(2);
        await act(() => {
          tabs[1]!.click();
        });
      },
    },
    {
      name: "DataHealthModal (clean CSV)",
      lang,
      mount: async (root, activeLang) => {
        await mountNode(
          <DataHealthModal
            open
            filename="clean.csv"
            report={cleanHealthReport()}
            onAnonymizeAndProceed={vi.fn()}
            onProceedRaw={vi.fn()}
            onCancel={vi.fn()}
            lang={activeLang}
          />,
          root,
        );
      },
    },
    {
      name: "DataHealthModal (high-risk PII)",
      lang,
      mount: async (root, activeLang) => {
        await mountNode(
          <DataHealthModal
            open
            filename="synthetic-records.csv"
            report={highPiiHealthReport()}
            cloudModelActive
            onAnonymizeAndProceed={vi.fn()}
            onProceedRaw={vi.fn()}
            onCancel={vi.fn()}
            lang={activeLang}
          />,
          root,
        );
      },
    },
    {
      name: "DeliverableExportModal",
      lang,
      mount: async (root, activeLang) => {
        await mountNode(
          <DeliverableExportModal
            open
            defaultTitle="Synthetic Deliverable Bundle"
            candidateFigures={["figures/panel.png"]}
            candidateTables={["tables/summary.csv"]}
            result={deliverableResultFixture}
            onExport={vi.fn()}
            onClose={vi.fn()}
            lang={activeLang}
          />,
          root,
        );
      },
    },
    {
      name: "LabHomeCards",
      lang,
      mount: async (root, activeLang) => {
        await mountNode(
          <LabHomeCards onSelectPrompt={vi.fn()} lang={activeLang} />,
          root,
        );
      },
    },
    {
      name: "ResearchToolkitModal (all 6 tabs)",
      lang,
      mount: async (root, activeLang) => {
        const stubRequest: ToolkitRequest = vi.fn(
          async (
            path: string,
          ): Promise<Record<string, unknown>> => {
            if (path === "/journals") {
              return {
                ok: true,
                journals: [
                  {
                    id: "nature",
                    name_zh: "自然（Nature）",
                    name_en: "Nature",
                    single_col_mm: 89,
                    double_col_mm: 183,
                    max_height_mm: 247,
                    min_dpi: { lineart: 1000, combo: 600, photo: 300 },
                    preferred_formats: ["pdf", "svg"],
                    font_policy: {
                      sans_serif_families: ["Arial"],
                      min_font_pt: 5,
                      embed_truetype: true,
                    },
                    palette: ["#000000", "#E69F00"],
                  },
                ],
              };
            }
            if (path === "/repro-audit") {
              return {
                ok: true,
                passed: false,
                language: "python",
                filename: "analysis.py",
                score: 75,
                summary_zh: "发现 1 项风险，评分 75。",
                summary_en: "Found 1 risk; score 75.",
                findings: [
                  {
                    code: "missing_random_seed",
                    severity: "high",
                    line: 2,
                    excerpt: "x = np.random.rand(3)",
                    message_zh: "检测到随机性调用，但未设置随机种子。",
                    message_en: "Stochastic call detected without a fixed seed.",
                    fix_zh: "在脚本开头设置随机种子。",
                    fix_en: "Set a global random seed near the top of the script.",
                  },
                ],
              };
            }
            return { ok: true };
          },
        );
        await mountNode(
          <ResearchToolkitModal
            open
            onClose={vi.fn()}
            request={stubRequest}
            lang={activeLang}
          />,
          root,
        );
        const tabIds: ToolkitTab[] = [
          "sample_size",
          "stat_advisor",
          "journals",
          "checklists",
          "bib_audit",
          "repro",
        ];
        for (const tabId of tabIds) {
          const tab = root.querySelector<HTMLButtonElement>(
            `[role="tab"][id$="-${tabId}"]`,
          );
          expect(tab, `${activeLang}: missing toolkit tab ${tabId}`).not.toBeNull();
          await act(() => {
            tab!.click();
          });
          if (tabId === "journals") {
            await vi.waitFor(() => expect(root.textContent).toContain("Nature"));
          }
          assertUniversalContracts(root, `ResearchToolkitModal:${activeLang}:${tabId}`);
        }

        await act(() => {
          root.querySelector<HTMLButtonElement>('[role="tab"][id$="-repro"]')!.click();
        });
        const source = root.querySelector<HTMLTextAreaElement>(
          'textarea[name$="-source"]',
        )!;
        await act(() => {
          source.value = "import numpy as np\nx = np.random.rand(3)";
          source.dispatchEvent(new Event("input", { bubbles: true }));
        });
        const trigger = buttonContaining(
          root,
          activeLang === "en" ? "Run repro audit" : "运行代码复现体检",
        );
        await act(async () => {
          trigger.click();
          await Promise.resolve();
          await Promise.resolve();
        });
        await vi.waitFor(() =>
          expect(root.querySelector(".osd-table-wrap table")).toBeTruthy(),
        );
        assertUniversalContracts(root, `ResearchToolkitModal:${activeLang}:repro-findings`);
      },
    },
    {
      name: "PlanAutoToggle",
      lang,
      mount: async (root, activeLang) => {
        await mountNode(
          <PlanAutoToggle mode="plan" onChange={vi.fn()} lang={activeLang} />,
          root,
        );
      },
    },
    {
      name: "StaleCellsBanner",
      lang,
      mount: async (root, activeLang) => {
        await mountNode(
          <StaleCellsBanner
            staleCellIds={["cell-1", "cell-2"]}
            onRerunAffected={vi.fn()}
            lang={activeLang}
          />,
          root,
        );
      },
    },
    {
      name: "VariableInspector",
      lang,
      mount: async (root, activeLang) => {
        await mountNode(
          <VariableInspector
            variables={variablesFixture}
            onInspect={vi.fn()}
            lang={activeLang}
          />,
          root,
        );
        const toggle = root.querySelector<HTMLButtonElement>(".osd-variable-toggle");
        expect(toggle, "VariableInspector should render a column toggle").not.toBeNull();
        await act(() => {
          toggle!.click();
        });
      },
    },
    {
      name: "LabMcpTemplatesCard",
      lang,
      mount: async (root, activeLang) => {
        await mountNode(
          <LabMcpTemplatesCard
            loadTemplates={async () => ({
              ok: true,
              templates: mcpTemplatesFixture,
              categories: ["literature"],
            })}
            exportConfig={async () => ({
              ok: true,
              config: { mcpServers: { pubverify: { command: "uvx", args: ["pubverify-mcp"] } } },
            })}
            lang={activeLang}
          />,
          root,
        );
        await vi.waitFor(() =>
          expect(root.textContent).toContain(
            activeLang === "en" ? "PubVerify Citation Verification" : "PubVerify 引文核验",
          ),
        );
      },
    },
    {
      name: "HelpFaq (all 9 topics)",
      lang,
      mount: async (root, activeLang) => {
        await setLang(activeLang);
        await mountNode(<HelpFaq topics={ALL_FAQ_TOPICS} />, root);
      },
    },
  );
}

describe("v0.6.0 accessibility, clean-copy, and security contracts", () => {
  for (const contractCase of contractCases) {
    it(`${contractCase.name} [${contractCase.lang}] satisfies universal contracts`, async () => {
      await contractCase.mount(host, contractCase.lang);
      assertUniversalContracts(host, `${contractCase.name}:${contractCase.lang}`);
    });
  }

  it("keeps DataHealthModal PII samples masked and never leaks synthetic raw values", async () => {
    for (const lang of ["zh", "en"] as const) {
      await mountNode(
        <DataHealthModal
          open
          filename="synthetic-records.csv"
          report={highPiiHealthReport()}
          cloudModelActive
          onAnonymizeAndProceed={vi.fn()}
          onProceedRaw={vi.fn()}
          onCancel={vi.fn()}
          lang={lang}
        />,
        host,
      );
      const text = host.textContent ?? "";
      const html = host.innerHTML;
      expect(text).toContain("S***");
      expect(text).toContain("9999**********0000");
      expect(text).not.toContain(SYNTHETIC_RAW_NAME);
      expect(text).not.toContain(SYNTHETIC_RAW_ID);
      expect(html).not.toContain(SYNTHETIC_RAW_NAME);
      expect(html).not.toContain(SYNTHETIC_RAW_ID);
      await act(() => {
        render(null, host);
      });
    }
  });

  it("masks the SshBootstrapWizard one-time password field and starts valid", async () => {
    for (const lang of ["zh", "en"] as const) {
      await mountNode(
        <SshBootstrapWizard
          onDeploy={async (input: SshDeployInput): Promise<SshDeployResult> => ({
            ok: true,
            alias: input.alias,
            hostname: input.hostname,
            user: input.user,
            port: input.port,
            key_deployed: true,
            passwordless_verified: true,
            detail: "Synthetic deploy result.",
          })}
          onProbe={async (alias) => probeFixture(alias)}
          onInstallPreset={async () => ({ ok: true })}
          loadCatalog={async () => envCatalogFixture}
          lang={lang}
        />,
        host,
      );
      const password = host.querySelector<HTMLInputElement>('input[name="password"]');
      expect(password, `${lang}: password input should exist`).not.toBeNull();
      expect(password!.type).toBe("password");
      expect(password!.getAttribute("aria-invalid")).toBe("false");
      await act(() => {
        render(null, host);
      });
    }
  });

  it("renders all nine HelpFaq topics in both Chinese and English", async () => {
    for (const lang of ["zh", "en"] as const) {
      await setLang(lang);
      await mountNode(<HelpFaq topics={ALL_FAQ_TOPICS} />, host);
      const items = [...host.querySelectorAll<HTMLDetailsElement>("[data-faq-topic]")];
      expect(items.map((item) => item.dataset.faqTopic)).toEqual(ALL_FAQ_TOPICS);
      for (const item of items) {
        expect(item.querySelector("summary")?.textContent?.trim()).toBeTruthy();
        expect(item.querySelector(".osd-faq-body")?.textContent?.trim()).toBeTruthy();
      }
      assertUniversalContracts(host, `HelpFaq:${lang}`);
      await act(() => {
        render(null, host);
      });
    }
  });
});
