import { useEffect, useId, useRef, useState } from "preact/hooks";
import { LANG, languageRevision } from "../../i18n/runtime";
import type { Lang } from "../../i18n/runtime";

/** An id from the server's mirror list. */
export type MirrorId = string;

export interface SshDeployInput {
  alias: string;
  hostname: string;
  port: number;
  user: string;
  proxy_jump?: string;
  password: string;
}

export interface SshDeployResult {
  ok: boolean;
  alias: string;
  hostname: string;
  user: string;
  port: number;
  key_deployed: boolean;
  passwordless_verified: boolean;
  detail: string;
}

export interface ProbeGpu {
  name: string;
  memory: string;
  memory_mb: number;
  memory_gb: number;
}

export interface RemoteEnvProbe {
  ok: boolean;
  alias: string;
  error_code?: string;
  error?: string;
  os: string | null;
  cpus: number;
  cpu_cores: number;
  mem_mb: number;
  ram_gb: number;
  gpus: ProbeGpu[];
  gpu_names: string[];
  gpu_count: number;
  gpu_summary: string | null;
  gpus_summary: string | null;
  has_gpu: boolean;
  python_version: string | null;
  python: string | null;
  python_exe: string | null;
  r_version: string | null;
  r: string | null;
  has_r: boolean;
  conda_exe: string | null;
  environments: string[];
  has_conda: boolean;
}

export interface EnvPreset {
  id: string;
  preset_id?: string;
  title_zh: string;
  title_en: string;
  description_zh: string;
  description_en: string;
  estimated_disk_gb: number;
  python_packages: string[];
  r_packages: string[];
  python_version: string;
  self_test_python?: string;
  mirror?: MirrorId;
  mirror_id?: MirrorId;
  pypi_index_url?: string;
  pypi_url?: string;
  pypi?: string;
  conda_channels?: string[];
  cran_url?: string;
  cran?: string;
  mirror_urls?: Record<string, unknown>;
  mirror_profile?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface EnvMirror {
  id: MirrorId;
  title_zh: string;
  title_en: string;
  pypi_index_url: string;
  cran_url: string;
}

/** What the server can plan: ``openscidesk/compute/mirror_presets.py`` owns both lists. */
export interface EnvCatalog {
  presets: EnvPreset[];
  mirrors: EnvMirror[];
}

export interface SshBootstrapWizardProps {
  onDeploy: (input: SshDeployInput) => SshDeployResult | Promise<SshDeployResult>;
  onProbe: (alias: string) => RemoteEnvProbe | Promise<RemoteEnvProbe>;
  loadCatalog: () => Promise<EnvCatalog>;
  onInstallPreset: (
    presetId: string,
    mirror: MirrorId,
    includeR: boolean,
  ) => unknown | Promise<unknown>;
  lang?: Lang;
}

interface PlanStep {
  title_zh: string;
  title_en: string;
  command: string;
}

function shellWord(word: string): string {
  return /^[\w@%+=:,./-]+$/.test(word) ? word : `'${word.replace(/'/g, `'"'"'`)}'`;
}

/** The steps of ``build_preset_install_plan`` as commands for a POSIX shell. */
export function planSteps(result: unknown): PlanStep[] {
  const steps = (result as { steps?: unknown } | null | undefined)?.steps;
  if (!Array.isArray(steps)) return [];
  return steps.flatMap((step) => {
    if (!step || !Array.isArray(step.argv) || step.argv.length === 0) return [];
    const env = Object.entries(step.env ?? {}).map(
      ([key, value]) => `${key}=${shellWord(String(value))}`,
    );
    return [{
      title_zh: String(step.title_zh ?? ""),
      title_en: String(step.title_en ?? ""),
      command: [...env, ...step.argv.map((word: unknown) => shellWord(String(word)))].join(" "),
    }];
  });
}

type SshFieldName = "alias" | "hostname" | "port" | "user" | "proxy_jump" | "password";
type SshDraft = Record<SshFieldName, string>;
type SshTouched = Record<SshFieldName, boolean>;
type FieldErrors = Partial<Record<SshFieldName, string>>;

const INITIAL_DRAFT: SshDraft = {
  alias: "",
  hostname: "",
  port: "22",
  user: "",
  proxy_jump: "",
  password: "",
};

const INITIAL_TOUCHED: SshTouched = {
  alias: false,
  hostname: false,
  port: false,
  user: false,
  proxy_jump: false,
  password: false,
};

const ALL_TOUCHED: SshTouched = {
  alias: true,
  hostname: true,
  port: true,
  user: true,
  proxy_jump: true,
  password: true,
};

const ALIAS_PATTERN = "^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$";
const HOST_PATTERN = "^[A-Za-z0-9][A-Za-z0-9._:-]{0,253}$";
const USER_PATTERN = "^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$";
const JUMP_PATTERN = "^[A-Za-z0-9_][A-Za-z0-9_.@:-]{0,127}$";

const ZH = {
  wizardLabel: "远程与本地环境向导",
  tabsLabel: "配置目标",
  tabSsh: "远程服务器 SSH",
  tabLocal: "本机 Python / R 环境",
  passwordPrivacy:
    "一次性密码只保存在当前页面的内存中，用于首次部署本机 SSH 公钥；绝不会写入磁盘、配置文件或日志，部署结束后立即清除。",
  aliasLabel: "服务器别名",
  aliasHint:
    "用于 ~/.ssh/config 的简短名称，例如 lab-gpu；以字母或数字开头，可包含字母、数字、点、下划线或短横线（最长 64 位）。",
  aliasPlaceholder: "lab-gpu",
  hostnameLabel: "主机地址",
  hostnameHint:
    "服务器的 IP 地址或域名，例如 203.0.113.10（示例地址，请填写您的服务器地址）。",
  hostnamePlaceholder: "203.0.113.10",
  portLabel: "SSH 端口",
  portHint: "1–65535 之间的整数，默认 22。",
  portPlaceholder: "22",
  userLabel: "用户名",
  userHint:
    "登录服务器的用户名，例如 researcher；以字母、数字或下划线开头，可包含字母、数字、点、下划线或短横线。",
  userPlaceholder: "researcher",
  proxyJumpLabel: "跳板机（可选）",
  proxyJumpHint:
    "如需经由跳板机连接，填写 user@host 或已配置的 SSH 别名；没有可留空。",
  proxyJumpPlaceholder: "jump-user@203.0.113.20",
  passwordLabel: "一次性密码",
  passwordHint: "仅用于首次部署 SSH 公钥，部署结束后立即从内存中清除。",
  passwordPlaceholder: "输入服务器登录密码",
  errAliasRequired: "请填写服务器别名。",
  errAliasInvalid:
    "别名需以字母或数字开头，仅可包含字母、数字、点、下划线或短横线，最长 64 位。",
  errHostRequired: "请填写主机地址。",
  errHostInvalid: "请输入有效的 IP 地址或域名。",
  errPortRequired: "请填写 SSH 端口。",
  errPortInvalid: "端口必须是 1–65535 之间的整数。",
  errUserRequired: "请填写用户名。",
  errUserInvalid:
    "用户名需以字母、数字或下划线开头，仅可包含字母、数字、点、下划线或短横线，最长 64 位。",
  errJumpInvalid: "跳板机格式应为 user@host 或有效的 SSH 别名。",
  errPasswordRequired: "请填写一次性登录密码。",
  errPasswordControl: "密码不能包含换行符或空字符。",
  deployButton: "部署 SSH 公钥并验证免密登录",
  deploying: "正在部署公钥并验证登录…",
  deployFailed: "部署失败，请检查服务器信息后重试。",
  deployResultTitle: "部署结果",
  keyDeployed: "公钥已部署",
  keyNotDeployed: "公钥未部署",
  passwordlessVerified: "免密登录已验证",
  passwordlessFailed: "免密登录未通过验证",
  probeButton: "探测远程科研环境",
  probing: "正在探测远程环境…",
  probeFailed: "远程环境探测失败",
  probeResultTitle: "远程环境",
  probeOs: "操作系统",
  probeCpu: "CPU 核心",
  probeRam: "内存",
  probeGpu: "GPU",
  probePython: "Python",
  probeR: "R",
  probeEnvs: "Conda / 虚拟环境",
  probePythonExe: "Python 路径",
  localIntro:
    "选择常用的 Python / R 科研环境预设，生成从所选镜像创建环境并安装软件包的命令。",
  mirrorLabel: "镜像源",
  mirrorHint: "当前镜像源：",
  presetsLabel: "环境预设",
  diskSize: (gb: number) => `约 ${formatDisk(gb)} GB 磁盘空间`,
  pythonLabel: "Python",
  rLabel: "R 包",
  includeRLabel: "同时安装 R 依赖包",
  planButton: "生成所选环境预设的安装命令",
  planning: "正在生成安装命令…",
  planReady: "安装命令已生成，尚未安装任何内容。请在终端中按顺序运行以下命令。",
  planFailed: "无法生成安装命令。请查看详细信息后重试。",
  catalogLoading: "正在加载环境预设与镜像列表…",
  catalogFailed: "加载环境预设与镜像列表失败，请稍后重试。",
  catalogRetry: "重试",
  planTitle: "安装命令",
  none: "未检测到",
  redacted: "[已隐藏]",
};

type Copy = typeof ZH;

const EN: Copy = {
  wizardLabel: "Remote and local environment setup",
  tabsLabel: "Setup target",
  tabSsh: "Remote Server SSH",
  tabLocal: "Local Python / R Environment",
  passwordPrivacy:
    "The one-time password stays only in this page's memory to deploy your local SSH public key for the first connection. It is never written to disk or configuration files and is cleared as soon as deployment finishes.",
  aliasLabel: "Server alias",
  aliasHint:
    "A short name for ~/.ssh/config, such as lab-gpu. Start with a letter or digit; letters, digits, dots, underscores, and hyphens are allowed (up to 64 characters).",
  aliasPlaceholder: "lab-gpu",
  hostnameLabel: "Host address",
  hostnameHint:
    "Your server's IP address or domain name, for example 203.0.113.10 (a documentation example; enter your own server address).",
  hostnamePlaceholder: "203.0.113.10",
  portLabel: "SSH port",
  portHint: "An integer from 1 to 65535. Default is 22.",
  portPlaceholder: "22",
  userLabel: "Username",
  userHint:
    "The username on the server, such as researcher. Start with a letter, digit, or underscore; letters, digits, dots, underscores, and hyphens are allowed.",
  userPlaceholder: "researcher",
  proxyJumpLabel: "Jump host (optional)",
  proxyJumpHint:
    "Enter user@host or a configured SSH alias when connecting through a jump host; leave blank otherwise.",
  proxyJumpPlaceholder: "jump-user@203.0.113.20",
  passwordLabel: "One-time password",
  passwordHint:
    "Used only to deploy the SSH public key once and cleared from memory immediately after deployment.",
  passwordPlaceholder: "Enter the server login password",
  errAliasRequired: "Enter a server alias.",
  errAliasInvalid:
    "The alias must start with a letter or digit and may only contain letters, digits, dots, underscores, or hyphens, up to 64 characters.",
  errHostRequired: "Enter the host address.",
  errHostInvalid: "Enter a valid IP address or domain name.",
  errPortRequired: "Enter the SSH port.",
  errPortInvalid: "The port must be an integer between 1 and 65535.",
  errUserRequired: "Enter the username.",
  errUserInvalid:
    "The username must start with a letter, digit, or underscore and may only contain letters, digits, dots, underscores, or hyphens, up to 64 characters.",
  errJumpInvalid:
    "The jump host must be user@host or a valid SSH alias.",
  errPasswordRequired: "Enter the one-time login password.",
  errPasswordControl:
    "The password cannot contain line breaks or null characters.",
  deployButton: "Deploy SSH key and verify passwordless login",
  deploying: "Deploying the SSH key and verifying login…",
  deployFailed: "Deployment failed. Check the server details and try again.",
  deployResultTitle: "Deployment result",
  keyDeployed: "SSH key deployed",
  keyNotDeployed: "SSH key not deployed",
  passwordlessVerified: "Passwordless login verified",
  passwordlessFailed: "Passwordless login not verified",
  probeButton: "Detect remote research environment",
  probing: "Detecting the remote environment…",
  probeFailed: "Remote environment detection failed",
  probeResultTitle: "Remote environment",
  probeOs: "Operating system",
  probeCpu: "CPU cores",
  probeRam: "Memory",
  probeGpu: "GPU",
  probePython: "Python",
  probeR: "R",
  probeEnvs: "Conda / virtual environments",
  probePythonExe: "Python path",
  localIntro:
    "Pick a common Python / R research environment preset to get the commands that create the environment and install its packages from the selected mirror.",
  mirrorLabel: "Mirror",
  mirrorHint: "Active mirror:",
  presetsLabel: "Environment presets",
  diskSize: (gb: number) => `About ${formatDisk(gb)} GB of disk space`,
  pythonLabel: "Python",
  rLabel: "R packages",
  includeRLabel: "Also install R packages",
  planButton: "Show install commands for the selected preset",
  planning: "Preparing install commands…",
  planReady:
    "The install commands are ready. Nothing has been installed yet: run them in a terminal, in this order.",
  planFailed: "Could not prepare the install commands. Check the details and try again.",
  catalogLoading: "Loading environments and mirrors…",
  catalogFailed: "Could not load the environments. Please try again.",
  catalogRetry: "Retry",
  planTitle: "Install commands",
  none: "Not detected",
  redacted: "[hidden]",
};

function formatDisk(gb: number): string {
  if (!Number.isFinite(gb)) return "0";
  return Number.isInteger(gb) ? String(gb) : String(Number(gb.toFixed(1)));
}

function activeLang(lang?: Lang): Lang {
  void languageRevision.value;
  return lang ?? (LANG === "en" ? "en" : "zh");
}

function errorText(error: unknown, fallback: string): string {
  if (error instanceof Error && error.message.trim()) return error.message.trim();
  if (typeof error === "string" && error.trim()) return error.trim();
  return fallback;
}

function scrubSecret(text: string, secret: string, redacted: string): string {
  if (!secret) return text;
  let output = text.split(secret).join(redacted);
  if (output.includes(secret)) output = output.split(secret).join("***");
  return output;
}

function validateDraft(draft: SshDraft, copy: Copy): FieldErrors {
  const errors: FieldErrors = {};
  const alias = draft.alias.trim();
  if (!alias) errors.alias = copy.errAliasRequired;
  else if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/.test(alias)) errors.alias = copy.errAliasInvalid;

  const hostname = draft.hostname.trim();
  if (!hostname) errors.hostname = copy.errHostRequired;
  else if (!/^[A-Za-z0-9][A-Za-z0-9._:-]{0,253}$/.test(hostname)) {
    errors.hostname = copy.errHostInvalid;
  }

  const portText = draft.port.trim();
  if (!portText) errors.port = copy.errPortRequired;
  else {
    const portValue = Number(portText);
    if (!/^\d+$/.test(portText) || portValue < 1 || portValue > 65535) {
      errors.port = copy.errPortInvalid;
    }
  }

  const user = draft.user.trim();
  if (!user) errors.user = copy.errUserRequired;
  else if (!/^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$/.test(user)) errors.user = copy.errUserInvalid;

  const jump = draft.proxy_jump.trim();
  if (jump && !/^[A-Za-z0-9_][A-Za-z0-9_.@:-]{0,127}$/.test(jump)) {
    errors.proxy_jump = copy.errJumpInvalid;
  }

  if (!draft.password) errors.password = copy.errPasswordRequired;
  else if (
    draft.password.includes("\n") ||
    draft.password.includes("\r") ||
    draft.password.includes("\0")
  ) {
    errors.password = copy.errPasswordControl;
  }

  return errors;
}

interface FormFieldProps {
  id: string;
  name: SshFieldName;
  label: string;
  hint: string;
  value: string;
  type?: string;
  required?: boolean;
  pattern?: string;
  min?: number;
  max?: number;
  step?: number;
  placeholder?: string;
  autocomplete?: string;
  error?: string;
  showError: boolean;
  onChange: (value: string) => void;
  onBlur: () => void;
}

function FormField(props: FormFieldProps) {
  const hintId = `${props.id}-hint`;
  const errorId = `${props.id}-error`;
  const invalid = props.showError && Boolean(props.error);
  const describedBy = invalid ? `${hintId} ${errorId}` : hintId;
  return (
    <div class="osd-field">
      <label for={props.id}>{props.label}</label>
      <span id={hintId} class="osd-field-hint">
        {props.hint}
      </span>
      <input
        id={props.id}
        name={props.name}
        type={props.type ?? "text"}
        value={props.value}
        required={props.required}
        pattern={props.pattern}
        min={props.min}
        max={props.max}
        step={props.step}
        placeholder={props.placeholder}
        autocomplete={props.autocomplete ?? "off"}
        autocapitalize="off"
        spellcheck={false}
        aria-describedby={describedBy}
        aria-invalid={invalid ? "true" : "false"}
        class={invalid ? "osd-field-invalid" : undefined}
        onInput={(event) => props.onChange((event.currentTarget as HTMLInputElement).value)}
        onBlur={() => props.onBlur()}
      />
      {invalid && (
        <span id={errorId} class="osd-field-error" role="alert">
          {props.error}
        </span>
      )}
    </div>
  );
}

function ProbeResult({ probe, copy }: { probe: RemoteEnvProbe; copy: Copy }) {
  if (!probe.ok) {
    const detail = probe.error?.trim();
    return (
      <p class="osd-warning" role="alert">
        {copy.probeFailed}
        {detail ? `: ${detail}` : "."}
      </p>
    );
  }
  const ram =
    probe.ram_gb > 0
      ? `${probe.ram_gb} GB`
      : probe.mem_mb > 0
        ? `${(probe.mem_mb / 1024).toFixed(1)} GB`
        : copy.none;
  const gpu =
    probe.gpu_summary ||
    probe.gpus_summary ||
    (probe.gpu_count > 0 ? String(probe.gpu_count) : copy.none);
  const environments =
    Array.isArray(probe.environments) && probe.environments.length > 0
      ? probe.environments.join(", ")
      : copy.none;
  const python = probe.python_version || probe.python || copy.none;
  const r = probe.r_version || probe.r || copy.none;
  return (
    <div class="osd-card" role="status">
      <h5>
        {copy.probeResultTitle} · {probe.alias}
      </h5>
      <dl class="osd-metrics">
        <div>
          <dt>{copy.probeOs}</dt>
          <dd>{probe.os || copy.none}</dd>
        </div>
        <div>
          <dt>{copy.probeCpu}</dt>
          <dd>{probe.cpus > 0 ? String(probe.cpus) : copy.none}</dd>
        </div>
        <div>
          <dt>{copy.probeRam}</dt>
          <dd>{ram}</dd>
        </div>
        <div>
          <dt>{copy.probeGpu}</dt>
          <dd>{gpu}</dd>
        </div>
        <div>
          <dt>{copy.probePython}</dt>
          <dd>{python}</dd>
        </div>
        <div>
          <dt>{copy.probeR}</dt>
          <dd>{r}</dd>
        </div>
        <div>
          <dt>{copy.probeEnvs}</dt>
          <dd>{environments}</dd>
        </div>
      </dl>
      {probe.python_exe && (
        <p class="osd-muted">
          {copy.probePythonExe}: <code>{probe.python_exe}</code>
        </p>
      )}
    </div>
  );
}

export function SshBootstrapWizard({
  onDeploy,
  onProbe,
  loadCatalog,
  onInstallPreset,
  lang,
}: SshBootstrapWizardProps) {
  const resolvedLang = activeLang(lang);
  const copy = resolvedLang === "en" ? EN : ZH;
  const uid = useId().replace(/[^A-Za-z0-9_-]/g, "") || "root";
  const tabSshId = `osd-setup-tab-${uid}-ssh`;
  const tabLocalId = `osd-setup-tab-${uid}-local`;
  const panelSshId = `osd-setup-panel-${uid}-ssh`;
  const panelLocalId = `osd-setup-panel-${uid}-local`;
  const fieldId = (name: SshFieldName) => `osd-ssh-${uid}-${name}`;

  const [tab, setTab] = useState<"ssh" | "local">("ssh");
  const [draft, setDraft] = useState<SshDraft>(INITIAL_DRAFT);
  const [touched, setTouched] = useState<SshTouched>(INITIAL_TOUCHED);
  const [deploying, setDeploying] = useState(false);
  const [deployResult, setDeployResult] = useState<SshDeployResult | null>(null);
  const [deployError, setDeployError] = useState("");
  const [probing, setProbing] = useState(false);
  const [probeResult, setProbeResult] = useState<RemoteEnvProbe | null>(null);
  const [probeError, setProbeError] = useState("");

  const [mirror, setMirror] = useState<MirrorId>("");
  const [catalog, setCatalog] = useState<EnvCatalog | null>(null);
  const [catalogError, setCatalogError] = useState("");
  const [catalogAttempt, setCatalogAttempt] = useState(0);
  const loadCatalogRef = useRef(loadCatalog);
  loadCatalogRef.current = loadCatalog;
  const [selectedPresetId, setSelectedPresetId] = useState("");
  const [includeR, setIncludeR] = useState(false);
  const [installing, setInstalling] = useState(false);
  const planRequest = useRef(0);
  const [plan, setPlan] = useState<PlanStep[] | null>(null);
  const [installError, setInstallError] = useState("");

  const errors = validateDraft(draft, copy);
  const availablePresets = catalog?.presets ?? [];
  const selectedPreset =
    availablePresets.find((preset) => preset.id === selectedPresetId) ??
    availablePresets[0];
  const mirrors = catalog?.mirrors ?? [];
  const mirrorMeta = mirrors.find((item) => item.id === mirror) ?? mirrors[0];

  const needsCatalog = tab === "local" && catalog === null;
  useEffect(() => {
    if (!needsCatalog) return;
    let active = true;
    setCatalogError("");
    void Promise.resolve()
      .then(() => loadCatalogRef.current())
      .then(
        (next) => {
          if (!active) return;
          if (next?.presets?.length && next?.mirrors?.length) setCatalog(next);
          else setCatalogError(copy.catalogFailed);
        },
        (error: unknown) => {
          if (active) setCatalogError(errorText(error, copy.catalogFailed));
        },
      );
    return () => {
      active = false;
    };
  }, [needsCatalog, catalogAttempt]);

  /** Arrow keys, Home and End move between the two tabs, as in any tab list. */
  function handleTabKey(event: KeyboardEvent) {
    const next = {
      ArrowRight: tab === "ssh" ? "local" : "ssh",
      ArrowLeft: tab === "ssh" ? "local" : "ssh",
      Home: "ssh",
      End: "local",
    }[event.key] as "ssh" | "local" | undefined;
    if (!next) return;
    event.preventDefault();
    setTab(next);
    document.getElementById(next === "ssh" ? tabSshId : tabLocalId)?.focus();
  }

  function updateField(name: SshFieldName, value: string) {
    setDraft((previous) => ({ ...previous, [name]: value }));
  }

  function markTouched(name: SshFieldName) {
    setTouched((previous) =>
      previous[name] ? previous : { ...previous, [name]: true },
    );
  }

  async function handleDeploy() {
    const currentErrors = validateDraft(draft, copy);
    if (Object.keys(currentErrors).length > 0) {
      setTouched(ALL_TOUCHED);
      return;
    }
    if (deploying) return;
    const secret = draft.password;
    const input: SshDeployInput = {
      alias: draft.alias.trim(),
      hostname: draft.hostname.trim(),
      port: Number(draft.port.trim()),
      user: draft.user.trim(),
      proxy_jump: draft.proxy_jump.trim(),
      password: secret,
    };
    setDeploying(true);
    setDeployError("");
    setDeployResult(null);
    setProbeResult(null);
    setProbeError("");
    try {
      const result = await onDeploy(input);
      const detail = scrubSecret(String(result?.detail ?? ""), secret, copy.redacted);
      const safeResult: SshDeployResult = {
        ok: Boolean(result?.ok),
        alias: result?.alias || input.alias,
        hostname: result?.hostname || input.hostname,
        user: result?.user || input.user,
        port: result?.port || input.port,
        key_deployed: Boolean(result?.key_deployed),
        passwordless_verified: Boolean(result?.passwordless_verified),
        detail,
      };
      if (!result) {
        setDeployError(copy.deployFailed);
      } else {
        setDeployResult(safeResult);
      }
    } catch (error) {
      setDeployError(scrubSecret(errorText(error, copy.deployFailed), secret, copy.redacted));
    } finally {
      setDraft((previous) => ({ ...previous, password: "" }));
      setDeploying(false);
    }
  }

  async function handleProbe() {
    if (probing) return;
    const aliasName = deployResult?.alias || draft.alias.trim();
    if (!aliasName) return;
    setProbing(true);
    setProbeError("");
    setProbeResult(null);
    try {
      const result = await onProbe(aliasName);
      setProbeResult(result);
    } catch (error) {
      setProbeError(errorText(error, copy.probeFailed));
    } finally {
      setProbing(false);
    }
  }

  /** A plan is only valid for the preset, mirror and R choice it was made for. */
  function discardPlan() {
    planRequest.current += 1;
    setPlan(null);
    setInstallError("");
    setInstalling(false);
  }

  async function handleInstall() {
    if (installing || !selectedPreset || !mirrorMeta) return;
    const request = ++planRequest.current;
    setInstalling(true);
    setInstallError("");
    setPlan(null);
    try {
      const result = await onInstallPreset(selectedPreset.id, mirrorMeta.id, includeR);
      if (request !== planRequest.current) return;
      if (
        result &&
        typeof result === "object" &&
        "ok" in result &&
        (result as { ok?: unknown }).ok === false
      ) {
        const detail = (result as { error?: unknown }).error;
        setInstallError(
          typeof detail === "string" && detail.trim() ? detail.trim() : copy.planFailed,
        );
      } else {
        setPlan(planSteps(result));
      }
    } catch (error) {
      if (request !== planRequest.current) return;
      setInstallError(errorText(error, copy.planFailed));
    } finally {
      if (request === planRequest.current) setInstalling(false);
    }
  }

  function fieldProps(name: SshFieldName) {
    const id = fieldId(name);
    return {
      id,
      name,
      value: draft[name],
      error: errors[name],
      showError: touched[name] && Boolean(errors[name]),
      onChange: (value: string) => updateField(name, value),
      onBlur: () => markTouched(name),
    };
  }

  return (
    <section class="osd osd-section osd-ssh-bootstrap" aria-label={copy.wizardLabel}>
      <div class="osd-host-tabs" role="tablist" aria-label={copy.tabsLabel} onKeyDown={handleTabKey}>
        <button
          type="button"
          role="tab"
          id={tabSshId}
          aria-selected={tab === "ssh"}
          aria-controls={tab === "ssh" ? panelSshId : undefined}
          tabIndex={tab === "ssh" ? 0 : -1}
          onClick={() => setTab("ssh")}
        >
          {copy.tabSsh}
        </button>
        <button
          type="button"
          role="tab"
          id={tabLocalId}
          aria-selected={tab === "local"}
          aria-controls={tab === "local" ? panelLocalId : undefined}
          tabIndex={tab === "local" ? 0 : -1}
          onClick={() => setTab("local")}
        >
          {copy.tabLocal}
        </button>
      </div>

      {tab === "ssh" ? (
        <div role="tabpanel" id={panelSshId} aria-labelledby={tabSshId}>
          <p class="osd-info-note" role="note">
            {copy.passwordPrivacy}
          </p>
          <form
            noValidate
            onSubmit={(event) => {
              event.preventDefault();
              void handleDeploy();
            }}
          >
            <FormField
              {...fieldProps("alias")}
              label={copy.aliasLabel}
              hint={copy.aliasHint}
              placeholder={copy.aliasPlaceholder}
              required
              pattern={ALIAS_PATTERN}
              autocomplete="off"
            />
            <FormField
              {...fieldProps("hostname")}
              label={copy.hostnameLabel}
              hint={copy.hostnameHint}
              placeholder={copy.hostnamePlaceholder}
              required
              pattern={HOST_PATTERN}
              autocomplete="off"
            />
            <FormField
              {...fieldProps("port")}
              label={copy.portLabel}
              hint={copy.portHint}
              placeholder={copy.portPlaceholder}
              required
              type="number"
              min={1}
              max={65535}
              step={1}
              autocomplete="off"
            />
            <FormField
              {...fieldProps("user")}
              label={copy.userLabel}
              hint={copy.userHint}
              placeholder={copy.userPlaceholder}
              required
              pattern={USER_PATTERN}
              autocomplete="off"
            />
            <FormField
              {...fieldProps("proxy_jump")}
              label={copy.proxyJumpLabel}
              hint={copy.proxyJumpHint}
              placeholder={copy.proxyJumpPlaceholder}
              pattern={JUMP_PATTERN}
              autocomplete="off"
            />
            <FormField
              {...fieldProps("password")}
              label={copy.passwordLabel}
              hint={copy.passwordHint}
              placeholder={copy.passwordPlaceholder}
              required
              type="password"
              autocomplete="new-password"
            />
            <div class="osd-actions">
              <button type="submit" disabled={deploying}>
                {deploying ? copy.deploying : copy.deployButton}
              </button>
            </div>
          </form>

          {deployError && (
            <p class="osd-warning" role="alert">
              {deployError}
            </p>
          )}

          {deployResult && (
            <div class="osd-card" role="status">
              <h5>{copy.deployResultTitle}</h5>
              <p>
                <code>{deployResult.alias}</code> · {deployResult.user}@
                {deployResult.hostname}:{deployResult.port}
              </p>
              <div class="osd-actions">
                <span
                  class="osd-badge"
                  data-tone={deployResult.key_deployed ? "verified" : "candidate"}
                >
                  {deployResult.key_deployed ? copy.keyDeployed : copy.keyNotDeployed}
                </span>
                <span
                  class="osd-badge"
                  data-tone={deployResult.passwordless_verified ? "verified" : "candidate"}
                >
                  {deployResult.passwordless_verified
                    ? copy.passwordlessVerified
                    : copy.passwordlessFailed}
                </span>
              </div>
              {deployResult.detail && <p class="osd-muted">{deployResult.detail}</p>}
              {deployResult.key_deployed && (
                <div class="osd-actions">
                  <button type="button" onClick={() => void handleProbe()} disabled={probing}>
                    {probing ? copy.probing : copy.probeButton}
                  </button>
                </div>
              )}
            </div>
          )}

          {probeError && (
            <p class="osd-warning" role="alert">
              {probeError}
            </p>
          )}
          {probeResult && <ProbeResult probe={probeResult} copy={copy} />}
        </div>
      ) : (
        <div role="tabpanel" id={panelLocalId} aria-labelledby={tabLocalId}>
          <p class="osd-info-note" role="note">
            {copy.localIntro}
          </p>
          {!catalog && (
            <p
              class={catalogError ? "osd-warning" : "osd-muted"}
              role={catalogError ? "alert" : "status"}
            >
              {catalogError || copy.catalogLoading}{" "}
              {catalogError && (
                <button type="button" onClick={() => setCatalogAttempt((value) => value + 1)}>
                  {copy.catalogRetry}
                </button>
              )}
            </p>
          )}
          <div class="osd-field">
            <span id={`osd-mirror-label-${uid}`} class="osd-field-hint">
              {copy.mirrorLabel}
            </span>
            <div
              class="osd-segments"
              role="group"
              aria-labelledby={`osd-mirror-label-${uid}`}
            >
              {mirrors.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  data-mirror={item.id}
                  aria-pressed={mirrorMeta?.id === item.id}
                  onClick={() => {
                    setMirror(item.id);
                    discardPlan();
                  }}
                >
                  {resolvedLang === "en" ? item.title_en : item.title_zh}
                </button>
              ))}
            </div>
            {mirrorMeta && (
              <span class="osd-muted">
                {copy.mirrorHint} PyPI <code>{mirrorMeta.pypi_index_url}</code> · CRAN{" "}
                <code>{mirrorMeta.cran_url}</code>
              </span>
            )}
          </div>

          <div class="osd-field">
            <span id={`osd-presets-label-${uid}`} class="osd-field-hint">
              {copy.presetsLabel}
            </span>
            <div
              class="osd-host-grid"
              role="group"
              aria-labelledby={`osd-presets-label-${uid}`}
            >
              {availablePresets.map((preset) => {
                const title = resolvedLang === "en" ? preset.title_en : preset.title_zh;
                const description =
                  resolvedLang === "en" ? preset.description_en : preset.description_zh;
                const selected = selectedPreset?.id === preset.id;
                return (
                  <button
                    key={preset.id}
                    type="button"
                    class="osd-host-card"
                    data-preset-id={preset.id}
                    aria-pressed={selected}
                    onClick={() => {
                      setSelectedPresetId(preset.id);
                      discardPlan();
                    }}
                  >
                    <strong>{title}</strong>
                    <span class="osd-muted">{description}</span>
                    <span class="osd-badge">{copy.diskSize(preset.estimated_disk_gb)}</span>
                    <span class="osd-muted">
                      {copy.pythonLabel} {preset.python_version}:{" "}
                      {preset.python_packages.join(", ")}
                    </span>
                    <span class="osd-muted">
                      {copy.rLabel}: {preset.r_packages.join(", ")}
                    </span>
                  </button>
                );
              })}
            </div>
          </div>

          <label class="osd-check">
            <input
              type="checkbox"
              checked={includeR}
              aria-invalid="false"
              onChange={(event) => {
                setIncludeR((event.currentTarget as HTMLInputElement).checked);
                discardPlan();
              }}
            />
            <span>{copy.includeRLabel}</span>
          </label>

          <div class="osd-actions">
            <button
              type="button"
              data-action="install-preset"
              onClick={() => void handleInstall()}
              disabled={installing || !selectedPreset}
            >
              {installing ? copy.planning : copy.planButton}
            </button>
          </div>

          {plan && (
            <div class="osd-card">
              <p role="status">{copy.planReady}</p>
              <ol aria-label={copy.planTitle}>
                {plan.map((step, index) => (
                  <li key={index}>
                    {resolvedLang === "en" ? step.title_en : step.title_zh}
                    <pre class="osd-data">
                      <code>{step.command}</code>
                    </pre>
                  </li>
                ))}
              </ol>
            </div>
          )}
          {installError && (
            <p class="osd-warning" role="alert">
              {installError}
            </p>
          )}
        </div>
      )}
    </section>
  );
}
