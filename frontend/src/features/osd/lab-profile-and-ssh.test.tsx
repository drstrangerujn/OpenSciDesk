// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import {
  LabProfileCard,
  type LabProfileBundle,
  type LabProfileImportResult,
  type WritingPresetStatus,
} from "./LabProfileCard";
import {
  SshBootstrapWizard,
  type EnvPreset,
  type RemoteEnvProbe,
  type SshBootstrapWizardProps,
  type SshDeployInput,
  type SshDeployResult,
} from "./SshBootstrapWizard";

let root: HTMLElement;

const ONE_TIME_TEST_SECRET = "unit-test-onetime-pass";

beforeAll(() => {
  Object.defineProperty(URL, "createObjectURL", {
    configurable: true,
    writable: true,
    value: vi.fn(() => "blob:osd-test"),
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
});

afterEach(async () => {
  await act(() => render(null, root));
  root.remove();
  vi.restoreAllMocks();
});

function buttonByText(scope: ParentNode, text: string): HTMLButtonElement {
  const matches = [...scope.querySelectorAll<HTMLButtonElement>("button")].filter((button) =>
    (button.textContent ?? "").includes(text),
  );
  const first = matches[0];
  if (!first) throw new Error(`No button containing "${text}"`);
  return first;
}

async function flush() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

function setField(input: HTMLInputElement | HTMLTextAreaElement, value: string) {
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

const sampleBundle: LabProfileBundle = {
  format: "openscidesk-lab-profile",
  schema_version: 1,
  name: "Group Lab Profile",
  description: "Shared preferences",
  domain_pack_id: "clinical",
  writing_profile: { default_tone: "academic" },
  enabled_skills: ["cn-academic-writing"],
};

const sampleImportResult: LabProfileImportResult = {
  ok: true,
  summary: {
    name: "Group Lab Profile",
    description: "Shared preferences",
    domain_pack_id: "clinical",
    enabled_skills_count: 3,
    has_mcp_presets: true,
    has_writing_profile: true,
  },
  profile: sampleBundle,
  stripped_fields: ["mcp_presets[0].api_key", "ssh_hosts"],
  applied: {
    writing_profile: true,
    domain_pack: false,
    settings: [
      "osd.lab_profile.active",
      "osd.lab_profile.enabled_skills",
      "osd.lab_profile.system_prompt",
    ],
  },
};

describe("LabProfileCard", () => {
  it("exports a .osd-profile bundle, shows stripped paths, and triggers a download", async () => {
    const onExport = vi.fn(async () => ({
      ...sampleBundle,
      stripped_fields: ["ssh_hosts"],
    }));
    const onImport = vi.fn(
      async (_payload: Record<string, unknown>, _options: { applyWriting: boolean }) =>
        sampleImportResult,
    );
    const onApplyWritingPreset = vi.fn(async () => undefined);
    let downloadedName = "";
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function (this: HTMLAnchorElement) {
        downloadedName = this.download;
      });

    await act(() =>
      render(
        <LabProfileCard
          lang="zh"
          onExport={onExport}
          onImport={onImport}
          onApplyWritingPreset={onApplyWritingPreset}
        />,
        root,
      ),
    );

    const badgeText = root.querySelector(".osd-info-note")?.textContent ?? "";
    expect(badgeText).toContain("API Key");
    expect(badgeText).toContain("Token");
    expect(badgeText).toContain("SSH/IP");
    expect(badgeText).toContain("导出和导入");

    await act(async () => {
      buttonByText(root, "导出 .osd-profile").click();
    });
    await flush();

    expect(onExport).toHaveBeenCalledTimes(1);
    expect(clickSpy).toHaveBeenCalledTimes(1);
    expect(downloadedName).toBe("Group-Lab-Profile.osd-profile");
    expect(root.textContent).toContain("ssh_hosts");
  });

  it("imports pasted JSON, displays stripped field paths, and never renders secret values", async () => {
    const onExport = vi.fn(async () => sampleBundle);
    const onImport = vi.fn(
      async (_payload: Record<string, unknown>, _options: { applyWriting: boolean }) =>
        sampleImportResult,
    );
    const onApplyWritingPreset = vi.fn(async () => undefined);

    await act(() =>
      render(
        <LabProfileCard
          lang="zh"
          onExport={onExport}
          onImport={onImport}
          onApplyWritingPreset={onApplyWritingPreset}
        />,
        root,
      ),
    );

    await act(async () => {
      buttonByText(root, "粘贴 JSON 内容").click();
    });
    const textarea = root.querySelector<HTMLTextAreaElement>("textarea");
    expect(textarea).not.toBeNull();
    const pasted = {
      format: "openscidesk-lab-profile",
      schema_version: 1,
      name: "Group Lab Profile",
      api_key: "DO-NOT-LEAK-VALUE-XYZ",
      ssh_hosts: ["203.0.113.10"],
    };
    await act(async () => {
      setField(textarea!, JSON.stringify(pasted));
    });
    await act(async () => {
      buttonByText(root, "导入粘贴内容").click();
    });
    await flush();

    expect(onImport).toHaveBeenCalledTimes(1);
    const firstCall = onImport.mock.calls[0]!;
    expect(firstCall[0]).toMatchObject({ name: "Group Lab Profile" });
    expect(firstCall[1]).toEqual({ applyWriting: true });
    expect(root.textContent).toContain("导入结果");
    expect(root.textContent).toContain("Group Lab Profile");
    expect(root.textContent).toContain("mcp_presets[0].api_key");
    expect(root.textContent).toContain("ssh_hosts");
    expect(root.textContent).not.toContain("DO-NOT-LEAK-VALUE-XYZ");

    const checkbox = root.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
    expect(checkbox.checked).toBe(true);
    await act(async () => {
      checkbox.checked = false;
      checkbox.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(async () => {
      buttonByText(root, "导入粘贴内容").click();
    });
    await flush();
    expect(onImport).toHaveBeenCalledTimes(2);
    expect(onImport.mock.calls[1]![1]).toEqual({ applyWriting: false });
  });

  it("imports a .osd-profile file through the file input", async () => {
    const onExport = vi.fn(async () => sampleBundle);
    const onImport = vi.fn(
      async (_payload: Record<string, unknown>, _options: { applyWriting: boolean }) =>
        sampleImportResult,
    );
    const onApplyWritingPreset = vi.fn(async () => undefined);

    await act(() =>
      render(
        <LabProfileCard
          lang="zh"
          onExport={onExport}
          onImport={onImport}
          onApplyWritingPreset={onApplyWritingPreset}
        />,
        root,
      ),
    );
    const fileInput = root.querySelector<HTMLInputElement>('input[type="file"]')!;
    expect(fileInput.accept).toBe(".osd-profile,.json");
    const file = new File(
      [JSON.stringify({ format: "openscidesk-lab-profile", schema_version: 1, name: "File Profile" })],
      "lab.osd-profile",
      { type: "application/json" },
    );
    Object.defineProperty(fileInput, "files", { configurable: true, value: [file] });
    await act(async () => {
      fileInput.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await vi.waitFor(() => expect(onImport).toHaveBeenCalledTimes(1));
    expect(onImport.mock.calls[0]![0]).toMatchObject({ name: "File Profile" });
  });

  it("applies and resets the bundled academic writing preset", async () => {
    const onExport = vi.fn(async () => sampleBundle);
    const onImport = vi.fn(
      async (_payload: Record<string, unknown>, _options: { applyWriting: boolean }) =>
        sampleImportResult,
    );
    const onApplyWritingPreset = vi.fn(async () => undefined);
    const status: WritingPresetStatus = {
      bundled_skill: {
        name: "cn-academic-writing",
        skill_md: true,
        cn_writing_check: true,
        humanizer_check: true,
        references: true,
        complete: true,
      },
      current_profile: { voice_rules: "", dont_use_words: [], preferred_terms: [] },
      default_profile: { default_tone: "academic", default_surface: "manuscript" },
    };

    await act(() =>
      render(
        <LabProfileCard
          lang="zh"
          onExport={onExport}
          onImport={onImport}
          writingPresetStatus={status}
          onApplyWritingPreset={onApplyWritingPreset}
        />,
        root,
      ),
    );

    expect(root.textContent).toContain("cn-academic-writing");
    expect(root.textContent).toContain("已内置");
    expect(root.textContent).toContain("未启用");
    expect(root.textContent).toContain("设置");
    expect(root.textContent).toContain("对话");

    await act(async () => {
      buttonByText(root, "应用默认写作规范").click();
    });
    await flush();
    expect(onApplyWritingPreset).toHaveBeenLastCalledWith(false);
    expect(root.textContent).toContain("已应用默认写作规范");

    await act(async () => {
      buttonByText(root, "重置为默认规范").click();
    });
    await flush();
    expect(onApplyWritingPreset).toHaveBeenLastCalledWith(true);
    expect(root.textContent).toContain("已重置为默认写作规范");
  });
});

function sampleProbe(alias: string): RemoteEnvProbe {
  return {
    ok: true,
    alias,
    os: "Linux 6.8.0 x86_64",
    cpus: 32,
    cpu_cores: 32,
    mem_mb: 131072,
    ram_gb: 128,
    gpus: [
      {
        name: "NVIDIA A100-SXM4-80GB",
        memory: "81920 MiB",
        memory_mb: 81920,
        memory_gb: 80,
      },
    ],
    gpu_names: ["NVIDIA A100-SXM4-80GB"],
    gpu_count: 1,
    gpu_summary: "1× NVIDIA A100-SXM4-80GB",
    gpus_summary: "1× NVIDIA A100-SXM4-80GB",
    has_gpu: true,
    python_version: "Python 3.11.8",
    python: "Python 3.11.8",
    python_exe: "/opt/conda/bin/python",
    r_version: "R version 4.4.1",
    r: "R version 4.4.1",
    has_r: true,
    conda_exe: "/opt/conda/bin/conda",
    environments: ["base", "scanpy-env"],
    has_conda: true,
  };
}

async function mountWizard(overrides: Partial<SshBootstrapWizardProps> = {}) {
  const onDeploy = vi.fn(
    async (input: SshDeployInput): Promise<SshDeployResult> => ({
      ok: true,
      alias: input.alias,
      hostname: input.hostname,
      user: input.user,
      port: input.port,
      key_deployed: true,
      passwordless_verified: true,
      detail: "SSH key deployed and passwordless login verified.",
    }),
  );
  const onProbe = vi.fn(async (alias: string): Promise<RemoteEnvProbe> => sampleProbe(alias));
  const onInstallPreset = vi.fn(async () => ({ ok: true }));
  const props: SshBootstrapWizardProps = {
    onDeploy,
    onProbe,
    onInstallPreset,
    lang: "zh",
    ...overrides,
  };
  await act(() => render(<SshBootstrapWizard {...props} />, root));
  return { onDeploy, onProbe, onInstallPreset };
}

async function fillSshForm() {
  const alias = root.querySelector<HTMLInputElement>('input[name="alias"]')!;
  const hostname = root.querySelector<HTMLInputElement>('input[name="hostname"]')!;
  const port = root.querySelector<HTMLInputElement>('input[name="port"]')!;
  const user = root.querySelector<HTMLInputElement>('input[name="user"]')!;
  const password = root.querySelector<HTMLInputElement>('input[name="password"]')!;
  await act(async () => {
    setField(alias, "lab-gpu");
    setField(hostname, "203.0.113.10");
    setField(port, "2222");
    setField(user, "researcher");
    setField(password, ONE_TIME_TEST_SECRET);
  });
}

describe("SshBootstrapWizard", () => {
  it("renders a completely blank generic SSH form with no errors on mount", async () => {
    await mountWizard();
    const alias = root.querySelector<HTMLInputElement>('input[name="alias"]')!;
    const hostname = root.querySelector<HTMLInputElement>('input[name="hostname"]')!;
    const port = root.querySelector<HTMLInputElement>('input[name="port"]')!;
    const user = root.querySelector<HTMLInputElement>('input[name="user"]')!;
    const jump = root.querySelector<HTMLInputElement>('input[name="proxy_jump"]')!;
    const password = root.querySelector<HTMLInputElement>('input[name="password"]')!;

    expect(alias.value).toBe("");
    expect(hostname.value).toBe("");
    expect(port.value).toBe("22");
    expect(user.value).toBe("");
    expect(jump.value).toBe("");
    expect(password.value).toBe("");
    expect(password.type).toBe("password");
    expect(password.autocomplete).toBe("new-password");
    expect(hostname.placeholder).toBe("203.0.113.10");

    for (const input of [alias, hostname, port, user, jump, password]) {
      expect(input.getAttribute("aria-invalid")).toBe("false");
      expect(input.getAttribute("aria-describedby")).toBe(`${input.id}-hint`);
      expect(document.getElementById(`${input.id}-error`)).toBeNull();
    }
    for (const input of root.querySelectorAll("input")) {
      expect(input.getAttribute("aria-invalid")).toBe("false");
    }
    expect(root.querySelectorAll(".osd-field-error")).toHaveLength(0);
    expect(root.innerHTML).not.toMatch(
      /\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b/,
    );
    expect(root.textContent).toContain("内存");
    expect(root.textContent).toContain("绝不会写入磁盘");
    expect(root.textContent).not.toMatch(/\b(?:frame|envelope|checkpoint|quarantine)\b/i);
  });

  it("validates alias and port only after interaction and clears errors when fixed", async () => {
    const { onDeploy } = await mountWizard();
    const alias = root.querySelector<HTMLInputElement>('input[name="alias"]')!;
    const port = root.querySelector<HTMLInputElement>('input[name="port"]')!;

    await act(async () => {
      setField(alias, "bad alias!");
      alias.focus();
      alias.blur();
    });
    expect(alias.getAttribute("aria-invalid")).toBe("true");
    const aliasError = document.getElementById(`${alias.id}-error`);
    expect(aliasError).not.toBeNull();
    expect(aliasError?.textContent?.trim()).toBeTruthy();
    const aliasDescribed = (alias.getAttribute("aria-describedby") ?? "").split(/\s+/);
    expect(aliasDescribed).toContain(`${alias.id}-hint`);
    expect(aliasDescribed).toContain(`${alias.id}-error`);

    await act(async () => {
      setField(alias, "lab-gpu");
    });
    expect(alias.getAttribute("aria-invalid")).toBe("false");
    expect(document.getElementById(`${alias.id}-error`)).toBeNull();
    expect(alias.getAttribute("aria-describedby")).toBe(`${alias.id}-hint`);

    await act(async () => {
      setField(port, "70000");
      port.focus();
      port.blur();
    });
    expect(port.getAttribute("aria-invalid")).toBe("true");
    const portError = document.getElementById(`${port.id}-error`);
    expect(portError?.textContent?.trim()).toBeTruthy();
    expect((port.getAttribute("aria-describedby") ?? "").split(/\s+/)).toContain(
      `${port.id}-error`,
    );

    await act(async () => {
      setField(port, "2222");
    });
    expect(port.getAttribute("aria-invalid")).toBe("false");
    expect(document.getElementById(`${port.id}-error`)).toBeNull();
    expect(port.getAttribute("aria-describedby")).toBe(`${port.id}-hint`);

    await act(async () => {
      root
        .querySelector("form")!
        .dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await flush();
    expect(onDeploy).not.toHaveBeenCalled();
    const hostname = root.querySelector<HTMLInputElement>('input[name="hostname"]')!;
    expect(hostname.getAttribute("aria-invalid")).toBe("true");
    expect(document.getElementById(`${hostname.id}-error`)).not.toBeNull();
  });

  it("deploys with the one-time password, clears it, and probes the remote environment", async () => {
    const { onDeploy, onProbe } = await mountWizard();
    await fillSshForm();

    await act(async () => {
      root
        .querySelector("form")!
        .dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await flush();

    expect(onDeploy).toHaveBeenCalledTimes(1);
    expect(onDeploy).toHaveBeenCalledWith({
      alias: "lab-gpu",
      hostname: "203.0.113.10",
      port: 2222,
      user: "researcher",
      proxy_jump: "",
      password: ONE_TIME_TEST_SECRET,
    });
    const password = root.querySelector<HTMLInputElement>('input[name="password"]')!;
    expect(password.value).toBe("");
    expect(root.innerHTML).not.toContain(ONE_TIME_TEST_SECRET);
    expect(root.textContent).not.toContain(ONE_TIME_TEST_SECRET);
    expect(root.textContent).toContain("公钥已部署");
    expect(root.textContent).toContain("免密登录已验证");

    await act(async () => {
      buttonByText(root, "探测远程科研环境").click();
    });
    await flush();
    expect(onProbe).toHaveBeenCalledWith("lab-gpu");
    expect(root.textContent).toContain("Linux 6.8.0 x86_64");
    expect(root.textContent).toContain("32");
    expect(root.textContent).toContain("128 GB");
    expect(root.textContent).toContain("1× NVIDIA A100-SXM4-80GB");
    expect(root.textContent).toContain("Python 3.11.8");
    expect(root.textContent).toContain("R version 4.4.1");
    expect(root.textContent).toContain("scanpy-env");
  });

  it("clears the password and hides it from error text when deployment fails", async () => {
    const onDeploy = vi.fn(async () => {
      throw new Error(`authentication failed for ${ONE_TIME_TEST_SECRET}`);
    });
    await mountWizard({ onDeploy });
    await fillSshForm();
    await act(async () => {
      root
        .querySelector("form")!
        .dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await flush();

    const password = root.querySelector<HTMLInputElement>('input[name="password"]')!;
    expect(password.value).toBe("");
    expect(root.innerHTML).not.toContain(ONE_TIME_TEST_SECRET);
    expect(root.textContent).not.toContain(ONE_TIME_TEST_SECRET);
    expect(root.textContent).toContain("[已隐藏]");
  });

  it("switches mirrors, toggles R packages, and installs the selected preset", async () => {
    const { onInstallPreset } = await mountWizard();
    await act(async () => {
      buttonByText(root, "本机 Python / R 环境").click();
    });
    expect(root.querySelector('[role="tab"][aria-selected="true"]')?.textContent).toBe(
      "本机 Python / R 环境",
    );

    const tsinghua = root.querySelector<HTMLButtonElement>('[data-mirror="tsinghua"]')!;
    const ustc = root.querySelector<HTMLButtonElement>('[data-mirror="ustc"]')!;
    expect(tsinghua.getAttribute("aria-pressed")).toBe("true");
    expect(ustc.getAttribute("aria-pressed")).toBe("false");

    const defaultIds = [...root.querySelectorAll<HTMLButtonElement>("[data-preset-id]")].map(
      (node) => node.dataset.presetId,
    );
    expect(defaultIds).toEqual(["clinical_stats", "single_cell_omics", "writing_lit_review"]);
    expect(root.textContent).toContain("临床统计与论文绘图");
    expect(root.textContent).toContain("单细胞与多组学分析");
    expect(root.textContent).toContain("学术写作与文献综述");

    await act(async () => {
      ustc.click();
    });
    expect(ustc.getAttribute("aria-pressed")).toBe("true");
    expect(tsinghua.getAttribute("aria-pressed")).toBe("false");

    const omics = root.querySelector<HTMLButtonElement>('[data-preset-id="single_cell_omics"]')!;
    await act(async () => {
      omics.click();
    });
    expect(omics.getAttribute("aria-pressed")).toBe("true");

    const includeR = root.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
    expect(includeR.checked).toBe(false);
    await act(async () => {
      includeR.checked = true;
      includeR.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(includeR.checked).toBe(true);

    await act(async () => {
      root.querySelector<HTMLButtonElement>('[data-action="install-preset"]')!.click();
    });
    await flush();
    expect(onInstallPreset).toHaveBeenCalledTimes(1);
    expect(onInstallPreset).toHaveBeenCalledWith("single_cell_omics", "ustc", true);
    expect(root.textContent).toContain("已开始安装所选环境预设");
  });

  it("renders supplied presets and clean English copy without upstream jargon", async () => {
    const custom: EnvPreset = {
      id: "custom_env",
      title_zh: "自定义环境",
      title_en: "Custom Lab Environment",
      description_zh: "自定义描述",
      description_en: "Custom description",
      estimated_disk_gb: 2.5,
      python_packages: ["numpy"],
      r_packages: ["ggplot2"],
      python_version: "3.12",
    };
    await mountWizard({ presets: [custom], lang: "en" });
    expect(root.textContent).toContain("Remote Server SSH");
    expect(root.textContent).toContain("never written to disk");
    expect(root.textContent).not.toMatch(/\b(?:frame|envelope|checkpoint|quarantine)\b/i);

    await act(async () => {
      buttonByText(root, "Local Python / R Environment").click();
    });
    const cards = root.querySelectorAll<HTMLButtonElement>("[data-preset-id]");
    expect(cards).toHaveLength(1);
    expect(cards[0]?.dataset.presetId).toBe("custom_env");
    expect(root.textContent).toContain("Custom Lab Environment");
    expect(root.textContent).toContain("About 2.5 GB");
    expect(root.textContent).not.toContain("Clinical Statistics");
  });
});
