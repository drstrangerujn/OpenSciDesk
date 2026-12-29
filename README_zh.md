# OpenSciDesk

[English](README.md)

> **下载后直接就能用：** 非计算机专业实验室成员请先看 [docs/lab-quickstart_zh.md](docs/lab-quickstart_zh.md)，包含 Windows / macOS 桌面安装、模型与用量、Python / R 环境、SSH 服务器、临床数据 PII 预检、`.osd-profile` 分享与投稿交付包。

OpenSciDesk 是一个可本机或私有服务器自部署的科研工作台，面向生信分析、科学计算与论文写作。它把持久 Python / R 内核、交互式产物画布、62 个可开关科研数据库、不破坏 Zotero 引用的 `.docx` 编辑和单目录本地存储（`~/.openscidesk`）整合到同一套界面里。

![OpenSciDesk 工作台首页：项目文件夹卡片与 52 周科研活动热力图](assets/screenshots/workbench-home.png)

## 核心优势

- **完全本地化、核心零外部依赖、彻底零遥测**：核心调度和 Web 服务只依赖 Python 标准库，遥测完全关闭（`telemetry_disabled: true`）；所有个人会话、记忆与产物集中保存在单个数据目录（默认 `~/.openscidesk`），本机回环访问免登录，通过反向代理挂到公网时支持密码和 Token 鉴权。
- **真正好用的左右联动交互画布**：对话旁直接打开科研图、数据表、PDF、分栏 LaTeX、`.docx` 和 3D 分子结构，支持多版本对比与溯源。**看图改图可以直接画圆、框选、自由套索或标点批注**，把标红区域截图和坐标发回下一轮让 AI 精准修改；内置 **3D 蛋白分子对接视图**（受体飘带 + 配体小分子 + 5Å 口袋表面 + 点击查看残基坐标），支持一键截取当前 3D 视角回传给 AI 调图。
- **持久 Python / R 内核 + 操作系统级沙箱 + Conda 环境隔离**：多步分析跨单元格保留内存变量，每次产出的文件自动版本化记录；底层通过系统沙箱（macOS Seatbelt / Linux 与 WSL2 `bubblewrap`）把分析代码关进安全沙箱，只能写当前工作区，读取不到你的 API Key、登录凭据和系统文件；界面内可直接管理 Conda 环境和补装科研包。
- **62 个免密钥学术数据源 + 搜索池 + 自定义 MCP 中心**：内置覆盖文献预印本、基因组调控与变异、单细胞与肿瘤多组学、蛋白结构与通路、药化代谢与临床试验、开放科学仓库共 6 大类 62 个学术连接器（可按类或单个自由开关，“打开才接、关掉不调”）；支持 Tavily / Exa / Parallel / Brave 多 Key 搜索池与免密钥学术回退；支持可视化增删 `stdio` / HTTP 第三方 MCP、探测工具开关与 `.mcp.json` 导入导出。
- **双槽独立审校（REV-01 至 REV-07）**：结果交付前先过确定性校验规则，再由独立配置的审校模型交叉复查、对照原始数据切片核验并自动修复，避免同一个模型“既写又审”。
- **不破坏引用的论文写作与安全复现分享**：改写 `.docx` 正文时不损坏 Zotero 引用域，改完在 Word 里仍可直接刷新和换文献样式；自带分栏 LaTeX 编辑器；可将单个研究会话导出为标准 **`.science.zip`（RO-Crate 1.1）** 复现包发给合作者，仅包含该会话的代码、Notebook、图表产物和审校记录，不打包 API 密钥、访问令牌或其他项目文件。
- **多模型统一接入、课题独立记忆与 52 周活动热力图**：一个工作台同时管 OpenAI、DeepSeek、GLM、任意兼容中转站（拉取模型列表后可勾选批量添加、折叠收纳）、本地 Ollama，并可在网页 **设置 → 模型与账号** 一键点击 **使用 ChatGPT 账号登录**（保留 `openscidesk chatgpt-plan login` 命令回退）；仅有个人 ChatGPT 订阅时，审校会自动优先选用轻量级模型档与低推理强度，并在未自定义轮次时默认按 2 轮收敛以节省额度；同课题跨对话共享记忆、不同课题默认隔离；首页带 3D 项目文件夹卡片与全宽 52 周科研活动热力图；另支持 SSH 远程集群（`nohup` / `at` / `Slurm` 与大文件留远端策略）、10 个 BioNeMo NIM 结构生物模型，以及一键导入历史 Claude Science 归档。

| 交互式科研画布 | 科研连接器与模型配置 |
| --- | --- |
| ![OpenSciDesk 交互式图表画布](assets/screenshots/workbench-canvas.png) | ![OpenSciDesk 连接器与模型配置](assets/screenshots/settings-connectors.png) |

---

## 实验室开箱即用桌面版（v0.6.0 新增）

完整步骤见 [docs/lab-quickstart_zh.md](docs/lab-quickstart_zh.md)。桌面版下载、安装后即可开始分析，无需手工配置 Python、R 或 Docker。

- **Windows / macOS 零基础安装**：Windows `.exe` 为原生 Rust + WebView2 应用，内置 Ubuntu 24.04 / `bubblewrap` / `openssh-client` WSL2 运行环境，未签名安装包按 SmartScreen 提示「更多信息 → 仍要运行」；macOS `.dmg` 为原生 Rust + `WKWebView` 应用，内置 Seatbelt 沙箱，首次启动按 Gatekeeper 提示右键「打开」。桌面包内置独立 Python 3.13，装好即可运行 Python 单元格。
- **模型接入与透明用量台账**：在 **设置 → 模型与账号** 一键使用 ChatGPT 账号登录，或配置任意 API Key / OpenAI 兼容接口；会话工具栏的实时「用量」胶囊可展开 **今日 / 7 天 / 30 天 / 全部**（`day` / `week` / `month` / `all`）汇总、每日用量与按模型统计，并支持按模型前缀自定义输入/缓存输入/输出单价（USD / 百万 Token）。订阅或本地模型显示「订阅/本地」（`Plan / Local`），未知模型显示「未定价」，不会误报 `$0`；台账仅保存在本地 `osd_usage.db`。
- **一键 Python / R 科研环境**：在 **设置 → 计算与服务器** 的环境向导选择清华大学 TUNA、中科大 USTC 或官方镜像源，一键生成 `clinical_stats`、`single_cell_omics`、`writing_lit_review` 三类预设的镜像安装方案（创建隔离环境、安装依赖、可选 R 包与自检），不含任何机构专用 SSH 配置。
- **自配置 SSH 远程服务器**：向导不预置主机地址，由你填写自己的内网或公网 IP（示例 `203.0.113.10`）与用户名；一次性密码仅留在页面内存中用于首次部署本地 SSH 公钥，不写入磁盘、配置文件、日志或错误信息；部署后自动只读探测远端 CPU、内存、GPU、Python、R 与 Conda / 虚拟环境。
- **临床数据隐私预检与可逆匿名化**：本地零 Token 生成 CSV / TSV / XLSX、BibTeX / RIS、PDF、`.h5ad`、`.rds` 数据健康卡片，自动识别 `UTF-8-SIG` / `UTF-8` / `GB18030` 编码，检测身份证号校验码、手机号、姓名、病历号、邮箱、地址与出生日期；只展示脱敏示例，发送云端模型前可在工作区本地生成匿名化副本，可逆映射表保存在工作区外的数据目录且权限为 `0600`。
- **内置 `cn-academic-writing` 写作规范与可分享实验室档案**：内置证据-动词对齐、去模板腔的学术写作预设（可随时自定义），支持一键导出 / 导入 `.osd-profile`；导出和导入都会自动移除 API Key、Token、密码、私钥、SSH 主机与所有 IPv4 地址，结果只列出被移除的字段路径。
- **投稿级交付包**：一键导出 `01_figures/`（检查 PNG 300 DPI 与同名矢量图提醒）、`02_tables/`（可自动生成 Word 三线表 `.docx`）、`03_methods/`（从实际执行代码确定性生成统计方法草稿，缺项以 `[TODO: ...]` 标出）、`MANIFEST.json` 以及固定时间戳与排序的确定性 ZIP。
- **四灯环境检查与通俗报错翻译**：诊断页显示模型与认证、运行环境、学术工具、存储空间四盏灯，支持一键跳转处理；常见报错（SSH 认证、缺 Python / R 包、编码、内存、磁盘、401/403/429、网络超时、文件不存在）自动翻译为说明与可点击操作。

**Phase 1 全栈性能优化（24 项已合并）**：274x–677x 产物快照目录剪枝、582x 长会话分支摘要视图、387x–3,104x 表格分页、127x Word 多 run 段落编辑、22.5x 更小的恢复配方数据库、4.9x–13x Cell 产物分批落盘同步、19x CSS 实时更新失效修复；同时完成首次启动 DDL 批处理（8.4x–14x）、FTS5 记忆检索（48x–265x）、检查点链投影（71x）、Notebook 日志依赖复用（8.4x–26x）、实时流恢复缓冲（15x–134x）、会话导出脱敏预筛（4.4x–66x）、未变文件哈希复用（178x）、恢复配方事实缓存（109x–247x）、`/attention` 批量查询（15.5x–27x）、归档检索范围收窄（11x–18.3x）、私有路径预筛（约 21x）、技能解析复用（17x–21x）、Notebook 增量输出追加（8x–389x）、结构化 diff 匹配（55x–1,579x）、审阅占位符扫描、检查点新 blob 分批同步与工作区捕获路径优化。

---

## 安装指南

普通个人电脑（Mac / Windows，无服务器）推荐直接使用**独立桌面应用包**；开发者或私有服务器部署可使用**发给 AI 一句话安装版**或**详细手动安装版**。

### 方式一：独立桌面应用安装包（推荐普通个人电脑）

可直接在 [GitHub Releases](https://github.com/drstrangerujn/OpenSciDesk/releases/latest) 下载预构建安装包（版本更新记录见 [CHANGELOG.md](CHANGELOG.md)）。桌面端安装包默认采用**轻量化精简封装**，内置独立 Python 3.13、`PyJWT[crypto]`（ChatGPT OAuth 依赖）与轻量文档解析工具，安装后即可运行 Python 代码；需要在本机跑统计、单细胞、机器学习或药物化学时，可在 **设置 → 计算与服务器** 按需安装扩展包（如需离线全量科研栈构建可设 `BUNDLE_PROFILE=full`），也可直接在界面添加自己的远程 Linux 服务器运行大任务。如需 R 内核，请先在本机安装 R 或 `micromamba` 后执行 `openscidesk setup`：

- **macOS（`OpenSciDesk-<version>-macos-arm64.dmg`）**：统一架构的 Rust + `WKWebView` 原生桌面应用（`OpenSciDesk.app`），内置 Seatbelt 沙箱与系统浏览器 OAuth 跳转。将 `OpenSciDesk.app` 拖入 **Applications（应用程序）**；由于当前为本地自签名版本，首次打开需按 macOS Gatekeeper 提示右键 **打开**（或在系统设置 → 隐私与安全性中点 **仍要打开**），进入后在 **设置 → 模型与账号** 登录 ChatGPT 或配置 API 密钥即可。
- **Windows（`OpenSciDesk-<version>-windows-x86_64-setup.exe`）**：标准 Windows 安装程序（`.exe`），部署原生 Rust + `Microsoft Edge WebView2` 桌面应用（`OpenSciDesk.exe`，无需 `.NET 8` 运行时，自动创建桌面与开始菜单图标及系统卸载入口），随包内置极简 Ubuntu 24.04 + `bubblewrap` + `openssh-client` WSL2 运行环境，无需去商店手装 Ubuntu。若电脑此前从未启用过 WSL2，可在启动页一键点击开启并按系统提示重启一次；未签名安装包首次运行如遇 SmartScreen 拦截，点「更多信息 → 仍要运行」即可。（备选绿色压缩包构建脚本：`scripts/desktop/build_windows_app.sh`。）
- **Linux（`OpenSciDesk-<version>-linux-x86_64.tar.gz`）**：绿色可重定位压缩包，配备无 GTK 依赖的轻量 Rust 启动器（直接运行 `./OpenSciDesk`，可选执行 `./install.sh` 写入应用菜单）。

如需从源码自行打包桌面端：

```sh
bash scripts/desktop/build_macos_app.sh          # macOS arm64 / x86_64 .dmg
bash scripts/desktop/build_linux_bundle.sh       # Linux x86_64 / aarch64 .tar.gz
bash scripts/desktop/build_windows_installer.sh  # Windows x86_64 安装包 .exe (WebView2 + WSL2)
```

---

### 方式二：发给 AI 一句话安装版

直接把下面这句话复制发给 Claude Code、Codex、Cursor、Antigravity 或任意带终端权限的 AI 编程助手，它会自动判断系统环境、建虚拟环境并启动出访问地址：

> 请帮我从 https://github.com/drstrangerujn/OpenSciDesk 克隆并部署 OpenSciDesk：先判断当前系统（macOS 直接本地安装、Linux 需确保安装 `bubblewrap >= 0.8.0`、Windows 不走原生内核而是在 WSL2 Ubuntu 24.04 内安装并配好 `bubblewrap`），在独立 Python 3.10+ 虚拟环境 `.venv` 中执行 `pip install -e .`（若 Python >= 3.11 同时安装 `.[science,chatgpt-plan]`），运行 `openscidesk doctor --osd-only` 自检通过后在 `127.0.0.1:8760` 启动服务（无图形界面或 WSL2 加 `--no-browser`），最后把浏览器访问地址发给我。

如果是部署在远程服务器上需要设登录密码，在末尾补一句：`并用 openscidesk set-password 设置一个访问密码`。

---

### 方式三：详细手动安装版

#### 1. 支持端与环境要求

| 平台 | 支持情况 | 沙箱机制 | 运行形态 |
| --- | --- | --- | --- |
| **macOS**（Apple Silicon / Intel） | 原生支持 | 系统自带 Seatbelt | 终端启动服务，浏览器本地访问 |
| **Linux**（桌面 / 云服务器） | 原生支持 | `bubblewrap`（需 `>= 0.8.0`） | 本机或服务器运行服务，浏览器访问 |
| **Windows** | **通过 WSL2 (Ubuntu 24.04) 支持** | WSL2 内的 `bubblewrap` | 在 WSL2 Ubuntu 里跑后台，直接在 Windows 浏览器打开 `http://127.0.0.1:8760`（原生 PowerShell 无法提供内核隔离，代码层会拒绝直接启动） |

运行环境中需要准备：
- **Python**：**3.10+**（如需装 `science` / `singlecell` / `chemistry` 扩展，建议 **3.11+**）
- **Git**：用于拉取代码仓库
- **`bubblewrap`（仅 Linux / WSL2）**：Linux 轻量级内核沙箱工具，用于在跑 Python / R 分析代码时把内核与本机密钥、系统文件隔离开；macOS 自带 Seatbelt，无需额外安装
- **R（可选）**：仅跑 R 代码单元时需要（`Rscript` 在 `PATH` 中）
- **Node.js（可选）**：仅改写 `frontend/` 前端源码时需要 **20+**（仓库已自带编译好的前端产物）

---

#### 2. 分平台安装与启动

##### macOS

1. 确认已安装 Python 3.10+ 与 Git（例如通过 Homebrew：`brew install python@3.12 git`）。
2. 在终端依次执行：

```sh
git clone https://github.com/drstrangerujn/OpenSciDesk.git
cd OpenSciDesk
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
# 推荐加装常用科研计算包（需 Python >= 3.11）：
python -m pip install -e ".[science,chatgpt-plan]"

openscidesk doctor --osd-only
openscidesk serve --host 127.0.0.1 --port 8760
```

##### Linux（Ubuntu / Debian）

1. 先安装 Python 虚拟环境工具、Git 和 `bubblewrap`（需 0.8.0+）：

```sh
sudo apt update
sudo apt install -y python3 python3-venv git bubblewrap
bwrap --version
```

2. 拉取仓库、安装并启动：

```sh
git clone https://github.com/drstrangerujn/OpenSciDesk.git
cd OpenSciDesk
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
# 推荐加装常用科研计算包（需 Python >= 3.11）：
python -m pip install -e ".[science,chatgpt-plan]"

openscidesk doctor --osd-only
# 本机带桌面环境：
openscidesk serve --host 127.0.0.1 --port 8760
# 无图形界面云服务器：
openscidesk serve --no-browser --host 127.0.0.1 --port 8760
```

无图形界面的服务器可另开终端执行 `openscidesk url` 获取登录地址，公开或远程访问前建议先用 `openscidesk set-password` 设置登录密码。

##### Windows（通过 WSL2 Ubuntu 24.04）

为保证分析代码始终在沙箱隔离环境中运行，Windows 端通过 WSL2 运行后台服务，操作界面依然在 Windows 自己的浏览器里打开：

1. 用**管理员身份打开 PowerShell**，安装 Ubuntu 24.04（按提示重启后打开 Ubuntu 并创建好 Linux 用户名密码）：

```powershell
wsl --install -d Ubuntu-24.04
wsl -l -v   # 确认 Ubuntu-24.04 的 VERSION 为 2
```

2. 打开 **Ubuntu 24.04 (WSL2)** 终端，执行：

```sh
sudo apt update
sudo apt install -y python3 python3-venv git bubblewrap
git clone https://github.com/drstrangerujn/OpenSciDesk.git
cd OpenSciDesk
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
# 推荐加装常用科研计算包（需 Python >= 3.11）：
python -m pip install -e ".[science,chatgpt-plan]"

openscidesk doctor --osd-only
openscidesk serve --no-browser --host 127.0.0.1 --port 8760
```

3. 直接在 **Windows 浏览器**（Edge / Chrome）打开 **`http://127.0.0.1:8760`** 即可（WSL2 默认自动转发本机回环端口）。

#### 按需加装可选扩展

```sh
# 常用科研计算包（numpy, pandas, matplotlib, scikit-learn，需 Python >= 3.11）
python -m pip install -e ".[science]"

# ChatGPT 订阅账号授权登录支持（openscidesk chatgpt-plan login）
python -m pip install -e ".[chatgpt-plan]"

# 单细胞分析 / 化学信息学扩展（需 Python >= 3.11）
python -m pip install -e ".[singlecell]"
python -m pip install -e ".[chemistry]"
```

---

#### 3. 配置模型、连接器与访问密码

打开网页后点 **自定义 / 设置 → 模型与账号**，填入服务商 API 地址和密钥，拉取模型列表后可勾选批量添加。

| 配置项 | 操作说明 |
| --- | --- |
| OpenAI / DeepSeek / GLM / 兼容中转接口 | 选对应协议，填入 Base URL 和 API Key，拉取模型列表后勾选添加。 |
| Ollama 本地模型 | 启动 Ollama 并拉取模型后，填入本地服务地址（如 `http://127.0.0.1:11434/v1`）和模型名。 |
| ChatGPT 订阅授权 | 在网页 **设置 → 模型与账号** 直接点击 **使用 ChatGPT 账号登录**（本机回环自动回传，远程服务器支持粘贴回调 URL；仍保留 `openscidesk chatgpt-plan login` 命令回退）。仅绑定单一 ChatGPT 订阅时，审校会自动优先选用轻量级模型与低推理强度，未自定义轮次时默认 2 轮收敛以节省额度。 |
| 62 个连接器与自定义 MCP | 在 **设置 → 数据与检索**（切到右上角 **专家** 模式）自由开关内置学术数据库，或新增 `stdio` / HTTP 第三方 MCP。 |
| 远程/公网访问密码 | 执行 `openscidesk set-password` 设置网页登录密码，再配合反向代理开放公网访问。 |

---

## 数据存放、迁移与安全分享

OpenSciDesk 严格区分**程序代码**和**个人数据**：

- 本仓库是纯程序框架，你在本地做的任何分析、对话、密钥都不会进入代码仓库。
- 所有运行数据集中存放在同一个数据目录（默认 `~/.openscidesk/`，可通过 `OPENSCIDESK_DATA_DIR` 或 `OPENAI4S_DATA_DIR` 随时改路径），不会东一块西一块散落系统各处：主库 `openai4s.db`、记忆库 `osd_knowledge.db`、侧栏会话 `osd_aside.db`、产物目录 `artifacts/`、工作区 `agent-workspaces/`、自定义技能 `user-skills/` 与领域包 `private-domain-packs/`。

| 使用场景 | 正确做法 |
| --- | --- |
| **自己换电脑或迁移服务器** | 先停掉服务，直接打包复制整个 `~/.openscidesk/` 目录到新机器，设置 `OPENSCIDESK_DATA_DIR` 指向它即可接续使用（若项目绑定的外部绝对路径或本机 Conda 环境路径有变化，在新机器重新关联一下即可）。 |
| **把研究结果分享给同事或合作者** | **不要直接把 `~/.openscidesk/` 或 `openai4s.db` 打包发给别人**——因为 `openai4s.db` 里保存着你的 API 密钥，目录里还有 `access-token` 和授权凭据。正确做法是在会话中导出 **`.science.zip`（RO-Crate 1.1 复现包）**，其中仅包含该会话的代码、Notebook、图表产物和审校记录，不打包密钥、登录令牌或其他私人项目。 |

---

## 私有服务器部署与安全

- **systemd 常驻服务**：见 [deploy/systemd/openscidesk.service.example](deploy/systemd/openscidesk.service.example)。
- **Cloudflare Tunnel + Access**：见 [deploy/cloudflare-tunnel.example.yml](deploy/cloudflare-tunnel.example.yml)，配合 `OPENAI4S_TRUSTED_PROXY_ORIGINS` 与 `openscidesk set-password`，可执行 `openscidesk url --public-url https://science.example.com` 生成一次性登录链接。
- **Docker Compose**：见 [deploy/docker-compose.yml](deploy/docker-compose.yml) 与 [docs/docker.md](docs/docker.md)。
- **安全与贡献规范**：详见 [SECURITY.md](SECURITY.md)、[CONTRIBUTING.md](CONTRIBUTING.md)、[LICENSE](LICENSE) 与 [NOTICE](NOTICE)。

## 导入 Claude Science 历史归档

如果你之前使用过 Claude Science，可以把旧归档一键导入当前 OpenSciDesk 数据目录：

```sh
openscidesk import-claude-science --db ~/.claude-science/orgs/'<org>'/operon-cli.db
```

---

## 致谢

感谢 [PKU-YuanGroup](https://github.com/PKU-YuanGroup) 开源的 [OpenAI4S](https://github.com/PKU-YuanGroup/OpenAI4S)（MIT 许可证）作为底层运行时与内核基础，其余第三方开源致谢见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。
