import { copyLookup, type CopyTable } from "../../i18n/copy";

/**
 * The one context-help FAQ, shared by onboarding and Settings so the same
 * question is never answered twice by two bespoke blocks. Each entry renders
 * as a native <details> disclosure: keyboard and touch work without extra
 * handlers. Callers pick the topics that fit the surface; a view renders at
 * most one of these.
 *
 * The copy states the current behaviour only: ChatGPT plan authorization is
 * self-host personal auth done on the machine running OpenSciDesk (there is
 * no remote sign-in in the web UI), an empty model list is answered by manual
 * entry, and updates come from the locally configured update source.
 */
export type FaqTopic =
  | "plan"
  | "models"
  | "updates"
  | "install"
  | "usage"
  | "env"
  | "ssh"
  | "privacy"
  | "writing";

const COPY: CopyTable = {
  zh: {
    "osd.faq.plan.q": "ChatGPT 订阅和 API Key 有什么区别？",
    "osd.faq.plan.a":
      "ChatGPT 订阅使用个人 ChatGPT 账号的订阅额度。授权由应用所有者在服务所在机器的终端运行 openscidesk chatgpt-plan login 完成（网页界面没有远程登录入口）；若服务部署在远程主机，可在本地通过 SSH 端口转发打开回环链接，或运行 openscidesk chatgpt-plan login --manual 在本地浏览器确认后粘贴回调地址。OpenSciDesk 遵循 OpenAI 独立授权规范，不跨应用复用其他工具的登录文件；API Key 则按模型配置档单独填写，两者凭据均只保存在本机。",
    "osd.faq.models.q": "拉取不到模型列表怎么办？",
    "osd.faq.models.a":
      "端点可能因网络、权限或网关限制不返回模型列表。此时直接手动填写模型 ID 即可保存。「本机目录」不会自动探测，模型 id 同样需要手填；专家模式下可先「扫描本机」查找 Ollama、LM Studio、vLLM 与 llama.cpp。",
    "osd.faq.updates.q": "「检查更新」从哪里更新？",
    "osd.faq.updates.a":
      "更新读取本机配置的更新源，在本机下载并应用，完成后服务自动重启。未配置更新源时会显示「尚未设置本机更新源」；受管部署中更新由管理员管理。OpenSciDesk 是自托管应用，没有在线账号服务。",
    "osd.faq.install.q": "Windows 和 macOS 安装包首次打开被拦截怎么办？",
    "osd.faq.install.a":
      "这是未签名社区安装包的常见提示，不用担心。Windows 双击 .exe 安装时若出现 SmartScreen，点「更多信息 → 仍要运行」即可；安装包已内置 Ubuntu 24.04 WSL2 运行环境，若这台电脑从未启用过 WSL2，在启动页点「启用 WSL2」并按提示重启一次。macOS 打开 .dmg 后把应用拖进「应用程序」，首次启动若被 Gatekeeper 拦截，右键点按应用选「打开」，或到「系统设置 → 隐私与安全性」点「仍要打开」。装好后不需要自己安装 Python、R 或 Docker。",
    "osd.faq.usage.q": "怎么连接模型？用量和费用在哪里看？",
    "osd.faq.usage.a":
      "打开「设置 → 模型与账号」，可以用 ChatGPT 账号一键登录（在系统浏览器完成授权后返回应用），也可以填自己的 API Key 或兼容接口（OpenAI 兼容、Anthropic 兼容、Gemini 兼容或本地 Ollama 等），凭据只保存在本机。输入框工具栏的「用量」胶囊会打开「用量与费用」面板，按今日 / 7 天 / 30 天 / 全部查看 Token、调用和费用估算（USD）；订阅或本地模型显示「订阅/本地」（英文界面 Plan / Local），不会显示容易误解的 $0，暂时没有单价的模型显示「未定价」，也可以按每百万 Token 填写自己的 USD 单价。应用不发送遥测。",
    "osd.faq.env.q": "Python / R 环境怎么一键配好？四个状态灯分别看什么？",
    "osd.faq.env.a":
      "打开「设置 → 计算与服务器」，在环境向导里切到「本机 Python / R 环境」：先选清华 TUNA、中科大 USTC 或官方镜像源，再选临床统计、单细胞多组学或学术写作等预设，点一下即可生成并执行安装方案，还可以勾选同时安装 R 依赖。镜像源会同步用于 PyPI、Conda 和 CRAN。装好后到「设置 → 诊断」看四灯环境体检：Model（模型与授权）、Runtime（本机 Python / R 与常用包）、Scholarly（写作技能与文献检索工具）、Storage（数据目录可写与剩余空间）；哪盏灯不是绿色，点旁边的按钮就能直接处理。",
    "osd.faq.ssh.q": "怎样连接我自己的实验室或学校服务器？",
    "osd.faq.ssh.a":
      "OpenSciDesk 不预置任何机构或医院服务器地址，全部由你自己填写。打开「设置 → 计算与服务器」→「远程服务器 SSH」，填写别名、内网或公网主机地址（例如 203.0.113.10）、端口和用户名，需要跳板机时再填 user@host 或已配置的 SSH 别名。一次性服务器密码只存在于当前页面内存，仅用于第一次把你的本机 SSH 公钥部署到服务器，不会写入磁盘、配置或日志，也不在报错中回显，部署完成立即清除。之后点「部署 SSH 公钥并验证免密登录」，再点「探测远程科研环境」即可。连接失败时会明确提示是认证、域名解析、主机不可达还是超时问题。",
    "osd.faq.privacy.q": "临床数据发给云端模型前怎样保护患者隐私？",
    "osd.faq.privacy.a":
      "先把表格交给本机的「数据健康与隐私预检」（零 Token 消耗），它会检查行列与缺失情况、编码，并识别身份证号、手机号、患者姓名、病历号、邮箱、地址和出生日期等隐私信息；界面上只显示脱敏示例，不返回原始隐私值。发现高风险信息时，点「一键本地匿名化后再分析（映射表仅存本机）」，会在同一工作区生成用 PAT_0001、ID_0001、TEL_0001 等可读编号替换后的副本，再交给模型分析。可逆映射文件保存在工作区之外的 ~/.openscidesk/pii-mappings 本地目录，只有你可读，不会随工作区上传，也不会打进分享包，需要时可在本机还原原始表格。",
    "osd.faq.writing.q": "论文写作规范、实验室配置分享和 Word 三线表导出在哪里？",
    "osd.faq.writing.a":
      "应用内置 cn-academic-writing 学术写作技能：默认要求用词与证据强度一致（观察性结果用「相关 / 关联」而非因果表述）、区分实测数据与文献和推断、不编造数字或引文，并清理常见 AI 套话；可在「设置 → 审阅与写作」的「写作偏好」里修改，不会覆盖你的自定义。同一页底部的「实验室配置档案」可以导出可分享的 .osd-profile 文件，包含写作规范、启用的技能、MCP 预设等非敏感偏好；导出和导入都会自动移除 API Key、Token、密码、Cookie、私钥、SSH 主机、主机名和 IP 地址等敏感信息，且只列出被移除的字段路径，不显示具体值。会话检查器里的「一键交付导出」还能打包图表、统计方法与清单，并为指定 CSV / TSV 表格生成投稿用的 Word 三线表 .docx（例如 xxx_three_line.docx）。",
  },
  en: {
    "osd.faq.plan.q": "How does a ChatGPT plan differ from an API key?",
    "osd.faq.plan.a":
      "The ChatGPT plan uses your personal ChatGPT subscription. Authorization happens on the computer running OpenSciDesk: the app owner runs openscidesk chatgpt-plan login in a terminal and confirms in that machine's browser; the web UI has no remote sign-in. An API key is entered per model profile (or comes from the environment). Both credentials stay on this machine.",
    "osd.faq.models.q": "What if no model list is returned?",
    "osd.faq.models.a":
      "An endpoint may return no model list (network, permission, or gateway limits). Enter the model ID manually and save. The local catalogue is not probed, so its model id is typed too; in Expert mode, Scan this machine first looks for Ollama, LM Studio, vLLM, and llama.cpp.",
    "osd.faq.updates.q": "Where does \"Check for updates\" update from?",
    "osd.faq.updates.a":
      "Updates come from the update source configured on this machine, download and apply locally, and the service restarts afterwards. With no source configured it says the local update source is not set; on managed installs updates are handled by an administrator. OpenSciDesk is self-hosted; there is no online account service.",
    "osd.faq.install.q": "What if Windows or macOS blocks the installer on first launch?",
    "osd.faq.install.a":
      "This is a normal prompt for an unsigned community build, not a sign of trouble. On Windows, run the .exe installer and, if SmartScreen appears, click More info → Run anyway. The installer already includes an Ubuntu 24.04 WSL2 runtime; if WSL2 has never been enabled on that PC, click Enable WSL2 on the startup screen and reboot once when prompted. On macOS, open the .dmg and drag the app into Applications; if Gatekeeper blocks the first launch, right-click the app and choose Open, or go to System Settings → Privacy & Security and click Open Anyway. You do not need to install Python, R, or Docker yourself.",
    "osd.faq.usage.q": "How do I connect a model, and where are usage and cost shown?",
    "osd.faq.usage.a":
      "Open Settings → Models & Accounts. Sign in with your ChatGPT account in one click (authorize in your system browser, then return to the app), or enter your own API key or compatible endpoint (OpenAI-compatible, Anthropic-compatible, Gemini-compatible, or local Ollama). Credentials stay on this machine. The Usage pill in the composer toolbar opens the Usage & Cost panel, where Today / 7 days / 30 days / All show tokens, calls, and estimated cost in USD. Subscription and local models show Plan / Local instead of a misleading $0, and models without a known price show Unpriced; you can also enter your own USD prices per million tokens under Custom pricing. The app sends no telemetry.",
    "osd.faq.env.q": "How do I set up Python / R in one click, and what do the four status lights check?",
    "osd.faq.env.a":
      "Open Settings → Compute & Servers and switch the environment wizard to Local Python / R environment. Pick Tsinghua TUNA, USTC, or the Official upstream mirror, choose a preset such as clinical statistics, single-cell omics, or academic writing, and click once to generate and run the install plan; you can also tick to install R packages too. The mirror applies to PyPI, Conda, and CRAN together. Then open Settings → Diagnostics for the four-light Environment Doctor: Model (model and authorization), Runtime (local Python / R and core packages), Scholarly (writing skill and literature tools), and Storage (writable data folder and free space). If a light is not green, the button beside it takes you straight to the fix.",
    "osd.faq.ssh.q": "How do I connect my own lab or university server?",
    "osd.faq.ssh.a":
      "OpenSciDesk ships no institution or hospital server hosts; you enter every host yourself. Open Settings → Compute & Servers → Remote server SSH and fill in an alias, intranet or public host address (for example 203.0.113.10), port, and username; add a jump host as user@host or a configured SSH alias if needed. The one-time server password lives only in the current page's memory and is used only to deploy your local SSH public key on the first connection. It is never written to disk, configuration files, or logs, never echoed in errors, and is cleared as soon as deployment finishes. Then click Deploy SSH key and verify passwordless login, followed by Detect remote research environment. If a connection fails, it says whether the cause is authentication, DNS, an unreachable host, or a timeout.",
    "osd.faq.privacy.q": "How do I protect patient privacy before sending clinical data to a cloud model?",
    "osd.faq.privacy.a":
      "Run the local zero-token Data health and privacy pre-check first. It checks table shape, missing values, encoding, and detects ID numbers, phone numbers, patient names, medical record numbers, email addresses, street addresses, and dates of birth; it shows only masked samples and never returns raw PII values. When high-risk PII is found, click Anonymize locally before continuing to create a copy in the same workspace with readable IDs such as PAT_0001, ID_0001, and TEL_0001, then analyze that copy. The reversible mapping file stays outside the workspace in your local ~/.openscidesk/pii-mappings folder, is readable only by you, is never uploaded with the workspace or included in share bundles, and lets you restore the original table locally when needed.",
    "osd.faq.writing.q":
      "Where do I find the writing standard, shareable Lab Profile, and Word three-line table export?",
    "osd.faq.writing.a":
      "OpenSciDesk bundles the cn-academic-writing skill: by default it matches verbs to evidence strength (observational findings stay associational, not causal), separates measured data from literature and inference, never invents numbers or citations, and trims common AI filler phrases. You can edit it under Settings → Review & Writing → Writing preferences without losing your own custom rules. At the bottom of the same page, the Lab Profile card exports a shareable .osd-profile file with your writing profile, enabled skills, MCP presets, and other non-sensitive preferences. Export and import automatically strip API keys, tokens, passwords, cookies, private keys, SSH hosts, hostnames, and IP addresses; only stripped field paths are listed, never their values. In the session Inspector, One-click deliverable export bundles figures, tables, and a methods draft, and turns a chosen CSV / TSV table into a submission-style three-line Word .docx table (for example name_three_line.docx).",
  },
};

const ft = copyLookup(COPY);

const ENTRIES: Array<[FaqTopic, string, string]> = [
  ["plan", "osd.faq.plan.q", "osd.faq.plan.a"],
  ["models", "osd.faq.models.q", "osd.faq.models.a"],
  ["updates", "osd.faq.updates.q", "osd.faq.updates.a"],
  ["install", "osd.faq.install.q", "osd.faq.install.a"],
  ["usage", "osd.faq.usage.q", "osd.faq.usage.a"],
  ["env", "osd.faq.env.q", "osd.faq.env.a"],
  ["ssh", "osd.faq.ssh.q", "osd.faq.ssh.a"],
  ["privacy", "osd.faq.privacy.q", "osd.faq.privacy.a"],
  ["writing", "osd.faq.writing.q", "osd.faq.writing.a"],
];

export function HelpFaq({ topics }: { topics: FaqTopic[] }) {
  const wanted = new Set(topics);
  const entries = ENTRIES.filter(([topic]) => wanted.has(topic));
  if (!entries.length) return null;
  return (
    <div class="osd-faq">
      {entries.map(([topic, qKey, aKey]) => (
        <details key={topic} class="osd-faq-item" data-faq-topic={topic}>
          <summary>{ft(qKey)}</summary>
          <div class="osd-faq-body">{ft(aKey)}</div>
        </details>
      ))}
    </div>
  );
}
