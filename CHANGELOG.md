# Changelog

All notable changes to OpenSciDesk are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
