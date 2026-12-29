# OpenSciDesk Lab Quickstart (No CS Background Needed)

[简体中文](lab-quickstart_zh.md) · [Back to project overview](../README.md)

This guide is written for lab members without a computer-science background. Download the desktop installer, install it, connect a model, and start clinical statistics, single-cell analysis, scientific plotting, and manuscript writing. The installer bundles its own runtime, so **you do not need to install Python, R, or Docker yourself**.

## 1. Install the desktop app (Windows and macOS)

Download the installer for your system from [GitHub Releases](https://github.com/drstrangerujn/OpenSciDesk/releases/latest).

| System | File to download | First-launch note |
| --- | --- | --- |
| Windows | `OpenSciDesk-<version>-windows-x86_64-setup.exe` | Unsigned builds may trigger SmartScreen; click **More info → Run anyway** |
| macOS (Apple Silicon) | `OpenSciDesk-<version>-macos-arm64.dmg` | On first launch, right-click the app and choose **Open**, or allow it in **System Settings → Privacy & Security** |
| Linux (optional) | `OpenSciDesk-<version>-linux-x86_64.tar.gz` | Unpack and run `./OpenSciDesk`; optionally run `./install.sh` to add a desktop entry |

### Windows

1. Double-click the downloaded `.exe` installer and follow the prompts. It creates Desktop and Start Menu shortcuts and registers an uninstall entry in Windows.
2. If SmartScreen appears, click **More info → Run anyway**. The app is a native Rust + Microsoft Edge WebView2 desktop application; it does not need the `.NET 8` runtime.
3. The installer embeds a minimal Ubuntu 24.04 WSL2 runtime with `bubblewrap` and `openssh-client`, so you do not need to install Ubuntu from the Store. If WSL2 has never been enabled on this PC, click **Enable WSL2** on the startup screen and reboot once when prompted.
4. Analysis code then runs inside the WSL2 `bubblewrap` sandbox; you keep working in the normal desktop window.

### macOS

1. Double-click the `.dmg`, then drag `OpenSciDesk.app` into **Applications**.
2. If Gatekeeper blocks the first launch, right-click `OpenSciDesk.app` in **Applications** and choose **Open**, or go to **System Settings → Privacy & Security** and click **Open Anyway**.
3. The app is a native Rust + `WKWebView` window with built-in Seatbelt sandboxing and uses your system browser for model-account sign-in.
4. The desktop bundle embeds standalone Python 3.13, the ChatGPT sign-in dependency, and lightweight document utilities, so Python cells work right after install without manual Python or Docker setup.

> Projects, sessions, keys, and artifacts live in one local directory, `~/.openscidesk`, by default; nothing is uploaded to OpenSciDesk servers. The main database `openai4s.db` stores your API keys, so never send the whole data directory to someone else.

## 2. Connect a model and watch the transparent usage ledger

Open **Settings → Models & Accounts** (shown as **Settings → Models** in Expert mode), then choose one path:

- **Sign in with ChatGPT**: click the sign-in button and complete authorization in your system browser, then return to the app. The credential stays on this machine.
- **Your own API key or compatible endpoint**: choose the protocol (OpenAI-compatible, Anthropic-compatible, Gemini-compatible, or local Ollama, etc.), enter the Base URL and API key, fetch the model list, and tick the models you want. DeepSeek, GLM, compatible relay endpoints, and local models all use this entry.

### Usage & Cost

A live **Usage** pill sits in the composer toolbar; click it to open the **Usage & Cost** panel:

- Switch between **Today / 7 days / 30 days / All** (API windows: `day`, `week`, `month`, `all`) for rolling summaries.
- See total tokens, input / cached / output tokens, author vs. reviewer usage, a daily bar chart, and per-model token, call-count, and cost rows.
- **Subscription and local models never show a misleading `$0`**; they show **Plan / Local**. Models without a known price show **Unpriced**, and their tokens are counted separately as unpriced tokens.
- Under **Custom pricing**, enter input, cached input, and output prices in USD per 1 million tokens for any model prefix. Saved prices are used to recompute estimates immediately. Model names match by case-insensitive longest prefix.

Usage events are stored locally in `osd_usage.db` (SQLite in WAL mode) inside the data directory. OpenAI, Anthropic, and Gemini token formats are normalized into four counters. The app sends no telemetry.

## 3. One-click Python / R research environment setup

Open **Settings → Compute & Servers**, expand **Remote server / mainland-mirror environment wizard**, and switch to **Local Python / R environment**.

1. Choose a mirror: **Tsinghua TUNA**, **USTC**, or **Official upstream**. The wizard applies that mirror to PyPI, Conda channels, and CRAN together.
2. Choose an environment preset:

| Preset | Name | Estimated disk | Main Python packages | Main R packages |
| --- | --- | --- | --- | --- |
| `clinical_stats` | Clinical Statistics & Publication Plotting | ~3 GB | numpy, pandas, scipy, statsmodels, lifelines, matplotlib, seaborn, openpyxl, python-docx | survival, ggplot2, tableone, dplyr |
| `single_cell_omics` | Single-Cell & Multi-Omics Analysis | ~6 GB | numpy, pandas, scipy, scanpy, anndata, matplotlib, seaborn, leidenalg, umap-learn | Seurat, DESeq2, ggplot2, dplyr |
| `writing_lit_review` | Academic Writing & Literature Review | ~1.5 GB | python-docx, pypdf, openpyxl, requests, beautifulsoup4, lxml, matplotlib | ggplot2 |

3. Tick **Install R packages too** if you need the R dependencies (requires `Rscript` on the machine). Clicking **Install selected environment preset** generates a mirror-aware install plan in one click: it prefers an available Conda / micromamba environment, otherwise `uv` or standard `venv`, installs the Python packages from the selected mirror, optionally installs the R packages, and ends with a self-test that prints `OSD_SELF_TEST_OK`. Every command is generated as an argument list rather than a shell string, and no hardcoded institutional SSH configuration is shipped.
4. The slim desktop app can also install local scientific package packs (statistics, single-cell, machine learning, or medicinal chemistry) from the **Local scientific package packs** section on the same page. You can also connect your own server for heavy jobs as described in Section 4.

## 4. Connect your own SSH server (intranet or public address)

In the same wizard under **Settings → Compute & Servers**, switch to **Remote server SSH**. OpenSciDesk ships no server presets; you enter every host yourself.

1. Fill in the connection details, for example alias `lab-gpu`, host address `203.0.113.10`, port `22`, and username `labuser`. If a jump host is required, enter `user@host` or a configured SSH alias.
2. Enter the one-time server password. It stays only in the current page's memory and is used only to deploy your local public key for this first connection. **It is never written to disk, configuration files, or logs, never echoed in errors or return values, and is cleared as soon as deployment finishes.**
3. Click **Deploy SSH key and verify passwordless login**. OpenSciDesk reads or creates your local SSH key, appends the public key to the remote `~/.ssh/authorized_keys` over stdin (idempotent, `700` directory and `600` file permissions), writes the managed alias to your local `~/.ssh/config`, and then verifies passwordless login.
4. Click **Detect remote research environment** to run a read-only probe that reports the OS, CPU cores, memory, GPU names and memory, Python version and executable path, R version, and existing Conda / micromamba / virtual environments. Failures are classified clearly, such as authentication failure, DNS failure, unreachable host, or timeout.

Once deployed, you can ask OpenSciDesk inside a session to submit heavy jobs to that server.

## 5. Clinical data PII pre-check and reversible anonymization

Before sending clinical data to a cloud model, run the local zero-token **Data health and privacy pre-check** first. The local endpoint is `GET /api/v1/osd/preview/data-health`; the UI dialog is titled **Data health and privacy pre-check**.

Supported file types:

- Tabular data: `.csv`, `.tsv`, `.xlsx`
- Bibliographies: `.bib` (BibTeX), `.ris` (RIS)
- Documents: `.pdf`
- Matrices: `.h5ad`, `.rds`

What the health card checks:

- Automatically detects text encoding (`UTF-8-SIG`, `UTF-8`, `GB18030`) and warns when a legacy Chinese GB18030/GBK file is decoded; also detects CSV/TSV delimiters.
- Row and column counts, missing-cell percentage, duplicate rows in the sampled rows, inferred column type (integer, numeric, date, categorical, text, etc.), missing rate, unique value count, and min/median/max. It warns about columns with over 30% missing values, constant columns, and mixed numeric/text values. Extremes are withheld for columns containing PII.
- Bibliography entry counts, heuristic PDF page counts and whether embedded text hints are missing, HDF5 signature check for `.h5ad` and serialization header check for `.rds`, plus reminders when a matrix file exceeds 100 MB to use remote compute or sampled reads.
- PII detection: 18-character PRC Resident ID (strict date and ISO 7064 Mod 11-2 checksum validation), phone numbers (mainland and international), patient names, medical record / inpatient / outpatient numbers, email addresses, street addresses, and dates of birth. PRC ID, phone, MRN, or patient name yields **high** risk; the remaining categories yield **low** risk; no findings yields **none**.
- Results show only masked samples (for example, first and last characters with the rest replaced by `*`). **Raw PII values are never returned.**

When high-risk PII is found, the dialog prompts you to anonymize locally before uploading, sharing, or sending data to a model. Click **Anonymize locally before continuing (mapping stays on this device)** (endpoint `POST /api/v1/osd/preview/anonymize`):

- Writes an anonymized copy in the same workspace, replacing values with readable per-category IDs such as `PAT_0001`, `ID_0001`, `TEL_0001`, `MRN_0001`, `EML_0001`, `ADR_0001`, and `DOB_0001`; identical raw values map to the same ID.
- The reversible mapping file is stored **outside the workspace** at `~/.openscidesk/pii-mappings/<session_id>/<filename>.mapping.json` with file mode `0600` and directory mode `0700`. The API returns only the mapping file's SHA-256, never its contents.
- The mapping file is never uploaded with the workspace and is excluded from sharing bundles. You can restore the original table locally with the mapping file when needed.
- If you have already redacted the file yourself, choose **I have confirmed the data is de-identified, continue**; when no PII is detected, click **Start analysis** directly.

## 6. Built-in academic writing standard and shareable Lab Profile

### Built-in writing standard

OpenSciDesk bundles the `cn-academic-writing` skill (`skills/cn-academic-writing/` in the repository, including writing guidance, a Chinese writing check script, a humanizer check script, and references). On first use, if you have not customized your writing profile, OpenSciDesk seeds a default academic standard that:

- Aligns verbs with evidence strength: cross-sectional or observational findings use associational wording such as "associated with" or "correlated with", never causal or driver verbs.
- Separates observed data, published literature, and inference; preserves uncertainty, confidence intervals, negative results, and limitations; never invents or alters numbers, P values, sample sizes, identifiers, or citations.
- Removes common AI filler and template phrases, with default avoid-word and preferred-term lists.

You can edit all of it under **Settings → Review & Writing** (Expert mode) in **Writing preferences**. Existing customizations are never overwritten; only **Reset to default profile (overwrite custom)** restores the bundled preset.

### Export and import `.osd-profile`

At the bottom of the same page, the **Lab Profile** card packages your non-sensitive preferences into a shareable `.osd-profile` file:

- The bundle carries the writing profile, enabled skills, MCP presets, model guidance, an optional domain-pack binding, and a custom system prompt.
- Export and import both scrub sensitive fields automatically: API keys, tokens, passwords, cookies, Authorization headers, private keys, SSH hosts, hostnames, runbooks, proxy jumps, IdentityFiles, secret-shaped strings, and every IPv4 address are removed.
- Results list only the stripped field paths, never the removed values; import scrubs the payload again before applying it.
- On import you can tick **Apply the writing profile from this bundle** and review the profile name, description, enabled skill count, MCP preset presence, and writing profile summary.

## 7. Export a publication-ready deliverable bundle

In the session Inspector export area, click **One-click deliverable export**. The dialog lets you set a bundle title, choose files to include, and decide whether to create a ZIP archive. The output looks like this:

```text
<bundle>/
├── 01_figures/          # Copies of PDF / SVG / PNG figures
├── 02_tables/           # Copies of XLSX / CSV / TSV / DOCX tables and Word three-line tables
├── 03_methods/
│   └── STATISTICAL_METHODS_DRAFT.md   # Statistical methods draft
└── MANIFEST.json        # File manifest, SHA-256 hashes, warnings, and method detections
```

Rules:

- `01_figures/`: reads each PNG's real DPI. It warns when DPI is unknown or below 300, and when a PNG has no same-name `.pdf` / `.svg` vector sibling.
- `02_tables/`: copies the original tables; for specified `.csv` / `.tsv` tables it also generates `<name>_three_line.docx`, a submission-style three-line table with only top, bottom, and header-bottom rules, showing at most the first 200 data rows with a footnote.
- `03_methods/`: deterministically lists the packages, statistical tests or models, and languages detected from Python / R cells actually executed in the session, and drafts a bilingual methods skeleton. It never infers numerical results, sample sizes, or citations; places needing your input are marked with explicit `[TODO: ...]` placeholders.
- `MANIFEST.json`: records the title, each file's relative path, size, category, SHA-256, all warnings, and the detected methods.
- The optional ZIP uses fixed timestamps, sorted entries, and a fixed compression method, so the same input produces a byte-identical archive.

## 8. Four-light Environment Doctor and troubleshooting FAQ

Open **Settings → Diagnostics** (Expert mode). The **Environment Check** bar at the top has four lights:

| Light | What it checks | What to do when red / yellow |
| --- | --- | --- |
| Model & Auth | Whether a usable API key, saved model profile, or ChatGPT authorization is present | Red: click **Open model settings** to sign in or add a model |
| Local Runtime | Whether Python is ≥ 3.10, `numpy` / `pandas` / `matplotlib` / `scipy` are available, and whether Conda/micromamba, `uv`, or `Rscript` exists | Red or yellow: click **Open Environment Wizard** and use a mirror preset; missing R shows yellow |
| Scholarly Tools | Whether the bundled `cn-academic-writing` skill files, Zotero/DOCX core, and PubMed/MCP literature capability are ready | Yellow or red: click **Open scholarly tool settings** to enable literature search or complete the skill |
| Storage | Whether the data directory is writable and has enough free space | Red below 1 GB or if not writable; yellow below 5 GB; click **Free disk space** |

The overall status is the most severe of the four lights. The plain-language error translator turns technical errors into explanations and clickable actions covering SSH authentication failure, missing Python package, missing R package, file encoding error, out of memory, disk full, API key or 401 authentication failure, 429 rate limit or quota error, 403 access denied, network timeout, and file not found. The endpoints are `GET /api/v1/osd/doctor` and `POST /api/v1/osd/doctor/translate-error`.

### FAQ

- **Windows shows SmartScreen ("Windows protected your PC")**: click **More info → Run anyway**. This is expected for unsigned community installers.
- **Windows asks to enable WSL2 on startup**: click **Enable WSL2** on the startup page and reboot once when prompted. Keep WSL2 enabled; it is the Windows runtime that isolates analysis code.
- **macOS says the app cannot be opened or is not verified**: right-click `OpenSciDesk.app` in **Applications** and choose **Open**, or use **System Settings → Privacy & Security → Open Anyway**. Current community builds are ad-hoc signed, not notarized.
- **The Model light is red**: open **Settings → Models & Accounts** and sign in with ChatGPT or add an API key / compatible endpoint, then refresh Diagnostics.
- **A Python or R package is missing**: open **Settings → Compute & Servers**, pick an environment preset and mirror, and generate the local or remote install plan; you can also ask the in-session assistant to install the missing package into an isolated environment.
- **Chinese CSV text is garbled or an encoding error appears**: the pre-check recognizes `UTF-8-SIG`, `UTF-8`, and `GB18030`. If the file still looks wrong, save the source as UTF-8 and import it again.
- **The pre-check reports high-risk PII**: click **Anonymize locally before continuing** and work on the anonymized copy in the workspace. Keep the mapping file inside the local data directory and never upload it.
- **SSH fails with Permission denied or publickey**: check the host, port, username, and one-time password for that alias; add a jump host if the server requires one, and make sure your remote home directory is writable before redeploying the key.
- **Disk space is low**: remove old projects or unused artifacts and keep at least 5 GB free on the data-directory disk; below 1 GB analyses may fail mid-run.

## 9. Where data lives and how to share safely

The default data directory is `~/.openscidesk` (configurable with `OPENSCIDESK_DATA_DIR` or `OPENAI4S_DATA_DIR`). It contains:

- `openai4s.db`: sessions, messages, model profiles, and API keys
- `osd_usage.db`: local token and cost ledger
- `osd_knowledge.db`, `osd_aside.db`: project memory and side sessions
- `artifacts/`, `agent-workspaces/`: artifacts and workspaces
- `pii-mappings/`: local-only anonymization mappings
- `conda/`, `venvs/`: isolated environments created from presets

To move to another computer, stop the app and copy the whole `~/.openscidesk` directory to the new machine. When sharing with colleagues, never send the whole data directory or `openai4s.db` (it contains your keys and sign-in credentials). Choose the right export instead:

- Share writing rules and plugin preferences: export `.osd-profile`.
- Share a reproducible session: export its `.science.zip` (RO-Crate 1.1).
- Share manuscript deliverables: export the deliverable bundle ZIP or directory.
- Share clinical data: anonymize it locally first and send only the anonymized copy.
