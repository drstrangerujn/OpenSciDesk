# OpenSciDesk

[简体中文](README_zh.md)

> **Ready to use right after download:** lab members without a CS background should start with [docs/lab-quickstart.md](docs/lab-quickstart.md) for Windows / macOS desktop install, models and usage, Python / R environments, SSH servers, clinical PII pre-checks, `.osd-profile` sharing, and deliverable bundles.

OpenSciDesk is a self-hosted scientific research workbench for computational biology, data analysis, and manuscript writing. It pairs stateful Python and R execution kernels with a visual artifact canvas, 62 built-in scientific database connectors, Zotero-safe `.docx` editing, and single-directory local data storage (`~/.openscidesk`).

![OpenSciDesk dashboard with project folders and 52-week research activity heatmap](assets/screenshots/workbench-home.png)

## Why OpenSciDesk

- **Local-first, zero-dependency core, zero telemetry**: core orchestration and web gateway run on pure Python stdlib with telemetry disabled (`telemetry_disabled: true`). Local loopback sign-in works without friction, while public reverse-proxy deployments support password and token protection.
- **Interactive Science Canvas**: view plots, CSV/TSV tables, PDFs, split-pane LaTeX, `.docx`, and 3D molecular structures side by side with the chat. Draw **Circle / Box / Freehand Lasso / Pin** annotations directly on any figure so the agent sees both the highlighted region and coordinates to revise plots accurately; inspect **3D protein docking poses** (receptor cartoon, ligand stick, 5Å pocket surface, click-atom residue readout) and capture camera views back into the prompt.
- **Stateful Python & R kernels with OS sandboxing & Conda isolation**: multi-step execution keeps variables alive across cells with immutable versioned artifact lineage (`Compare versions`), isolated inside OS sandboxes (**macOS Seatbelt** / **Linux & WSL2 `bubblewrap`**) so generated code cannot read API keys or alter host system files, plus built-in Conda environment management.
- **62 keyless scientific connectors + Search Pool + Custom MCP Hub**: toggleable databases across 6 categories (literature & preprints, genomics & variants, single-cell & cancer multi-omics, protein structures & pathways, medicinal chemistry & clinical trials, open data repositories), multi-key web search pooling (Tavily, Exa, Parallel, Brave) with scholarly keyless fallback, and a GUI manager for custom `stdio` / Streamable HTTP MCP servers with tool probing and `.mcp.json` import/export.
- **Dual-slot independent review (REV-01 to REV-07)**: deterministic result checks plus an optional separately configured reviewer model to catch unsupported claims before completion.
- **Manuscript-ready output & safe sharing**: edit `.docx` drafts without breaking Zotero citation fields, write in the built-in split LaTeX editor, and package single sessions as reproducible **`.science.zip` (RO-Crate 1.1)** bundles for collaborators without bundling API keys, tokens, or unrelated projects.
- **Multi-provider models, project-scoped memory & remote compute**: combine OpenAI, DeepSeek, GLM, OpenAI-compatible endpoints (batch fetch & multi-select), local Ollama, or personal ChatGPT subscription OAuth directly via one-click **Continue with ChatGPT** in **Settings → Models** (`openscidesk chatgpt-plan login` CLI fallback preserved); keep memories shared within a project and isolated across projects; track progress on 3D project folders and a full-width 52-week activity heatmap; dispatch heavy jobs via SSH runbooks (`nohup` / `at` / `Slurm` + remote large-file residency) and 10 BioNeMo NIM structural biology models, or import existing Claude Science archives. When configured solely with a single ChatGPT subscription, automatic review favors fast low-cost models/tiers with low reasoning effort and defaults uncustomized installs to a 2-round quota-saving cap.

| Interactive Figure Canvas | Scientific Connectors & Models |
| --- | --- |
| ![Interactive figure canvas in OpenSciDesk](assets/screenshots/workbench-canvas.png) | ![Scientific connectors and model configuration](assets/screenshots/settings-connectors.png) |

---

## Lab Turnkey Desktop Edition (new in v0.6.0)

See [docs/lab-quickstart.md](docs/lab-quickstart.md) for the full walkthrough. Download the desktop app, install, and start research without manually setting up Python, R, or Docker.

- **Zero-setup Windows / macOS installers**: the Windows `.exe` is a native Rust + WebView2 app with an embedded Ubuntu 24.04 / `bubblewrap` / `openssh-client` WSL2 runtime (unsigned builds: **More info → Run anyway** on SmartScreen); the macOS `.dmg` is a native Rust + `WKWebView` app with Seatbelt sandboxing (first launch: right-click **Open** past Gatekeeper). Both bundle standalone Python 3.13 so Python cells work immediately.
- **Model connection & transparent usage ledger**: sign in with a ChatGPT account in one click under **Settings → Models & Accounts**, or add any API key / OpenAI-compatible endpoint. The live **Usage** pill in the composer opens rolling **Today / 7 days / 30 days / All** (`day` / `week` / `month` / `all`) summaries, daily usage, and per-model statistics, with custom per-model prefix pricing for input / cached input / output (USD per 1M tokens). Subscription and local models display **Plan / Local** instead of a misleading `$0`; unknown models display **Unpriced**. The ledger is stored only in local `osd_usage.db`.
- **One-click Python / R research environments**: in the **Settings → Compute & Servers** wizard, choose the Tsinghua TUNA, USTC, or official mirror and generate a mirror-aware install plan for the `clinical_stats`, `single_cell_omics`, and `writing_lit_review` presets (isolated environment creation, dependency install, optional R packages, and self-test). No institutional SSH presets are shipped.
- **Self-configured SSH remote server**: no hosts are preset; enter your own intranet or public IP (example `203.0.113.10`) and username. The one-time password stays only in page memory to deploy your local SSH public key on first connection, is never written to disk, config files, logs, or errors, and is cleared afterward. The app then runs a read-only remote probe for CPU, memory, GPU, Python, R, and Conda / virtual environments.
- **Clinical data PII pre-check & reversible anonymization**: local zero-token health cards for CSV / TSV / XLSX, BibTeX / RIS, PDF, `.h5ad`, and `.rds`; detects `UTF-8-SIG` / `UTF-8` / `GB18030` encodings; detects PRC ID checksums, phone numbers, patient names, MRNs, emails, addresses, and dates of birth; shows masked samples only. Before sending data to a cloud model, create an anonymized copy locally in the workspace while the reversible mapping stays outside the workspace in the data directory with `0600` permissions.
- **Built-in `cn-academic-writing` standard & shareable Lab Profile**: bundled evidence-verb-aligned, anti-template academic writing preset (fully customizable) plus one-click `.osd-profile` export / import. Both export and import automatically strip API keys, tokens, passwords, private keys, SSH hosts, and every IPv4 address, listing only stripped field paths.
- **Publication-ready deliverable bundle**: one-click export of `01_figures/` (300-DPI PNG checks and vector-sibling warnings), `02_tables/` (auto-generated three-line Word `.docx` tables), `03_methods/` (deterministic statistical methods draft from executed code with `[TODO: ...]` placeholders), `MANIFEST.json`, and a deterministic ZIP with fixed timestamps and sorted entries.
- **Four-light Environment Doctor & plain-language error translator**: the Diagnostics page shows Model & Auth, Local Runtime, Scholarly Tools, and Storage lights with one-click fix actions; common errors (SSH auth, missing Python / R package, encoding, out of memory, disk full, 401/403/429, network timeout, missing file) are translated into plain explanations and buttons.

**Phase 1 full-stack performance optimizations (24 merged changes)**: 274x–677x artifact snapshot directory pruning, 582x long-session branches summary view, 387x–3,104x table paging, 127x Word multi-run paragraph editing, 22.5x smaller recovery recipe database, 4.9x–13x batched cell artifact disk sync, and 19x CSS live-update invalidation fix; plus batched first-launch DDL (8.4x–14x), FTS5 memory recall (48x–265x), checkpoint chain projection (71x), notebook log dependency reuse (8.4x–26x), live-stream resume buffering (15x–134x), session export redaction prefilter (4.4x–66x), unchanged-file hash reuse (178x), recovery recipe fact cache (109x–247x), batched `/attention` queries (15.5x–27x), scoped archive search (11x–18.3x), private path prefilter (about 21x), skill parse reuse (17x–21x), incremental notebook live output append (8x–389x), record-shaped diff matching (55x–1,579x), review placeholder scan, batched checkpoint blob sync, and workspace capture path optimizations.

---

## Installation

Choose the standalone **Desktop App** for personal computers (no server or terminal setup required), or install from source using the **One-Sentence AI Install** or **Manual Step-by-Step Guide** below.

### Option 1: Desktop App (macOS, Windows, Linux)

Download prebuilt desktop installers from [GitHub Releases](https://github.com/drstrangerujn/OpenSciDesk/releases/latest) (see [CHANGELOG.md](CHANGELOG.md) for release notes). Standalone desktop bundles ship slim by default—embedding CPython 3.13 plus `PyJWT[crypto]` and lightweight document utilities—so Python cells work immediately after install while optional stacks (`numpy`/`pandas`, single-cell `scanpy`, ML, or `rdkit`) install on demand inside **Settings → Compute & Servers** (or build a full offline bundle with `BUNDLE_PROFILE=full`), or offload heavy jobs over SSH to your own Linux server. Optional R kernels require an external R / `micromamba` installation (`openscidesk setup`).

- **macOS (`OpenSciDesk-<version>-macos-arm64.dmg`)**: Unified Rust (`tao` + `wry` / `WKWebView`) desktop app (`OpenSciDesk.app`) with macOS Seatbelt sandboxing and system-browser OAuth redirect. Drag `OpenSciDesk.app` to **Applications**; ad-hoc signed community builds trigger Gatekeeper on first run (right-click → **Open** or allow via **System Settings → Privacy & Security**), then sign in with ChatGPT or add an API key in **Settings → Models**.
- **Windows (`OpenSciDesk-<version>-windows-x86_64-setup.exe`)**: Standard Windows Setup Installer (`.exe`) installing the native Rust + `Microsoft Edge WebView2` desktop app (`OpenSciDesk.exe`, Desktop & Start Menu shortcuts, Add/Remove Programs uninstaller) with an embedded minimal Ubuntu 24.04 (`bubblewrap` + `openssh-client`) WSL2 rootfs. If Windows virtualization/WSL2 has never been enabled on the PC, click **Enable WSL2** in the app and reboot once when prompted; unsigned builds may require allowing past Windows SmartScreen ("More info → Run anyway"). (Fallback portable ZIP: `scripts/desktop/build_windows_app.sh`.)
- **Linux (`OpenSciDesk-<version>-linux-x86_64.tar.gz`)**: Self-contained relocatable bundle with a lightweight zero-GTK Rust launcher (`./OpenSciDesk`, optional `./install.sh`) and `bubblewrap` kernel sandboxing.

Build from source on each target platform via:

```sh
bash scripts/desktop/build_macos_app.sh          # macOS arm64 / x86_64 .dmg
bash scripts/desktop/build_linux_bundle.sh       # Linux x86_64 / aarch64 .tar.gz
bash scripts/desktop/build_windows_installer.sh  # Windows x86_64 Setup .exe (WebView2 + WSL2)
```

---

### Option 2: One-Sentence AI Install

Copy and paste this single prompt into Claude Code, Codex, Cursor, Antigravity, or any terminal-capable coding agent:

> Inspect and install https://github.com/drstrangerujn/OpenSciDesk for this machine's OS (macOS natively with built-in Seatbelt sandbox; Linux with `bubblewrap >= 0.8.0`; or Windows via WSL2 Ubuntu 24.04 with `bubblewrap` since native Windows kernels are unsupported), create a Python 3.10+ virtual environment `.venv` (`pip install -e .`, plus `pip install -e ".[science,chatgpt-plan]"` when Python >= 3.11), verify with `openscidesk doctor --osd-only`, start OpenSciDesk on `127.0.0.1:8760` (`--no-browser` on headless Linux/WSL2), and return the working URL.

If deploying on a remote server for external/reverse-proxy access, append: `and configure an access password via openscidesk set-password`.

---

### Option 3: Detailed Manual Installation

#### 1. Supported Platforms & Prerequisites

| Platform | Support | Sandbox | How It Runs |
| --- | --- | --- | --- |
| **macOS** (Apple Silicon / Intel) | Native | Built-in Seatbelt | Runs directly in Terminal + browser |
| **Linux** (x86_64 / arm64) | Native | `bubblewrap` (`>= 0.8.0`) | Runs natively on desktop or server + browser |
| **Windows** | **WSL2 (Ubuntu 24.04)** | `bubblewrap` inside WSL2 | Daemon runs inside WSL2; open `http://127.0.0.1:8760` in your Windows browser (native Windows PowerShell kernels are refused by design) |

Runtime requirements inside your target macOS / Linux / WSL2 environment:
- **Python**: **3.10+** required (**3.11+** recommended for optional `science` / `singlecell` / `chemistry` extras)
- **Git**: required to clone the repository
- **`bubblewrap` (Linux / WSL2 only)**: lightweight non-root kernel sandbox (`>= 0.8.0`) isolating executed Python/R code from API keys and host system files
- **R (optional)**: needed only if you execute R cells (`Rscript` on `PATH`)
- **Node.js (optional)**: **20+** needed only if editing `frontend/` source code (`dist/` is already prebuilt)

---

#### 2. Platform-Specific Setup & Launch

##### macOS

1. Ensure Python 3.10+ and Git are installed (for example via Homebrew: `brew install python@3.12 git`).
2. Clone, install, verify, and start:

```sh
git clone https://github.com/drstrangerujn/OpenSciDesk.git
cd OpenSciDesk
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
# Optional recommended scientific libraries (Python >= 3.11):
python -m pip install -e ".[science,chatgpt-plan]"

openscidesk doctor --osd-only
openscidesk serve --host 127.0.0.1 --port 8760
```

##### Linux (Ubuntu / Debian)

1. Install Python venv tools, Git, and `bubblewrap` (`>= 0.8.0`):

```sh
sudo apt update
sudo apt install -y python3 python3-venv git bubblewrap
bwrap --version
```

2. Clone, install, verify, and start:

```sh
git clone https://github.com/drstrangerujn/OpenSciDesk.git
cd OpenSciDesk
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
# Optional recommended scientific libraries (Python >= 3.11):
python -m pip install -e ".[science,chatgpt-plan]"

openscidesk doctor --osd-only
# Desktop Linux:
openscidesk serve --host 127.0.0.1 --port 8760
# Headless server:
openscidesk serve --no-browser --host 127.0.0.1 --port 8760
```

For headless servers, run `openscidesk url` in a second shell (or set a login password first with `openscidesk set-password`).

##### Windows (via WSL2 Ubuntu 24.04)

OpenSciDesk refuses native Windows kernel launches by design so scientific code never runs without a sandbox. Run the server inside WSL2 while using your normal Windows browser:

1. In an **Administrator PowerShell**, install WSL2 with Ubuntu 24.04 (reboot if prompted, then open Ubuntu 24.04 and create your Linux username/password):

```powershell
wsl --install -d Ubuntu-24.04
wsl -l -v   # confirm Ubuntu-24.04 is VERSION 2
```

2. Inside the **Ubuntu 24.04 (WSL2)** terminal, install prerequisites, clone, and start:

```sh
sudo apt update
sudo apt install -y python3 python3-venv git bubblewrap
git clone https://github.com/drstrangerujn/OpenSciDesk.git
cd OpenSciDesk
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
# Optional recommended scientific libraries (Python >= 3.11):
python -m pip install -e ".[science,chatgpt-plan]"

openscidesk doctor --osd-only
openscidesk serve --no-browser --host 127.0.0.1 --port 8760
```

3. Open **`http://127.0.0.1:8760`** directly in Edge/Chrome on Windows (WSL2 forwards localhost automatically).

#### Optional Extras

```sh
# Recommended scientific stack (numpy, pandas, matplotlib, scikit-learn; Python >= 3.11)
python -m pip install -e ".[science]"

# ChatGPT subscription OAuth support (`openscidesk chatgpt-plan login`)
python -m pip install -e ".[chatgpt-plan]"

# Single-cell / cheminformatics stacks (Python >= 3.11)
python -m pip install -e ".[singlecell]"
python -m pip install -e ".[chemistry]"
```

---

#### 3. Configure Models, Connectors & Access Password

Open **Settings → Models** in the web UI, enter your provider base URL and API key, fetch the available models, and add the models you want together.

| Provider / Feature | Setup |
| --- | --- |
| OpenAI or OpenAI-compatible APIs (DeepSeek, GLM, relays, vLLM, etc.) | Select protocol, enter Base URL and API key, fetch and select models. |
| Ollama | Start Ollama locally, pull models, and point to your local Ollama endpoint. |
| ChatGPT Subscription | Click **Sign in with ChatGPT** in **Settings → Models** (loopback on local desktop, or paste callback URL on remote servers; `openscidesk chatgpt-plan login` CLI preserved). Single-account ChatGPT-only installs automatically use lightweight tiers / low reasoning effort for review and default to 2 repair rounds to conserve quota. |
| 62 Connectors & Custom MCP | Open **Settings → Data & Search** (switch to **Expert**) to toggle built-in sources or add `stdio` / HTTP MCP servers. |
| Remote / Public Access Password | Set a login password with `openscidesk set-password` before exposing behind a reverse proxy. |

---

## Data Directory, Migration & Safe Sharing

Code and data are completely separated:

- The repository only holds the OpenSciDesk application framework; none of your personal sessions, keys, or research files live inside the Git repository.
- All runtime state lives under a single directory (`~/.openscidesk` by default, configurable via `OPENSCIDESK_DATA_DIR` or `OPENAI4S_DATA_DIR`): `openai4s.db` (sessions, messages, model profiles & keys), `osd_knowledge.db` (memories & literature index), `osd_aside.db`, `artifacts/`, `agent-workspaces/`, `user-skills/`, and `private-domain-packs/`.

| Goal | What to do |
| --- | --- |
| **Move your own workspace to another machine** | Stop OpenSciDesk, copy `~/.openscidesk` to the new machine, and keep it at `~/.openscidesk` (or set `OPENSCIDESK_DATA_DIR`). Re-check external project paths and Conda environments if OS/paths changed. |
| **Share a session or project with collaborators** | **Never zip `~/.openscidesk` or send `openai4s.db` directly** — `openai4s.db` contains your API keys and tokens (`access-token`, `chatgpt-plan/`). Instead, export the session as a **`.science.zip` (RO-Crate 1.1)** package containing only notebooks, artifacts, provenance, and review receipts. |

---

## Self-Hosting & Security

- **systemd**: see [deploy/systemd/openscidesk.service.example](deploy/systemd/openscidesk.service.example) for running as a dedicated service user on IPv4 loopback.
- **Cloudflare Tunnel + Access**: see [deploy/cloudflare-tunnel.example.yml](deploy/cloudflare-tunnel.example.yml), set `OPENAI4S_TRUSTED_PROXY_ORIGINS`, set a login password via `openscidesk set-password`, and generate a public sign-in link with `openscidesk url --public-url https://science.example.com`.
- **Docker Compose**: see [deploy/docker-compose.yml](deploy/docker-compose.yml) and [docs/docker.md](docs/docker.md).
- **Security & Contribution**: read [SECURITY.md](SECURITY.md), [CONTRIBUTING.md](CONTRIBUTING.md), [LICENSE](LICENSE), and [NOTICE](NOTICE).

## Import a Claude Science Archive

If you previously used Claude Science (`~/.claude-science/orgs/<org>/operon-cli.db`), import your archive into your OpenSciDesk data directory:

```sh
openscidesk import-claude-science --db ~/.claude-science/orgs/'<org>'/operon-cli.db
```

---

## Acknowledgments

Thanks to [PKU-YuanGroup](https://github.com/PKU-YuanGroup) for open-sourcing [OpenAI4S](https://github.com/PKU-YuanGroup/OpenAI4S) (MIT License), which provides the underlying runtime and kernel foundation. Additional third-party notices are listed in [LICENSE](LICENSE) and [NOTICE](NOTICE).
