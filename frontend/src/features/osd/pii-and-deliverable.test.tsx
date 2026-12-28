// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  DataHealthModal,
  type DataHealthReport,
  type PiiFinding,
  type ColumnHealth,
} from "./DataHealthModal";
import {
  DeliverableExportModal,
  type DeliverableExportOptions,
  type DeliverableExportResult,
} from "./DeliverableExportModal";

let host: HTMLElement;

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
});

afterEach(async () => {
  await act(() => render(null, host));
  host.remove();
});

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

function assertResponsiveTable(wrap: Element): void {
  expect(wrap.getAttribute("tabindex")).toBe("0");
  expect(wrap.getAttribute("role")).toBe("region");
  const captionId = wrap.getAttribute("aria-labelledby");
  expect(captionId).toBeTruthy();
  expect(wrap.querySelector("table")).toBeTruthy();
  const caption = wrap.querySelector("caption");
  expect(caption?.id).toBe(captionId);
  expect(wrap.querySelectorAll("thead th[scope='col']").length).toBeGreaterThan(0);
  expect(wrap.querySelectorAll("tbody th[scope='row']").length).toBeGreaterThan(0);
}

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

function highPiiReport(): DataHealthReport {
  const findings: Array<PiiFinding & { raw_value: string }> = [
    {
      column: "姓名",
      categories: ["patient_name"],
      match_count: 120,
      sample_masked: "张*",
      raw_value: "张三丰",
    },
    {
      column: "身份证号",
      categories: ["prc_national_id"],
      match_count: 119,
      sample_masked: "1101**********1234",
      raw_value: "110101199001011234",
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
        name: "姓名",
        inferred_type: "text",
        missing_count: 0,
        missing_pct: 0,
        unique_count: 120,
        min: null,
        max: null,
        median: null,
      },
      {
        name: "身份证号",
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
    warnings: [
      "Column 'group' is constant.",
      "2 duplicate data row(s) in the sampled rows.",
    ],
    pii: {
      has_pii: true,
      risk_level: "high",
      scanned_rows: 120,
      findings,
      warning_zh:
        "检测到高风险个人身份信息（PII），请先在工作区本地匿名化后再上传、共享或发送给模型。",
      warning_en:
        "High-risk personal identifying information (PII) detected. Anonymize locally before sharing.",
    },
  };
}

function cleanReport(): DataHealthReport {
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
      warning_zh: "未检测到明显个人身份信息（PII）。",
      warning_en: "No obvious personal identifying information (PII) detected.",
    },
  };
}

describe("DataHealthModal", () => {
  it("highlights high-risk PII, cloud danger, masked samples, autofocus, and callbacks", async () => {
    const onAnonymizeAndProceed = vi.fn();
    const onProceedRaw = vi.fn();
    const onCancel = vi.fn();
    await act(() => {
      render(
        <DataHealthModal
          open
          filename="patients.csv"
          report={highPiiReport()}
          cloudModelActive
          busy={false}
          onAnonymizeAndProceed={onAnonymizeAndProceed}
          onProceedRaw={onProceedRaw}
          onCancel={onCancel}
          lang="zh"
        />,
        host,
      );
    });

    const dialog = assertNativeDialog(host);
    expect(dialog.hasAttribute("open")).toBe(true);
    expect(dialog.querySelector("h2")?.textContent).toBe("数据健康与隐私预检");

    const summary = host.querySelector(".osd-data-health-summary")!;
    expect(summary.textContent).toContain("表格数据");
    expect(summary.textContent).toContain("1.5 KB");
    expect(summary.textContent).toContain("120 行 × 4 列");
    expect(summary.textContent).toContain("gb18030");
    expect(summary.textContent).toContain("2.5%");
    expect(summary.textContent).toContain("3");
    expect(host.textContent).toContain("GB18030/GBK 旧版中文编码");
    expect(host.textContent).toContain("Column 'group' is constant.");

    const alert = host.querySelector('[role="alert"]')!;
    expect(alert).toBeTruthy();
    expect(alert.textContent).toContain("检测到临床隐私信息");
    expect(alert.textContent).toContain("高风险");
    expect(alert.textContent).toContain("当前已启用云端模型 API");
    expect(alert.textContent).toContain("姓名");
    expect(alert.textContent).toContain("身份证号");
    expect(alert.textContent).toContain("张*");
    expect(alert.textContent).toContain("1101**********1234");
    expect(alert.textContent).not.toContain("张三丰");
    expect(alert.textContent).not.toContain("110101199001011234");

    const tables = [...host.querySelectorAll(".osd-table-wrap")];
    expect(tables).toHaveLength(2);
    for (const wrap of tables) assertResponsiveTable(wrap);
    expect(alert.textContent).not.toContain("张三丰");

    const anonymize = button("一键本地匿名化后再分析（映射表仅存本机）");
    const confirmRaw = button("我已确认已脱敏，直接继续");
    const cancel = button("取消");
    expect(anonymize.hasAttribute("autofocus")).toBe(true);
    expect(anonymize.classList.contains("osd-primary")).toBe(true);
    expect(confirmRaw.hasAttribute("autofocus")).toBe(false);
    expect(cancel.hasAttribute("autofocus")).toBe(false);

    await act(() => {
      anonymize.click();
    });
    expect(onAnonymizeAndProceed).toHaveBeenCalledTimes(1);
    await act(() => {
      confirmRaw.click();
    });
    expect(onProceedRaw).toHaveBeenCalledTimes(1);
    await act(() => {
      cancel.click();
    });
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(host.textContent).not.toMatch(/\b(frame|envelope|checkpoint|quarantine)\b/i);
  });

  it("starts directly on clean CSV without a privacy alert", async () => {
    const onAnonymizeAndProceed = vi.fn();
    const onProceedRaw = vi.fn();
    const onCancel = vi.fn();
    await act(() => {
      render(
        <DataHealthModal
          open
          filename="clean.csv"
          report={cleanReport()}
          busy={false}
          onAnonymizeAndProceed={onAnonymizeAndProceed}
          onProceedRaw={onProceedRaw}
          onCancel={onCancel}
          lang="zh"
        />,
        host,
      );
    });

    assertNativeDialog(host);
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.textContent).not.toContain("一键本地匿名化");
    const start = button("开始分析");
    expect(start.hasAttribute("autofocus")).toBe(true);
    expect(start.classList.contains("osd-primary")).toBe(true);
    expect(host.textContent).toContain("2.0 KB");
    expect(host.textContent).toContain("40 行 × 2 列");

    await act(() => {
      start.click();
    });
    expect(onProceedRaw).toHaveBeenCalledTimes(1);
    expect(onAnonymizeAndProceed).not.toHaveBeenCalled();
    await act(() => {
      button("取消").click();
    });
    expect(onCancel).toHaveBeenCalledTimes(1);

    const wraps = [...host.querySelectorAll(".osd-table-wrap")];
    expect(wraps).toHaveLength(1);
    assertResponsiveTable(wraps[0]!);
  });

  it("shows the matrix magic check and hint for .h5ad files", async () => {
    const report: DataHealthReport = {
      kind: "matrix",
      format: "h5ad",
      size_bytes: 5 * 1024 * 1024,
      header_valid: true,
      magic_ok: true,
      hint_zh:
        ".h5ad 是 HDF5/AnnData 矩阵：建议在 Python 中用 scanpy.read_h5ad 按需/抽样读取；大文件请使用远端计算，避免将整表载入本机内存。",
      hint_en:
        ".h5ad is an HDF5/AnnData matrix: read lazily with scanpy.read_h5ad; use remote compute for large files.",
      warnings: [],
    };
    await act(() => {
      render(
        <DataHealthModal
          open
          filename="single_cell.h5ad"
          report={report}
          onAnonymizeAndProceed={vi.fn()}
          onProceedRaw={vi.fn()}
          onCancel={vi.fn()}
          lang="zh"
        />,
        host,
      );
    });

    assertNativeDialog(host);
    expect(host.textContent).toContain("矩阵数据 (.h5ad)");
    expect(host.textContent).toContain("5.0 MB");
    expect(host.textContent).toContain("通过（格式签名匹配）");
    expect(host.textContent).toContain("scanpy.read_h5ad");
    expect(host.querySelectorAll(".osd-table-wrap")).toHaveLength(0);
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(button("开始分析").hasAttribute("autofocus")).toBe(true);
  });

  it("returns null when closed and renders pure English copy when lang is en", async () => {
    const onProceedRaw = vi.fn();
    const props = {
      filename: "cohort.csv",
      report: cleanReport(),
      onAnonymizeAndProceed: vi.fn(),
      onProceedRaw,
      onCancel: vi.fn(),
    };
    await act(() => {
      render(<DataHealthModal open={false} {...props} lang="en" />, host);
    });
    expect(host.querySelector("dialog")).toBeNull();

    await act(() => {
      render(<DataHealthModal open {...props} lang="en" />, host);
    });
    assertNativeDialog(host);
    expect(host.textContent).toContain("Data health and privacy pre-check");
    expect(host.textContent).toContain("Tabular data");
    expect(host.textContent).toContain("Start analysis");
    expect(host.textContent).not.toMatch(/[\u4e00-\u9fff]/);
    expect(host.textContent).not.toMatch(/\b(frame|envelope|checkpoint|quarantine)\b/i);
    await act(() => {
      button("Start analysis").click();
    });
    expect(onProceedRaw).toHaveBeenCalledTimes(1);
  });
});

function sampleResult(): DeliverableExportResult {
  return {
    out_dir: "/home/user/work/out",
    zip_path: "/home/user/work/out.zip",
    manifest_path: "/home/user/work/out/MANIFEST.json",
    file_count: 4,
    warnings: [
      "Low PNG DPI (<300 DPI): figures/umap.png (72 DPI)",
      "PNG has no vector sibling (.pdf/.svg): figures/umap.png",
    ],
    methods_detected: {
      packages: ["scipy.stats", "statsmodels"],
      tests: ["mannwhitneyu", "fdr_bh"],
      languages: ["Python"],
      markdown: "# methods draft",
    },
  };
}

describe("DeliverableExportModal", () => {
  it("toggles options and candidate files, then submits expected options", async () => {
    const onExport = vi.fn<(options: DeliverableExportOptions) => void>();
    const onClose = vi.fn();
    await act(() => {
      render(
        <DeliverableExportModal
          open
          defaultTitle="OA 队列研究"
          candidateFigures={["figures/umap.png", "figures/umap.pdf"]}
          candidateTables={["tables/clinic.csv"]}
          onExport={onExport}
          onClose={onClose}
          lang="zh"
        />,
        host,
      );
    });

    assertNativeDialog(host);
    expect(host.textContent).toContain("01_figures/");
    expect(host.textContent).toContain("矢量 PDF/SVG");
    expect(host.textContent).toContain("300 DPI PNG");
    expect(host.textContent).toContain("02_tables/");
    expect(host.textContent).toContain("Word 三线表");
    expect(host.textContent).toContain(".docx");
    expect(host.textContent).toContain("03_methods/");
    expect(host.textContent).toContain("统计方法草稿");
    expect(host.textContent).toContain("ZIP");

    const titleInput = host.querySelector<HTMLInputElement>('input[name="title"]')!;
    expect(titleInput.value).toBe("OA 队列研究");
    const hint = host.querySelector<HTMLElement>(".osd-field-hint")!;
    expect(hint.textContent).toContain("标题会写入交付包清单");
    const fieldChildren = [...titleInput.parentElement!.children];
    expect(fieldChildren.indexOf(hint)).toBeLessThan(fieldChildren.indexOf(titleInput));

    const includeFigures = host.querySelector<HTMLInputElement>('input[name="includeFigures"]')!;
    const includeTables = host.querySelector<HTMLInputElement>('input[name="includeTables"]')!;
    const includeMethods = host.querySelector<HTMLInputElement>('input[name="includeMethods"]')!;
    const makeZip = host.querySelector<HTMLInputElement>('input[name="makeZip"]')!;
    expect([includeFigures, includeTables, includeMethods, makeZip].every((el) => el.checked)).toBe(
      true,
    );
    const candidateBoxes = [
      ...host.querySelectorAll<HTMLInputElement>('input[name="candidate-file"]'),
    ];
    expect(candidateBoxes.map((el) => el.value)).toEqual([
      "figures/umap.png",
      "figures/umap.pdf",
      "tables/clinic.csv",
    ]);
    expect(candidateBoxes.every((el) => el.checked)).toBe(true);

    await act(() => {
      titleInput.value = "OA 研究交付";
      titleInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(() => {
      includeTables.click();
    });
    await act(() => {
      makeZip.click();
    });
    const clinicBox = candidateBoxes.find((el) => el.value === "tables/clinic.csv")!;
    await act(() => {
      clinicBox.click();
    });
    expect(includeTables.checked).toBe(false);
    expect(makeZip.checked).toBe(false);
    expect(clinicBox.checked).toBe(false);

    const form = host.querySelector("form")!;
    await act(() => {
      form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    expect(onExport).toHaveBeenCalledTimes(1);
    expect(onExport).toHaveBeenCalledWith({
      title: "OA 研究交付",
      includeFigures: true,
      includeTables: false,
      includeMethods: true,
      makeZip: false,
      selectedFiles: ["figures/umap.png", "figures/umap.pdf"],
    });
  });

  it("renders result paths, detected methods, and DPI/vector warnings in result state", async () => {
    const onExport = vi.fn();
    const onClose = vi.fn();
    await act(() => {
      render(
        <DeliverableExportModal
          open
          defaultTitle="OA 队列研究"
          busy={false}
          result={sampleResult()}
          onExport={onExport}
          onClose={onClose}
          lang="zh"
        />,
        host,
      );
    });

    const status = host.querySelector('[role="status"]')!;
    expect(status).toBeTruthy();
    expect(status.textContent).toContain("交付包已生成");
    expect(status.textContent).toContain("4");
    expect(status.textContent).toContain("/home/user/work/out");
    expect(status.textContent).toContain("/home/user/work/out.zip");
    expect(status.textContent).toContain("/home/user/work/out/MANIFEST.json");
    expect(status.textContent).toContain("scipy.stats");
    expect(status.textContent).toContain("statsmodels");
    expect(status.textContent).toContain("mannwhitneyu");
    expect(status.textContent).toContain("fdr_bh");
    expect(status.textContent).toContain("Python");
    expect(status.textContent).toContain("Low PNG DPI (<300 DPI)");
    expect(status.textContent).toContain("no vector sibling");
    expect(host.querySelectorAll(".osd-export-warnings li")).toHaveLength(2);
    expect(host.querySelector('button[type="submit"]')!.hasAttribute("autofocus")).toBe(true);
  });

  it("calls onClose from close controls and cancel, resets returnValue, and renders errors", async () => {
    const onClose = vi.fn();
    await act(() => {
      render(
        <DeliverableExportModal
          open
          defaultTitle="研究交付"
          error="导出失败：权限不足"
          busy
          onExport={vi.fn()}
          onClose={onClose}
          lang="zh"
        />,
        host,
      );
    });

    const dialog = assertNativeDialog(host);
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("导出失败：权限不足");
    expect(host.textContent).toContain("正在生成交付包");
    expect(host.querySelector<HTMLButtonElement>('button[type="submit"]')!.disabled).toBe(true);

    const headerClose = host.querySelector<HTMLButtonElement>(".osd-dialog-head button")!;
    await act(() => {
      headerClose.click();
    });
    expect(onClose).toHaveBeenCalledTimes(1);

    const footerClose = button("关闭");
    await act(() => {
      footerClose.click();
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
      await act(() => {
        render(
          <DeliverableExportModal
            open
            defaultTitle="研究交付"
            onExport={vi.fn()}
            onClose={vi.fn()}
            lang="zh"
          />,
          host,
        );
      });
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

  it("returns null when closed", async () => {
    await act(() => {
      render(
        <DeliverableExportModal
          open={false}
          defaultTitle="研究交付"
          onExport={vi.fn()}
          onClose={vi.fn()}
          lang="zh"
        />,
        host,
      );
    });
    expect(host.querySelector("dialog")).toBeNull();
  });
});
