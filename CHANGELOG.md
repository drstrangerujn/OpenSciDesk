# Changelog

All notable changes to OpenSciDesk are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
