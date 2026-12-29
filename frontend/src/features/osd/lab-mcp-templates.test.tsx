// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import {
  LabMcpTemplatesCard,
  type LabMcpExportRequest,
  type LabMcpTemplate,
  type LabMcpTemplatesResponse,
} from "./LabMcpTemplatesCard";

let root: HTMLElement;
const blobs: Blob[] = [];

beforeAll(() => {
  Object.defineProperty(URL, "createObjectURL", {
    configurable: true,
    writable: true,
    value: vi.fn((blob: Blob) => {
      blobs.push(blob);
      return "blob:osd-lab-mcp-test";
    }),
  });
  Object.defineProperty(URL, "revokeObjectURL", {
    configurable: true,
    writable: true,
    value: vi.fn(),
  });
});

beforeEach(() => {
  root = document.createElement("div");
  document.body.append(root);
  blobs.length = 0;
});

afterEach(async () => {
  await act(() => render(null, root));
  root.remove();
  Reflect.deleteProperty(navigator, "clipboard");
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const TEMPLATES: LabMcpTemplate[] = [
  {
    id: "pubverify",
    title_zh: "PubVerify 引文核验",
    title_en: "PubVerify Citation Verification",
    description_zh: "核验生物医学引文和 DOI 元数据。",
    description_en: "Verify biomedical citations and DOI metadata.",
    category: "literature",
    transport: "stdio",
    command: "uvx",
    args: ["pubverify-mcp"],
    requires_api_key: false,
    optional_env_keys: ["NCBI_API_KEY"],
  },
  {
    id: "biomcp",
    title_zh: "BioMCP 生物医学检索",
    title_en: "BioMCP Biomedical Search",
    description_zh: "生物医学检索工具集。",
    description_en: "Biomedical search toolkit.",
    category: "biomedical",
    transport: "stdio",
    command: "uvx",
    args: ["biomcp-python", "run"],
    requires_api_key: false,
    optional_env_keys: ["NCI_API_KEY"],
  },
  {
    id: "arxiv_scholar",
    title_zh: "arXiv 预印本检索",
    title_en: "arXiv Preprint Search",
    description_zh: "检索并阅读 arXiv 预印本。",
    description_en: "Search and read arXiv preprints.",
    category: "literature",
    transport: "stdio",
    command: "uvx",
    args: ["arxiv-mcp-server"],
    requires_api_key: false,
    optional_env_keys: [],
  },
  {
    id: "fetch_reader",
    title_zh: "学术网页轻量阅读",
    title_en: "Lightweight Academic Web Reader",
    description_zh: "抓取并提取学术网页正文。",
    description_en: "Fetch and extract academic webpage text.",
    category: "utilities",
    transport: "stdio",
    command: "uvx",
    args: ["mcp-server-fetch"],
    requires_api_key: false,
    optional_env_keys: [],
  },
  {
    id: "filesystem_ro",
    title_zh: "本地参考文献库（只读）",
    title_en: "Local Reference Library (Read-Only)",
    description_zh: "本地 PDF 与参考文献目录只读访问。",
    description_en: "Read-only access to a local reference library.",
    category: "utilities",
    transport: "stdio",
    command: "npx",
    args: ["-y", "@modelcontextprotocol/server-filesystem", "<LIBRARY_DIR>"],
    requires_api_key: false,
    optional_env_keys: [],
  },
];

const templatesResponse = (): LabMcpTemplatesResponse => ({
  ok: true,
  templates: TEMPLATES,
  categories: ["biomedical", "literature", "utilities"],
});

function buttonByText(scope: ParentNode, text: string): HTMLButtonElement {
  const found = [...scope.querySelectorAll<HTMLButtonElement>("button")].find((node) =>
    (node.textContent ?? "").includes(text),
  );
  if (!found) throw new Error(`No button containing "${text}"`);
  return found;
}

function checkboxByLabel(label: string): HTMLInputElement {
  const found = [...root.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')].find(
    (node) => node.getAttribute("aria-label") === label,
  );
  if (!found) throw new Error(`No checkbox labelled "${label}"`);
  return found;
}

function toggle(checkbox: HTMLInputElement, checked: boolean) {
  checkbox.checked = checked;
  checkbox.dispatchEvent(new Event("change", { bubbles: true }));
}

function readBlobText(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result ?? ""));
    reader.onerror = () => reject(reader.error ?? new Error("unable to read blob"));
    reader.readAsText(blob);
  });
}

describe("LabMcpTemplatesCard", () => {
  it("loads the five templates, toggles selection, and rejects empty selection", async () => {
    const loadTemplates = vi.fn(async () => templatesResponse());
    const exportConfig = vi.fn(async () => ({
      ok: true,
      config: {
        mcpServers: {
          pubverify: { command: "uvx", args: ["pubverify-mcp"] },
        },
      },
    }));

    await act(() =>
      render(
        <LabMcpTemplatesCard
          lang="zh"
          loadTemplates={loadTemplates}
          exportConfig={exportConfig}
        />,
        root,
      ),
    );

    await vi.waitFor(() => expect(root.textContent).toContain("PubVerify 引文核验"));
    expect(root.querySelectorAll("[data-template-id]")).toHaveLength(5);
    expect(root.textContent).toContain("BioMCP 生物医学检索");
    expect(root.textContent).toContain("arXiv 预印本检索");
    expect(root.textContent).toContain("学术网页轻量阅读");
    expect(root.textContent).toContain("本地参考文献库（只读）");

    const redact = checkboxByLabel("导出前隐藏密钥值（推荐）");
    expect(redact.checked).toBe(true);

    await act(async () => {
      buttonByText(root, "预览 JSON").click();
    });
    await vi.waitFor(() =>
      expect(root.querySelector('[role="alert"]')?.textContent).toContain("请至少选择一个模板"),
    );
    expect(exportConfig).not.toHaveBeenCalled();

    const pubverify = checkboxByLabel("PubVerify 引文核验");
    await act(async () => {
      toggle(pubverify, true);
    });
    expect(checkboxByLabel("PubVerify 引文核验").checked).toBe(true);

    await act(async () => {
      buttonByText(root, "预览 JSON").click();
    });
    await vi.waitFor(() =>
      expect(exportConfig).toHaveBeenCalledWith({
        template_ids: ["pubverify"],
        env_values: {},
        redact_secrets: true,
      }),
    );
    await vi.waitFor(() =>
      expect(root.querySelector("pre.osd-data")?.textContent).toContain("pubverify-mcp"),
    );
  });

  it("previews, copies, and downloads redacted .mcp.json by default", async () => {
    const requests: LabMcpExportRequest[] = [];
    const exportConfig = vi.fn(async (payload: LabMcpExportRequest) => {
      requests.push(payload);
      return {
        ok: true,
        config: {
          mcpServers: {
            pubverify: {
              command: "uvx",
              args: ["pubverify-mcp"],
              env: {
                NCBI_API_KEY: payload.redact_secrets ? "" : "demo-secret-value",
              },
            },
          },
        },
      };
    });
    const writeText = vi.fn(async (_text: string) => undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    let downloadedName = "";
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function (this: HTMLAnchorElement) {
        downloadedName = this.download;
      });

    await act(() =>
      render(
        <LabMcpTemplatesCard
          lang="zh"
          loadTemplates={vi.fn(async () => templatesResponse())}
          exportConfig={exportConfig}
        />,
        root,
      ),
    );
    await vi.waitFor(() => expect(root.textContent).toContain("PubVerify 引文核验"));

    await act(async () => {
      toggle(checkboxByLabel("PubVerify 引文核验"), true);
    });
    await act(async () => {
      buttonByText(root, "预览 JSON").click();
    });
    await vi.waitFor(() =>
      expect(root.querySelector("pre.osd-data")?.textContent).toContain('"NCBI_API_KEY": ""'),
    );
    expect(requests[0]).toEqual({
      template_ids: ["pubverify"],
      env_values: {},
      redact_secrets: true,
    });
    expect(root.querySelector("pre.osd-data")?.textContent).not.toContain("demo-secret-value");

    const previewText = root.querySelector("pre.osd-data")!.textContent!;
    await act(async () => {
      buttonByText(root, "复制 JSON").click();
    });
    await vi.waitFor(() => expect(writeText).toHaveBeenCalledWith(previewText));
    await vi.waitFor(() =>
      expect(root.textContent).toContain("已复制 JSON 到剪贴板。"),
    );

    await act(async () => {
      buttonByText(root, "下载 .mcp.json").click();
    });
    await vi.waitFor(() => expect(clickSpy).toHaveBeenCalledTimes(1));
    expect(downloadedName).toBe(".mcp.json");
    expect(blobs).toHaveLength(1);
    expect(await readBlobText(blobs[0]!)).toContain('"NCBI_API_KEY": ""');

    await act(async () => {
      toggle(checkboxByLabel("导出前隐藏密钥值（推荐）"), false);
    });
    await act(async () => {
      buttonByText(root, "预览 JSON").click();
    });
    await vi.waitFor(() => expect(requests).toHaveLength(4));
    expect(requests[3]?.redact_secrets).toBe(false);
    await vi.waitFor(() =>
      expect(root.querySelector("pre.osd-data")?.textContent).toContain("demo-secret-value"),
    );
  });

  it("shows load and export errors and retries loading", async () => {
    let attempts = 0;
    const loadTemplates = vi.fn(async () => {
      attempts += 1;
      if (attempts === 1) throw new Error("network down");
      return templatesResponse();
    });
    const exportConfig = vi.fn(async () => {
      throw new Error("export exploded");
    });

    await act(() =>
      render(
        <LabMcpTemplatesCard
          lang="zh"
          loadTemplates={loadTemplates}
          exportConfig={exportConfig}
        />,
        root,
      ),
    );
    await vi.waitFor(() =>
      expect(root.querySelector('[role="alert"]')?.textContent).toContain("network down"),
    );

    await act(async () => {
      buttonByText(root, "重试").click();
    });
    await vi.waitFor(() => expect(root.textContent).toContain("PubVerify 引文核验"));
    expect(loadTemplates).toHaveBeenCalledTimes(2);
    expect(root.querySelector('[role="alert"]')).toBeNull();

    await act(async () => {
      toggle(checkboxByLabel("PubVerify 引文核验"), true);
    });
    await act(async () => {
      buttonByText(root, "预览 JSON").click();
    });
    await vi.waitFor(() =>
      expect(root.querySelector('[role="alert"]')?.textContent).toContain("export exploded"),
    );
  });

  it("renders bilingual copy for English and Chinese", async () => {
    const loadTemplates = vi.fn(async () => templatesResponse());

    await act(() =>
      render(
        <LabMcpTemplatesCard lang="en" loadTemplates={loadTemplates} />,
        root,
      ),
    );
    await vi.waitFor(() =>
      expect(root.textContent).toContain("PubVerify Citation Verification"),
    );
    expect(root.textContent).toContain("Lab MCP Templates");
    expect(root.textContent).toContain("Verify biomedical citations and DOI metadata.");
    expect(root.textContent).toContain("Literature");
    expect(root.textContent).toContain("Optional environment variables: NCBI_API_KEY");
    expect(buttonByText(root, "Preview JSON")).toBeTruthy();
    expect(buttonByText(root, "Copy JSON")).toBeTruthy();
    expect(buttonByText(root, "Download .mcp.json")).toBeTruthy();
    expect(checkboxByLabel("Hide secret values before export (recommended)").checked).toBe(true);
    expect(root.textContent).not.toContain("PubVerify 引文核验");

    await act(() => render(null, root));
    await act(() =>
      render(<LabMcpTemplatesCard lang="zh" loadTemplates={loadTemplates} />, root),
    );
    await vi.waitFor(() => expect(root.textContent).toContain("PubVerify 引文核验"));
    expect(root.textContent).toContain("实验室 MCP 模板");
    expect(root.textContent).toContain("核验生物医学引文和 DOI 元数据。");
    expect(buttonByText(root, "下载 .mcp.json")).toBeTruthy();
  });

  it("uses same-origin intake endpoints by default", async () => {
    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      if (input === "/api/v1/osd/mcp/lab-templates") {
        return Response.json(templatesResponse());
      }
      if (input === "/api/v1/osd/mcp/lab-templates/export") {
        expect(init?.method).toBe("POST");
        return Response.json({
          ok: true,
          config: { mcpServers: { pubverify: { command: "uvx", args: ["pubverify-mcp"] } } },
        });
      }
      throw new Error(`unexpected fetch ${input}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    await act(() => render(<LabMcpTemplatesCard lang="zh" />, root));
    await vi.waitFor(() => expect(root.textContent).toContain("PubVerify 引文核验"));
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/osd/mcp/lab-templates",
      expect.objectContaining({ credentials: "same-origin" }),
    );

    await act(async () => {
      toggle(checkboxByLabel("PubVerify 引文核验"), true);
    });
    await act(async () => {
      buttonByText(root, "预览 JSON").click();
    });
    await vi.waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/v1/osd/mcp/lab-templates/export",
        expect.objectContaining({
          method: "POST",
          credentials: "same-origin",
          body: JSON.stringify({
            template_ids: ["pubverify"],
            env_values: {},
            redact_secrets: true,
          }),
        }),
      ),
    );
  });
});
