# OpenSciDesk

[English ↓](#english)

OpenSciDesk 是一个运行在自己电脑上的科研工作台，用来做医学统计、生信分析、文献检索和论文改稿。程序与数据都在本地目录 `~/.openscidesk` 中保存，不上传遥测数据。

![OpenSciDesk 工作台首页](assets/screenshots/workbench-home.png)

## 三步开始用

1. **下载安装**
   打开 [最新下载页（Releases）](https://github.com/drstrangerujn/OpenSciDesk/releases/latest)，按电脑系统选一个文件：
   - **Windows**：下载 `OpenSciDesk-*-windows-x86_64-setup.exe` 并双击安装。若出现 SmartScreen 未签名提示，先点“更多信息”，再点“仍要运行”。
   - **macOS（Apple Silicon）**：下载 `OpenSciDesk-*-macos-arm64.dmg`，把 `OpenSciDesk.app` 拖进“应用程序”。首次打开若被拦截，右键图标选“打开”，或到系统设置的“隐私与安全性”里点“仍要打开”。
   - **Linux**：下载 `OpenSciDesk-*-linux-x86_64.tar.gz`，解压后直接运行 `./OpenSciDesk`（可选运行 `./install.sh` 添加应用菜单入口）。

2. **连接模型**
   打开软件，进入“设置”里的“模型与账号”，点击“使用 ChatGPT 账号登录”，或者填入你自己的 API Key（支持 OpenAI、DeepSeek、GLM、其他兼容接口和本地 Ollama）。聊天输入框上方会显示 Token 用量和费用估算；使用订阅账号或本地模型时标注为“订阅/本地”，不会误显示为 `$0`。

3. **开始分析**
   把 CSV/Excel 表格、文献 PDF、Word 稿件或数据文件直接拖进窗口，或者点首页的医学科研起步模板（临床统计、单细胞、文献综述、论文改稿等）即可开始。

## 常用科研功能

- **本地代码运行与图表修改**：桌面版自带隔离的 Python 环境（另支持接入本地 R），每一步分析的变量都会保留。右侧直接查看图表、表格、PDF 和 3D 蛋白结构；图上有要改的地方，可以直接圈选或框选并写说明，模型会结合标注位置修改图片。
- **临床数据隐私检查与脱敏**：拖入表格后先在本地检查文件编码和患者敏感字段（姓名、身份证号、手机号、病历号、邮箱、地址、出生日期等），不消耗 Token。发给云端模型前可一键生成匿名副本，还原对照表只保存在工作区外的本地目录（权限 `0600`）。
- **文献与生物医学数据库**：内置 62 个常用文献、基因组、单细胞、蛋白结构、临床试验和开放数据仓库连接器，按需开关；也可以在界面里添加自己的 MCP 工具。
- **离线科研工具箱**：在本地零 Token 完成样本量与检验效能计算、统计检验建议、期刊图片 DPI 与尺寸检查、STROBE/CONSORT/PRISMA/ARRIVE/TRIPOD-AI 报告清单自查、BibTeX/RIS 引文查重，以及 Python/R 代码复现检查。
- **论文改稿与投稿打包**：修改 `.docx` 稿件时保留 Zotero 引用域，支持分栏编辑 LaTeX，内置中文学术写作规范（可自行调整）。分析完成后可一键导出检查过的图片、Word 三线表和统计方法草稿。
- **环境配置、远程服务器与课题组共享**：在“设置”里的“计算与服务器”中，可按清华大学 TUNA、中科大 USTC 或官方镜像生成 Python/R 常用包安装方案；需要跑大任务时，可自行填入服务器 IP、用户名和一次性密码完成 SSH 公钥配置（软件不预置任何医院或机构主机信息）。课题组的写作和检索配置可导出为 `.osd-profile` 分享，导出和导入都会自动剔除密钥、密码、私钥、SSH 主机与 IPv4 地址。

## 常见问题与进阶文档

- **Windows 提示启用 WSL2**：电脑此前没开过 WSL2 时，在软件启动页点击开启按钮，按提示重启一次即可，内置运行环境会自动完成初始化。
- **数据备份与分享**：个人对话、记忆、API 密钥和结果文件都在 `~/.openscidesk`。换电脑时直接复制迁移该目录即可；要把某次分析发给同事或合作者，请在软件内使用“导出会话包”，不要直接发送整个 `~/.openscidesk` 目录或 `openai4s.db`。
- **更多文档**：[新手图文手册](docs/lab-quickstart_zh.md) · [离线科研工具箱说明](docs/research-toolkit_zh.md) · [部署与启动说明](docs/startup-guide.md) · [更新日志](docs/CHANGELOG.md) · [安全说明](.github/SECURITY.md)

<details>
<summary>从源码运行（开发者或服务器用户）</summary>

需要 Python 3.10 以上（安装 `science` / `chatgpt-plan` 扩展建议 3.11 以上）和 Git；Linux 与 WSL2 另需安装 `bubblewrap >= 0.8.0`，macOS 使用系统自带沙箱。

```sh
git clone https://github.com/drstrangerujn/OpenSciDesk.git
cd OpenSciDesk
python3 -m venv .venv && . .venv/bin/activate
python -m pip install -e ".[science,chatgpt-plan]"
openscidesk doctor --osd-only
openscidesk serve --host 127.0.0.1 --port 8760
```

如需从头构建各平台桌面安装包，可执行 `bash scripts/desktop/build_macos_app.sh`、`bash scripts/desktop/build_linux_bundle.sh` 或 `bash scripts/desktop/build_windows_installer.sh`。服务器反向代理部署请先运行 `openscidesk set-password` 设置网页登录密码。

</details>

## 致谢与协议

本项目采用 [MIT 协议](LICENSE)。感谢 [PKU-YuanGroup/OpenAI4S](https://github.com/PKU-YuanGroup/OpenAI4S)（MIT 协议）提供的底层运行时与内核基础，其他第三方开源声明见 [NOTICE](NOTICE)。

---

## English

OpenSciDesk is a local research workbench for medical statistics, bioinformatics, literature search, and manuscript drafting. Code execution, sessions, and output files stay in `~/.openscidesk` on your own machine with telemetry disabled.

### Quick Start in Three Steps

1. **Install**
   Download the installer for your system from the [latest GitHub Release](https://github.com/drstrangerujn/OpenSciDesk/releases/latest):
   - **Windows**: Run `OpenSciDesk-*-windows-x86_64-setup.exe`. If SmartScreen warns about an unsigned installer, click **More info**, then **Run anyway**.
   - **macOS (Apple Silicon)**: Open `OpenSciDesk-*-macos-arm64.dmg` and drag `OpenSciDesk.app` to **Applications**. On first launch, right-click the app and choose **Open** (or allow it in **System Settings > Privacy & Security**).
   - **Linux**: Extract `OpenSciDesk-*-linux-x86_64.tar.gz` and run `./OpenSciDesk` (optional: run `./install.sh` to add a desktop menu entry).

2. **Connect a Model**
   Open **Settings > Models & Accounts** and click **Continue with ChatGPT**, or add an API key (OpenAI, DeepSeek, GLM, OpenAI-compatible endpoints, or local Ollama). A live Usage pill above the composer shows token counts and estimated costs; subscription and local models display **Plan / Local** instead of `$0`.

3. **Start Your Analysis**
   Drag a CSV/Excel table, PDF paper, Word manuscript, or dataset into the window, or click a starter template on the home screen (clinical statistics, single-cell analysis, literature review, manuscript editing, and more).

### Key Research Features

- **Local code execution and visual canvas**: Bundles an isolated Python environment (R is also supported) with persistent variables across steps. View plots, tables, PDFs, and 3D protein structures beside the chat, and circle or box figure regions so the model revises the exact area you marked.
- **Clinical PII pre-check and reversible anonymization**: Inspect encodings and sensitive columns (names, national IDs, phone numbers, MRNs, emails, addresses, dates of birth) locally at zero token cost. Generate an anonymized copy before calling a cloud model; the mapping file stays outside the workspace with `0600` permissions.
- **Literature and biomedical databases**: Includes 62 toggleable connectors covering literature, genomics, single-cell data, protein structures, clinical trials, and open repositories, plus a graphical manager for custom MCP tools.
- **Offline research toolkit**: Zero-token local tools for sample size and power calculation, statistical test selection, journal figure DPI/size checks, STROBE/CONSORT/PRISMA/ARRIVE/TRIPOD-AI reporting checklists, BibTeX/RIS citation auditing and deduplication, and Python/R reproducibility checks.
- **Manuscript editing and deliverable export**: Edit `.docx` drafts without breaking Zotero citation fields, write LaTeX side by side, and customize the built-in academic writing profile. Export figures, three-line Word tables, and a statistical methods draft in one package.
- **Environments, SSH servers, and lab sharing**: Generate mirror-aware Python/R install plans (Tsinghua TUNA, USTC, or official mirrors) inside **Settings > Compute & Servers**, and configure your own SSH server with a host IP and one-time password (no institutional SSH configs are bundled). Share writing and search settings as `.osd-profile` files with keys, passwords, private keys, SSH hosts, and IPv4 addresses automatically stripped.

### Common Questions & Documentation

- **Windows WSL2 prompt**: If WSL2 has not been enabled on your PC, click the enable button on the startup screen and reboot once; the bundled runtime initializes automatically afterward.
- **Backups and sharing**: All runtime data lives in `~/.openscidesk`. Copy that folder to move your setup to another computer. To share work with collaborators, use the in-app session export instead of sending `~/.openscidesk` or `openai4s.db` (which contain API keys).
- **Further reading**: [Lab Quickstart](docs/lab-quickstart.md) · [Offline Research Toolkit](docs/research-toolkit.md) · [Startup & Deployment Guide](docs/startup-guide.md) · [Changelog](docs/CHANGELOG.md) · [Security](.github/SECURITY.md)

<details>
<summary>Run from source (developers and servers)</summary>

Requires Python 3.10+ (3.11+ recommended for `science` and `chatgpt-plan` extras) and Git. Linux and WSL2 also require `bubblewrap >= 0.8.0`; macOS uses the built-in Seatbelt sandbox.

```sh
git clone https://github.com/drstrangerujn/OpenSciDesk.git
cd OpenSciDesk
python3 -m venv .venv && . .venv/bin/activate
python -m pip install -e ".[science,chatgpt-plan]"
openscidesk doctor --osd-only
openscidesk serve --host 127.0.0.1 --port 8760
```

Desktop installers can be built with `bash scripts/desktop/build_macos_app.sh`, `bash scripts/desktop/build_linux_bundle.sh`, or `bash scripts/desktop/build_windows_installer.sh`. Run `openscidesk set-password` before exposing a server behind a reverse proxy.

</details>

### License & Acknowledgments

Released under the [MIT License](LICENSE). Thanks to [PKU-YuanGroup/OpenAI4S](https://github.com/PKU-YuanGroup/OpenAI4S) (MIT License) for the underlying runtime and kernel foundation. Additional third-party notices are listed in [NOTICE](NOTICE).
