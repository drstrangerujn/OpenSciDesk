# Changelog

All notable changes to OpenSciDesk are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.1] - 2027-01-02

### Changed
- **Codebase cleanup & bug fixes**: Completed a full-repository audit removing legacy compatibility wrappers, unused files, and dead tests (`-23,040 LOC` net) while fixing verified correctness issues across Python, TypeScript, and Rust.
- **Test acceleration & reliability**: Switched pytest CI execution to `--dist loadfile` (`-27.6%` mean wall clock), eliminated teardown flakes in the frontend suite, and moved Vitest to `vmForks` (`-40.1%` mean wall clock, `10/10` clean runs).
- **Cost & latency optimizations**:
  - Added immutable `Cache-Control` headers for fingerprinted assets and a bounded-LRU pure-ASGI gzip middleware (`-66.5%` wire size on main workbench bundle; `/v2/*` JSON kept uncompressed).
  - Eliminated redundant blob reads on HTTP 304 and warm materialization (`41.8×` faster warm hit), batched SQL queries across evidence, orphan GC (`21 → 1`), exports (`~90+ → 9`), run hydration (`?include=code,output`), branch cell lookup, and review context gathering.
  - Replaced `WsPump` idle polling with exact deadline waiting (`8 → 1` checks per 400 ms), fast-pathed ASCII token estimation, reused export preflight `scan_text()` hits, and unified normalized PMID/DOI citation cache keys.
  - Deduplicated frontend boot/settings/providers/projects/attention/artifacts fetches, removed duplicate update polling timers, eliminated Vite circular chunk warnings, and switched transcript loading to single-walk pagination.
- **Anthropic prompt cache default & billing alignment (`openscidesk/runtime/llm/`)**: Defaulted Anthropic Messages caching to 5-minute TTL (keeping 1-hour TTL opt-in via `cache_ttl="1h"`), added up to 2 rolling message cache breakpoints skipping `thinking`/`redacted_thinking` blocks (total `<= 4`), omitted `extended-cache-ttl` beta header on 5m default, and aligned Claude `cache_write_uusd_per_mtok` pricing to 1.25× input.
- **ChatGPT-plan catalog caching (`openscidesk/runtime/llm/chatgpt_plan.py`, `client.py`)**: Raised catalog TTL to 5 minutes with thread-safe epoch invalidation, per-loop `asyncio.shield` in-flight coalescing, and non-blocking async catalog resolution inside `MultiProviderLlm`.
- **Additive SQLite indexes (`openscidesk/store/`)**: Added `artifact_project_live`, `artifact_version_blob_created`, `review_session_created`, and `share_export_project_created` while keeping `user_version = 1` with idempotent in-place creation for existing `v1.0.0` databases.

### Fixed
- **Live `exportScience` route (`frontend/src/features/osd/`)**: Migrated from removed `POST /docs/export-rocrate` to `POST /v2/exports/preflight` → `POST /v2/exports`, and allowed `/v2/exports/` and `/osd/` download links in `OsdInspector`.
- **Command palette search (`openscidesk/api/routes/system.py`, `openscidesk/store/db.py`, `frontend/src/features/chrome/palette.ts`)**: Added `sessions` and `artifacts` matches (respecting tenant/deletion/redaction rules) to `GET /v2/search`, added 150 ms input debouncing with immediate Enter flush, and rendered clickable transcript hits from `items`.
- **Review settings routes (`openscidesk/osd/review_routes.py`, `mount.py`)**: Mounted `/osd/review/prompt`, `/osd/review/writing-profile`, and `/osd/review/lint-style` against the standalone review modules.

## [1.0.0] - 2027-01-01

### Added
- **Standalone zero-legacy runtime (`openscidesk/store/`, `openscidesk/control/`, `openscidesk/api/`, `openscidesk/runtime/`, `openscidesk/osd/`, `openscidesk/v1_app.py`)**:
  - Replaced the legacy core completely with a lean 18-table SQLite WAL store (`~/.openscidesk/v1/openscidesk.db`) featuring nested-safe transactions, inline/disk content-addressed blobs, FTS5 trigram search with CJK fallback, and non-destructive compaction.
  - Added read-only v0.6 migration command (`openscidesk migrate <old_openai4s.db> ~/.openscidesk/v1`) preserving source databases untouched.
  - Added Starlette `/v2/*` HTTP API and `/v2/ws` resumable UTF-16 WebSocket gateway with `Host`/`Origin` allowlists, one-time `#token=` launch URLs exchanging into `HttpOnly; SameSite=Strict` session cookies, `X-OSD: 1` CSRF guard, and `/osd/*` feature mounting.
  - Added native `LlmPort` (Anthropic Messages, OpenAI Responses/Chat, Gemini, ChatGPT-plan OAuth), persistent Python/R `KernelPort`, `HostPort`, `IsolationPort` (`bubblewrap` on Linux/WSL2, Seatbelt on macOS), SSRF-safe `EgressPort`, `CredentialPort`, `McpPort`, and Slurm-backed `ComputePort`.
- **Lean Auto Mode & two-stage Scientific Reviewer (`openscidesk/control/auto_mode.py`, `openscidesk/review/`)**:
  - Built-in Auto Mode with explicit budget caps, approval gates, pause/resume controls, and restricted-project guards checked before every model attempt.
  - Two-stage review pipeline combining linear-time, ReDoS-safe deterministic pre-gates (Stage 1: token bindings, numbers, grounding, arithmetic) with a fast, independent Stage 2 scientific reviewer model.
- **One-click reproducibility & static share exports (`openscidesk/export/`)**:
  - Export ordered reproducible `.py` (`# %%`), `.R`, and `.ipynb` scripts from the execution ledger, plus linear-redaction-gated offline HTML reports and RO-Crate 1.2 bundles.
- **Model configuration, ChatGPT-plan sign-in & inference controls**:
  - Added `/v2/providers`, `/v2/providers/probe` SSRF-safe model discovery, `/v2/auth/chatgpt-plan*` browser OAuth management, and per-run reasoning effort / thinking / speed tier controls across backend and frontend.

### Changed
- **Frontend `/v2` & `/osd` cutover (`frontend/`, `openscidesk/webui/`)**:
  - Migrated sessions, messages, composer controls, Auto Mode, reviewer panes, export flows, settings, artifacts, and dashboard onto `/v2` and `/osd`, eliminating legacy single-user startup probes (`/v2/auth/me`, `/v2/files`).
  - Bundled built WebUI assets directly under `openscidesk/webui/dist/` (zero source maps) for clean single-wheel packaging.
- **Rust desktop shell (`scripts/desktop/desktop-rs/`) & WSL2 bootstrap (`scripts/desktop/windows/bootstrap.sh`)**:
  - Switched desktop launch handshake to `/v2/health`, `--token-file` one-time URLs, and redacted logging; updated WSL2 bootstrap and bundle CLI wrappers to target `$HOME/.openscidesk/v1` and `run/server.json`.
- **Legacy removal**:
  - Removed `openai4s/`, `openai4s_compute_provider/`, `openai4s_worker_runtime/`, and obsolete v0.6 modules/tests; shrunk fresh wheel runtime dependencies to 18 packages.

### Fixed
- Fixed ephemeral port assignment (`--port 0`) recording real bound ports in `server.json`, auto-ro-binding `/tmp`/`/var/tmp` venvs inside `bwrap`, `ShellEffect::OpenExternal` dead-code warning on Windows cross-clippy, and startup 404 console errors in single-user mode.
- Added hidden CLI compatibility flags `--no-browser` (`v1_app.py`) and `--osd-only` (`cli.py doctor`).

## [0.6.3] - 2026-12-30

### Fixed
- Full security, review, storage, kernel, agent, host, tools, frontend, and desktop-rs audit sweep closing P0/P1 findings across biosecurity trajectory screening, ReDoS protection, secret redaction/escaping, workspace credential guards, daemon singleton locking, markdown HTML/code sentinel isolation, and macOS/Windows desktop shell lifecycle checks.

## [0.6.0] - 2026-12-29

### Added
- **Offline biomedical Research Toolkit & Lab MCP Templates (`openscidesk/research_toolkit_routes.py`, `openscidesk/research_templates.py`, `openscidesk/mcp_registry/lab_templates.py`, `ResearchToolkitModal.tsx`, `LabMcpTemplatesCard.tsx`)**:
  - Added pure-stdlib clinical sample size & power calculators (`sample_size.py`), statistical test advisor (`stat_advisor.py`), journal figure specs & preflight auditor (`journal_specs.py`), EQUATOR reporting checklist auditor (`reporting_checklists.py`), offline BibTeX/RIS citation auditor & deduplicator (`bib_audit.py`), Python/R reproducibility script auditor (`repro_audit.py`), curated biomedical starter templates, and redacted `.mcp.json` lab template exports.
- **Database Schema Migrations 45 & 46 (`openai4s/storage/migrations.py`, `openai4s/store.py`, `openai4s/storage/checkpoint_state.py`)**:
  - Migration 45 (`session_scope_indexes`): additive indexes on `artifacts`, `artifact_versions`, `frames`, and `host_call_log` eliminating full-table scans under the Store lock.
  - Migration 46 (`memories_session_scope`): adds nullable `memories.root_frame_id` + `ix_memories_project_frame` so session-scoped memories (written from `host.remember`, `POST /memory` with `frame_id`, session import, and project-scoped evidence mirrors) are protected when another session in the same project reverts or undoes a checkpoint, while keeping legacy/project-wide rows (`NULL`) and the 6-key memory response contract unchanged.
- **Lab Turnkey quickstart docs**:
  - Added [docs/lab-quickstart.md](docs/lab-quickstart.md) and [docs/lab-quickstart_zh.md](docs/lab-quickstart_zh.md) for non-CS lab members, covering Windows `.exe` / macOS `.dmg` installation, model login, usage costs, Python / R environments, self-configured SSH servers, clinical data PII checks, Lab Profile sharing, deliverable export, and the four-light doctor.
- **Transparent token and cost ledger (`openscidesk/usage_stats.py`, `osd_usage.db`)**:
  - Added a local WAL-mode SQLite usage ledger normalizing OpenAI, Anthropic, and Gemini token counts into input, cached, output, and total tokens, with `GET /api/v1/osd/usage/summary?window={day,week,month,all}`, session summaries, and `GET` / `PUT /api/v1/osd/usage/pricing` custom model-prefix pricing.
  - Added the composer **Usage & Cost** pill and panel (`frontend/src/features/osd/UsagePanel.tsx`) with rolling windows, daily chart, per-model / per-role rows, custom pricing editor, and **Plan / Local** / **Unpriced** labels instead of `$0` for subscription, local, and unknown models.
- **One-click environment presets and mirrors (`openscidesk/compute/mirror_presets.py`)**:
  - Added Tsinghua TUNA, USTC, and official PyPI / Conda / CRAN mirror profiles plus `clinical_stats`, `single_cell_omics`, and `writing_lit_review` research environment presets, exposed through `/api/v1/osd/compute/env-presets` and `/env-presets/plan` with argv-list install steps, Conda / uv / venv backend selection, optional R packages, and self-tests.
- **Self-configured SSH bootstrap and remote probe (`openscidesk/compute/ssh_bootstrap.py`)**:
  - Added `/api/v1/osd/compute/ssh-bootstrap` and `/ssh-probe` plus the remote SSH wizard (`SshBootstrapWizard.tsx`) with one-time password key deployment (memory-only, stdin public key append, `700`/`600` permissions, managed `~/.ssh/config` alias, passwordless verification) and read-only probe of OS, CPU, memory, GPU, Python, R, and Conda / virtual environments.
- **Clinical PII pre-check and reversible anonymization (`openscidesk/preview/data_health.py`)**:
  - Added local zero-token health cards (`GET /api/v1/osd/preview/data-health`) for CSV / TSV / XLSX, BibTeX, RIS, PDF, `.h5ad`, and `.rds`, including `UTF-8-SIG` / `UTF-8` / `GB18030` detection, column statistics, format header checks, and PII detection with masked previews only.
  - Added reversible tabular anonymization (`POST /api/v1/osd/preview/anonymize`) with per-category readable IDs, local-only mapping files stored outside the workspace with `0600` file / `0700` directory permissions, and local de-anonymization.
- **Built-in `cn-academic-writing` standard and shareable Lab Profile (`openscidesk/lab_profile.py`, `skills/cn-academic-writing/`)**:
  - Bundled the `cn-academic-writing` skill (SKILL.md, writing check and humanizer scripts, references) and seeded a default evidence-verb-aligned, anti-template academic writing profile that preserves user customizations.
  - Added `.osd-profile` export / import (`GET /api/v1/osd/lab-profile/export`, `POST /import`, writing preset routes) with recursive scrubbing of API keys, tokens, passwords, private keys, SSH host metadata, and IPv4 addresses before export and import.
- **Publication-ready deliverable bundle (`openscidesk/documents/deliverable_bundle.py`)**:
  - Added `POST /api/v1/osd/docs/export-deliverable` and the one-click export modal producing `01_figures/` (PNG DPI and vector-sibling warnings), `02_tables/` (three-line Word `.docx` tables from CSV / TSV), `03_methods/STATISTICAL_METHODS_DRAFT.md` (deterministic bilingual methods skeleton with `[TODO: ...]` placeholders), `MANIFEST.json` (sizes, SHA-256, warnings, detected methods), and a deterministic ZIP.
- **Four-light Environment Doctor and error translator (`openscidesk/env_doctor.py`)**:
  - Added `GET /api/v1/osd/doctor` with Model & Auth, Runtime, Scholarly Tools, and Storage lights and `POST /api/v1/osd/doctor/translate-error` plain-language translations for SSH auth, missing Python / R packages, encoding, memory, disk, 401/403/429, network timeout, and file-not-found errors, surfaced through `EnvDoctorBar.tsx` in Diagnostics.
- **Desktop lab UI and learned-research entry points**:
  - Added `LabHomeCards.tsx`, `ResearchModeBar.tsx`, `DataHealthModal.tsx`, `DeliverableExportModal.tsx`, `LabProfileCard.tsx`, `UsagePanel.tsx`, `EnvDoctorBar.tsx`, and `SshBootstrapWizard.tsx`, and rebuilt the bundled frontend assets.

### Fixed
- **Security, connector accuracy, and coarse-clock filesystem reliability**:
  - Hardened web URL host extraction via shared stdlib `openai4s/tools/web_fetch.py::url_domain` (rejecting control characters before `urlsplit` and authority-confusion backslashes) and mapped unknown `revert_checkpoint_id` on `POST /frames/{id}/revert/undo` to HTTP `404`.
  - Fixed Linux `<6.13` coarse `st_ctime_ns` tick handling in `_SecretAliasSnapshot._list_directory`, secret-key scrubbing in `lab_profile.py`, malformed-byte handling beyond the 64 KiB sample in `data_health.py`, and connector/literature parsing bugs (ClinVar `germline_classification`/`review_status`, PMC BioC nested `documents`, Crossref exact DOI `/works/{doi}`, bioRxiv `journal` unwrap, UCSC `html.unescape`, NCBI Gene relevance/species ranking, and DOI/arXiv normalization).

### Changed
- **Phase 1 full-stack performance optimizations (24 merged changes)**:
  - Backend storage and queries: batched fresh-store DDL in explicit `BEGIN IMMEDIATE` transactions (8.4x–14x first-launch speedup); prevented SQLite FTS5 subquery flattening in `EvidenceMemory.recall_items` (48x–265x); iterative checkpoint-chain projection (71x, fixing 275-turn HTTP 500); batched `/attention` candidate-session queries replacing N+1 queries (15.5x–27x); scoped stale-index archive fallback scans (11x–18.3x); prefiltered private directory names before secret-path resolution (about 21x); reused SHA-256-verified skill parses and batched capability snapshots (17x–21x); deduplicated checkpoint recovery recipe steps in `session_recipe_parts` (22.5x smaller recovery recipe database); cached immutable cell analysis facts in recovery recipes (109x–247x); prebuilt row indices for review-gate placeholder scans.
  - Workspace, artifacts, and checkpoints: pruned ignored package / virtualenv / git subtrees in `ArtifactManager.snapshot` (274x–677x); reused SHA-256 hashes of unchanged files in checkpoint captures (178x); batched new checkpoint blobs with 64-file `posix_fadvise` + fsync groups; optimized workspace capture path traversal and sensitive-name prefilters; batched cell artifact registration in 64-file fsync groups and single transactions (4.9x–13x); skipped unchanged notebook log dependency re-analysis (8.4x–26x); incremental notebook live output append and binary checks (8x–389x); eliminated quadratic `SequenceMatcher` rescans on record-shaped artifact diffs (55x–1579x); multi-scale sliding-window DOCX split-run editing (127x).
  - Transport, previews, and UI: O(delta) WebSocket live-stream resume buffering (15x–134x); prefiltered credential redaction and memoized clean strings in session export (4.4x–66x); prepared table metadata/order once with block-packed row paging (387x–3104x); on-demand `?view=summary` branch lists for long sessions (582x); eliminated universal `:has()` and sibling CSS invalidation on live updates (19x).

## [0.5.0] - 2026-12-18

### Added
- **Zero-Flash Live Preview & Multi-Pane Session Architecture (`frontend/src/features/artifacts/viewer-core/`, `viewer-session.ts`, `islands/viewer.ts`)**:
  - Added single-flight request deduplication (`InFlightDedup`), per-pane lifecycle state machine (`ViewerHost`), off-screen double-buffer swaps (`createDoubleBufferController`), Follow-latest vs. Pinned preview mode with pending-update banner, in-place renderer updates for live figures and HTML artifacts, 3Dmol camera/style preservation across updates, and active annotation-draft protection.
  - Added optional 2-pane split canvas in the artifact dock (`Ctrl+\` / command palette / inspector split action).
- **High-Leverage Scientific Workbench UX**:
  - Added unified `openArtifactAt` deep locator supporting Markdown line ranges, DOCX paragraphs, PDF pages/quotes, CSV/TSV cells, matrix clusters, tree nodes, and molecular chains/residues.
  - Added structured clickable `@artifact` composer reference chips forwarded natively in `artifact_refs`, extended `⌘K` command palette actions and open-tab switcher, keyboard tab/page shortcuts (`Ctrl+Tab`, `Ctrl+W`, `[`/`]`), and dock drag-and-drop instant file preview & upload.
- **Interactive Document Workflows (LaTeX, DOCX, PDF) & Backend Support (`openscidesk/documents/`, `frontend/src/features/osd/`)**:
  - Added block-hashed incremental LaTeX AST parser (`latex_blocks.mjs`), bounded macro expansion, section/equation/figure counter resolution, cursor-synchronized split preview, clickable TeX diagnostics (`parseTexLog`), and capability-gated sandboxed LaTeX compilation (`POST /api/v1/osd/docs/latex/compile`).
  - Added in-place atomic DOCX paragraph editing with inline token diff preview and optimistic `409 artifact_version_conflict` guards (`POST /api/v1/osd/docs/docx/edit`), plus sandboxed cached PDF page image rendering with `ETag`/`304` and keyboard paging (`GET /api/v1/osd/docs/pdf/page-image`).
  - Added additive `app`, `version`, and optional `OPENSCIDESK_LAUNCH_NONCE` fields to `GET /health`, and `tex_compile_available` / `pdf_render_available` to `GET /api/v1/osd/capabilities`.
- **Shared Backend Preview Engine (`openai4s/server/preview_engine/`, `openscidesk/preview/`)**:
  - Added bounded LRU `PreviewCache`, `PreviewExecutor` single-flight work coalescing with admission control, `ETag`/`304 If-None-Match` revalidation, persistent `TableMaterializationCache`, streaming `BoundedDiff`, and compact columnar matrix transport (`?format=columnar`).

### Changed
- **Frontend Bundle Size & Startup Speed**:
  - Split KaTeX, Preact runtime, feature renderers, inspector panes (`DocxViewerEditor`, `PdfPageViewer`, `ReviewPane`, `LineagePane`), Settings modals, `DashActivity`, `viewer-core`, and UI copy tables into on-demand chunks with a `750 KiB` main entry budget guard (reducing main entry JS from ~1.40 MiB to ~715 KB), added 256-entry KaTeX LRU caching, eliminated per-frame layout thrashing in `reading-nav.ts`, and memoized `ChartPreview` and HiDPI `MatrixPreview` rendering.
- **Streamlined Research Workspace (`Shell.tsx`, `frontend/src/features/customize/`)**:
  - Decluttered default workspace chrome (removing duplicate theme/language toggles, beta pill, and decorative motion runtime from the startup path) and organized Simple vs. Expert Settings tabs around core research workflows.
- **Backend Transport, WebSocket & Storage Performance (`openai4s/server/gateway.py`)**:
  - Added `os.sendfile` + HTTP `Range`/`206` support on artifact downloads, skipped redundant compression on loopback static assets, cached thumbnails behind `PreviewExecutor` with pre-read `ETag`/`304`, reduced WebSocket broadcast encoding overhead with bounded client hub queues, tightened outbound HTTP deadlines, and ran startup schema migrations once per data directory.

### Fixed
- **Live Streaming & Concurrency Fixes**:
  - Fixed status-only `step_update` stdout clobbering, append-only stdout delta streaming, WebSocket exponential backoff with reconnect artifact resync, `ReviewPane` `AbortController` fetch cancellation, single-encoded `FigureCompare` URLs, whole-document Markdown line locating, and bounded `api()` request timeouts.
- **Unified Rust Desktop Shell Hardening (`scripts/desktop/desktop-rs/`)**:
  - Added `health.rs` server identity & launch nonce verification, `ipc_policy.rs` origin-checked native bridge actions, hardened `url_policy.rs` external-link sanitization, Unix process-group / Windows Job Object lifeline termination (`process_util.rs`), backend-first splash screen with `startup_trace.rs` timing milestones, persistent `window_state.rs`, rotating redacted diagnostics (`diagnostics.rs`, `logging.rs`), and trimmed direct UI dependencies.

## [0.4.0] - 2026-12-12

### Added
- **Unified Rust Desktop Shell (`scripts/desktop/desktop-rs`)**:
  - Replaced platform-specific GUI/launcher wrappers (`.NET 8` WinForms/WebView2 C# app on Windows, Swift `WKWebView` app on macOS, and shell launcher on Linux) with a unified Rust application (`OpenSciDesk`) built on `tao`, `wry`, `muda`, and `tray-icon` (macOS/Windows) plus a lightweight zero-GTK Rust process launcher on Linux.
  - Eliminated the `.NET 8` runtime dependency from the Windows Setup EXE (significantly reducing Windows installer size while keeping WebView2, single-instance focus, tray controls, elevated WSL2 enablement with proper exit-code/reboot handling, exact versioned payload selection, and pre-import SHA-256 rootfs verification).
- **Slim Desktop Runtime Mode (`OPENSCIDESK_SLIM_RUNTIME`)**:
  - Added an explicit slim desktop readiness mode so out-of-the-box slim installers can execute Python cells immediately while resolving R and optional scientific packages on demand; `openscidesk doctor --osd-only` now enforces kernel runtime checks consistently with execution admission gates.
- **UI Improvements in `Settings -> Compute & Servers`**:
  - Added connection editing for managed SSH servers, custom `IdentityFile` public-key sync, estimated download sizes on optional local package packs, retry buttons on failed installs, and clear surfacing of session kernel restart warnings or errors.

### Fixed
- **Sandboxed App & User-Site Visibility (`bubblewrap` / `preinstall`)**:
  - Kept `~/.openscidesk/app` and `~/.openscidesk/pysite` (`PYTHONUSERBASE`) read-only accessible inside the `bubblewrap` mount namespace while keeping databases, tokens, logs, and SSH credentials strictly masked; ensured dynamically created user site-packages are added to `sys.path` and reflected accurately across all four optional UI package presets (`leidenalg`, `igraph`, `pydeseq2`, `scikit-learn`, `rdkit`, etc.).
- **SSH Config Safety & Remote Host Lifecycle**:
  - Guarded `~/.ssh/config` writes with file locking, `.bak` backups, malformed-block protection, case-insensitive alias collision checks, whitespace quoting for `IdentityFile`, and strict `.pub` format validation.
  - Deleting a remote server now removes its persisted runbook and clears cached GPU probe state so deleted servers do not reappear; CPU-only re-probes now clear stale GPU counts cleanly and ignore SSH login banners.
- **Installer & Release Safety**:
  - Windows NSIS upgrades now prune older payload archives before unpacking new ones, `bootstrap.sh prepare` installs both `bubblewrap` and `openssh-client`, macOS bundle verification checks `otool -L` linkage across bundled binaries, and `export_public_release.py` rejects unsafe output targets (`/`, `$HOME`, source repo root).

## [0.3.0] - 2026-12-12

### Added
- **Standalone Desktop Installers (macOS, Windows, Linux)**:
  - **macOS (`OpenSciDesk-0.3.0-macos-arm64.dmg`)**: Native Swift/AppKit + `WKWebView` desktop shell (`OpenSciDesk.app`) with embedded standalone CPython 3.13, built-in Seatbelt sandboxing, and system-browser OAuth redirect.
  - **Windows (`OpenSciDesk-0.3.0-windows-x86_64-setup.exe`)**: Standard NSIS setup installer deploying the native `.NET 8` + `Microsoft Edge WebView2` desktop app (`OpenSciDesk.exe`, Start Menu / Desktop shortcuts, and Add/Remove Programs uninstaller) with an embedded minimal Ubuntu 24.04 WSL2 rootfs (`bubblewrap` + `openssh-client`), automatic offline rootfs bootstrap, and GUI WSL2 enablement.
  - **Linux (`OpenSciDesk-0.3.0-linux-x86_64.tar.gz`)**: Self-contained relocatable desktop/CLI tarball with optional desktop entry installer (`./install.sh`) and `bubblewrap` kernel sandboxing.
  - Added desktop bundle verification (`scripts/desktop/verify_bundles.py`) and Windows installer CI smoke workflow (`.github/workflows/windows-installer-smoke.yml`).
- **GUI Remote SSH Server Setup (`Settings -> Compute & Servers`)**:
  - Added `openscidesk/compute/ssh_setup.py` and `/api/v1/osd/compute/ssh-{key,hosts,hosts/test}` endpoints for managing `~/.ssh/config` host blocks safely without exposing private keys.
  - Exposed the **Compute & Servers** tab in Simple mode with inline server creation/editing, one-click local ED25519 key generation and copyable authorization command, live connection probes (OS, CPU, memory, GPU, Conda detection including CPU-only SSH hosts), and interactive troubleshooting hints.
- **On-Demand Local Scientific Package Packs**:
  - Added four one-click optional scientific presets in **Settings -> Compute & Servers** (`stats`, `singlecell`, `ml`, `chem`) alongside custom package installation, keeping default desktop installers slim (16 core packages by default; `BUNDLE_PROFILE=full` preserved via `scripts/desktop/desktop_packages_full.txt`).
- **Zero-CLI ChatGPT Subscription Sign-In & Quota-Saving Review**:
  - Added Web UI **Continue with ChatGPT** browser OAuth flow (`openscidesk/chatgpt_plan_auth.py` and `/api/v1/osd/models/chatgpt-plan/login/*`), auto-detecting available subscription models cleanly.
  - Added lightweight-tier (`-nano`, `-luna`, `-spark`) detection, low `reasoning.effort` defaults, and conservative repair-round defaults (`2` rounds when uncustomized) for ChatGPT-subscription-only workspaces.

### Changed
- Tightened build scripts (`build_linux_bundle.sh`, `build_macos_app.sh`) to strip local build-host paths from bytecode and native binaries, and sanitized personal/local strings across tests and prompts.

## [0.1.0] - 2026-11-24

### Added
- Initial public release of OpenSciDesk (MIT License).
- Interactive Science Canvas for side-by-side chat and versioned artifacts (figures with region annotations, tables, PDFs, split-pane LaTeX, Zotero-safe `.docx`, and 3D molecular viewer).
- Stateful Python and R kernels isolated via OS sandboxes (macOS Seatbelt, Linux/WSL2 `bubblewrap`) and optional Conda environments.
- 62 toggleable keyless scientific database connectors, multi-key web search pool with scholarly fallback, custom `stdio`/HTTP MCP manager, dual-slot independent review (`REV-01`–`REV-07`), and `.science.zip` (RO-Crate 1.1) session exports.
