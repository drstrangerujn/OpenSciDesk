//! Pure-Rust GUI shell state machine shared by the macOS and Windows WebView
//! shells. Contains zero `tao`/`wry`/`tray-icon` dependencies so every transition,
//! race guard, retry queue, recovery budget and debounce path is unit-tested on
//! Linux.

use crate::health::RecoveryTracker;
use crate::ipc_policy::IpcPolicy;
use crate::launch::LaunchUrl;
use crate::splash::{self, Locale, SplashAction, SplashError, SplashState};
use crate::url_policy;
use crate::window_state::SavedWindowState;
use std::time::{Duration, Instant};

pub const MENU_OPEN: &str = "open";
pub const MENU_RELOAD: &str = "reload";
pub const MENU_BROWSER: &str = "open_browser";
pub const MENU_LOGS: &str = "open_logs";
pub const MENU_QUIT: &str = "quit";
#[cfg(any(target_os = "macos", test))]
pub const MENU_ZOOM_IN: &str = "zoom_in";
#[cfg(any(target_os = "macos", test))]
pub const MENU_ZOOM_OUT: &str = "zoom_out";
#[cfg(any(target_os = "macos", test))]
pub const MENU_ZOOM_RESET: &str = "zoom_reset";

const DEBOUNCE_WINDOW: Duration = Duration::from_millis(500);

/// Platform capabilities and initial values for [`ShellState`].
#[derive(Debug, Clone)]
pub struct ShellOptions {
    pub locale: Locale,
    pub browser_fallback: bool,
    pub has_tray: bool,
    pub has_backend: bool,
    pub offers_restart_wsl_on_loss: bool,
    pub initial_zoom: f64,
    pub initial_state: SavedWindowState,
}

/// Failure payload sent by a backend worker.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ShellFailure {
    pub title: String,
    pub detail: String,
    pub show_wsl: bool,
    pub show_browser: bool,
    pub show_restart_wsl: bool,
    pub show_migrate: bool,
    pub wsl_kind: Option<String>,
}

/// Side effects emitted by [`ShellState`] for the thin GUI driver to perform.
#[derive(Debug, Clone, PartialEq)]
pub enum ShellEffect {
    Log(String),
    EvalSplash(String),
    LoadSplashHtml(&'static str),
    LoadUrl(LaunchUrl),
    LoadBase(String),
    ReloadWebview,
    #[cfg(any(target_os = "macos", test))]
    SetZoom(f64),
    StartMigration,
    SkipMigration,
    MintAndLoad,
    MintAndOpenBrowser,
    #[allow(dead_code)]
    OpenExternal(String),
    RevealLogs,
    CopyDiagnostics {
        app_url: Option<String>,
        wsl_kind: Option<String>,
    },
    ShowWindow,
    HideWindow,
    ShowMessageBox {
        title: String,
        detail: String,
    },
    SaveWindowState {
        zoom: f64,
        fallback: SavedWindowState,
    },
    SetNavOrigin(String),
    StartWatchdog {
        host: String,
        port: u16,
    },
    StopWatchdog,
    StartBackend {
        generation: u64,
    },
    StartEnableWsl,
    StartRestartWsl,
    MarkStartup(&'static str),
    FlushStartupTrace,
    Quit,
}

/// Pure event-driven state machine for the desktop GUI shell.
pub struct ShellState {
    opts: ShellOptions,
    pub app_url: Option<String>,
    paused_app_url: Option<String>,
    last_fatal_failure: Option<ShellFailure>,
    pub last_wsl_kind: Option<String>,
    splash_state: SplashState,
    splash_ready: bool,
    splash_shown: bool,
    pub current_zoom: f64,
    pub state_fallback: SavedWindowState,
    dirty_since: Option<Instant>,
    active_gen: u64,
    backend_busy: bool,
    pending_restart: bool,
    recovery: RecoveryTracker,
    ipc_policy: IpcPolicy,
}

impl ShellState {
    pub fn new(opts: ShellOptions, ipc_policy: IpcPolicy) -> Self {
        let locale = opts.locale;
        let current_zoom = opts.initial_zoom;
        let state_fallback = opts.initial_state;
        Self {
            opts,
            app_url: None,
            paused_app_url: None,
            last_fatal_failure: None,
            last_wsl_kind: None,
            splash_state: SplashState::new(locale),
            splash_ready: false,
            splash_shown: false,
            current_zoom,
            state_fallback,
            dirty_since: None,
            active_gen: 0,
            backend_busy: false,
            pending_restart: false,
            recovery: RecoveryTracker::default(),
            ipc_policy,
        }
    }

    pub fn set_has_tray(&mut self, has_tray: bool) {
        self.opts.has_tray = has_tray;
    }

    pub fn next_control_deadline(&self) -> Option<Instant> {
        self.dirty_since
    }

    pub fn update_saved_fallback(&mut self, state: SavedWindowState) {
        self.state_fallback = state;
    }

    #[cfg(any(target_os = "windows", target_os = "macos"))]
    pub fn set_window_init(&mut self, browser_fallback: bool, zoom: f64, state: SavedWindowState) {
        self.opts.browser_fallback = browser_fallback;
        self.current_zoom = zoom;
        self.state_fallback = state;
    }

    /// Claim the initial backend generation before creating the window.
    /// Returns `Some(generation)` when a worker should be spawned immediately.
    pub fn claim_initial_backend(&mut self) -> Option<u64> {
        if !self.opts.has_backend || self.backend_busy {
            return None;
        }
        self.active_gen += 1;
        self.backend_busy = true;
        Some(self.active_gen)
    }

    fn request_backend_start(&mut self, out: &mut Vec<ShellEffect>) {
        if !self.opts.has_backend {
            let failure = self.last_fatal_failure.clone().unwrap_or_else(|| ShellFailure {
                title: "OpenSciDesk could not start".into(),
                detail: "The desktop backend is unavailable in this installation.".into(),
                show_wsl: false,
                show_browser: false,
                show_restart_wsl: false,
                show_migrate: false,
                wsl_kind: self.last_wsl_kind.clone(),
            });
            if self.opts.browser_fallback {
                out.push(ShellEffect::ShowMessageBox {
                    title: failure.title,
                    detail: failure.detail,
                });
            } else {
                self.push_error(failure, out);
            }
            return;
        }
        if self.backend_busy {
            self.pending_restart = true;
            return;
        }
        self.active_gen += 1;
        self.backend_busy = true;
        self.pending_restart = false;
        out.push(ShellEffect::StartBackend {
            generation: self.active_gen,
        });
    }

    fn reset_splash_and_restart(&mut self, status: Option<&str>, out: &mut Vec<ShellEffect>) {
        if !self.opts.has_backend {
            self.request_backend_start(out);
            return;
        }
        self.ipc_policy.set_splash(true);
        self.ipc_policy.clear_error();
        self.splash_ready = false;
        self.splash_state = SplashState::new(self.opts.locale);
        if let Some(msg) = status {
            self.splash_state.set_status(msg, 10);
        }
        if !self.opts.browser_fallback {
            out.push(ShellEffect::LoadSplashHtml(splash::splash_html(
                self.opts.locale,
            )));
        }
        self.request_backend_start(out);
    }

    fn push_error(&mut self, err: ShellFailure, out: &mut Vec<ShellEffect>) {
        let show_browser = err.show_browser || self.app_url.is_some();
        self.splash_state.fail(SplashError {
            title: err.title.clone(),
            detail: err.detail.clone(),
            show_wsl: err.show_wsl,
            show_browser,
            show_restart_wsl: err.show_restart_wsl,
            show_migrate: err.show_migrate,
        });
        self.ipc_policy
            .set_error(true, err.show_wsl, err.show_restart_wsl, err.show_migrate);
        if self.splash_ready {
            out.push(ShellEffect::EvalSplash(splash::show_error_script(
                &err.title,
                &err.detail,
                err.show_wsl,
                show_browser,
                err.show_restart_wsl,
                err.show_migrate,
            )));
        }
    }

    pub fn on_moved_or_resized(&mut self, now: Instant) {
        self.dirty_since = Some(now + DEBOUNCE_WINDOW);
    }

    pub fn poll_dirty(&mut self, now: Instant) -> Vec<ShellEffect> {
        if let Some(at) = self.dirty_since {
            if now >= at {
                self.dirty_since = None;
                return vec![ShellEffect::SaveWindowState {
                    zoom: self.current_zoom,
                    fallback: self.state_fallback,
                }];
            }
        }
        Vec::new()
    }

    pub fn on_close_requested(&mut self) -> Vec<ShellEffect> {
        if self.opts.has_tray && !self.opts.browser_fallback {
            vec![ShellEffect::HideWindow]
        } else {
            vec![ShellEffect::Quit]
        }
    }

    pub fn on_status(&mut self, generation: u64, text: String, pct: u8) -> Vec<ShellEffect> {
        if generation != self.active_gen {
            return Vec::new();
        }
        let mut out = vec![ShellEffect::Log(text.clone())];
        self.splash_state.set_status(&text, pct);
        self.ipc_policy.clear_error();
        if self.splash_ready {
            out.push(ShellEffect::EvalSplash(splash::update_status_script(
                &text, pct,
            )));
        }
        out
    }

    #[cfg(any(target_os = "windows", test))]
    pub fn on_log(&mut self, generation: u64, line: String) -> Vec<ShellEffect> {
        if generation != self.active_gen {
            return Vec::new();
        }
        let mut out = vec![ShellEffect::Log(line.clone())];
        self.splash_state.push_log(&line);
        if self.splash_ready {
            out.push(ShellEffect::EvalSplash(splash::append_log_script(&line)));
        }
        out
    }

    pub fn on_ready(&mut self, generation: u64, url: LaunchUrl) -> Vec<ShellEffect> {
        let mut out = Vec::new();
        if generation != self.active_gen {
            return out;
        }
        self.backend_busy = false;
        if self.pending_restart {
            self.pending_restart = false;
            self.request_backend_start(&mut out);
            return out;
        }
        let base = url.base().to_string();
        out.push(ShellEffect::MarkStartup("server_ready"));
        out.push(ShellEffect::SetNavOrigin(base.clone()));
        self.ipc_policy.set_app_origin(&base);
        self.app_url = Some(base.clone());
        self.paused_app_url = None;
        self.splash_ready = false;
        if self.opts.browser_fallback {
            out.push(ShellEffect::MintAndOpenBrowser);
        } else {
            out.push(ShellEffect::LoadUrl(url));
        }
        if let Some(parts) = url_policy::split_http_url(&base) {
            out.push(ShellEffect::StartWatchdog {
                host: parts.host,
                port: parts.port,
            });
        }
        out
    }

    pub fn on_failed(&mut self, generation: u64, failure: ShellFailure) -> Vec<ShellEffect> {
        let mut out = Vec::new();
        if generation != 0 && generation != self.active_gen {
            return out;
        }
        if generation != 0 {
            self.backend_busy = false;
            if self.pending_restart {
                self.pending_restart = false;
                self.request_backend_start(&mut out);
                return out;
            }
        }
        out.push(ShellEffect::Log(format!(
            "{}: {}",
            failure.title, failure.detail
        )));
        self.last_wsl_kind = failure.wsl_kind.clone();
        if !self.opts.has_backend {
            self.last_fatal_failure = Some(failure.clone());
        }
        if self.opts.browser_fallback {
            out.push(ShellEffect::ShowMessageBox {
                title: failure.title,
                detail: failure.detail,
            });
        } else {
            self.push_error(failure, &mut out);
        }
        out
    }

    pub fn on_ipc(&mut self, message: &str) -> Vec<ShellEffect> {
        let mut out = Vec::new();
        match message {
            "splash_ready" => {
                if self.app_url.is_some() {
                    return out;
                }
                if !self.splash_ready {
                    self.splash_ready = true;
                    out.push(ShellEffect::MarkStartup("splash_ready"));
                    out.push(ShellEffect::EvalSplash(self.splash_state.replay_script()));
                    if !self.splash_shown {
                        self.splash_shown = true;
                        out.push(ShellEffect::ShowWindow);
                    }
                }
                return out;
            }
            "app_ready" => {
                out.push(ShellEffect::MarkStartup("app_ready"));
                out.push(ShellEffect::FlushStartupTrace);
                if !self.splash_shown && !self.opts.browser_fallback {
                    self.splash_shown = true;
                    out.push(ShellEffect::ShowWindow);
                }
                return out;
            }
            "focus_window" => {
                out.push(ShellEffect::ShowWindow);
                return out;
            }
            "relogin" => {
                if self.app_url.is_some() && !self.opts.browser_fallback {
                    out.push(ShellEffect::MintAndLoad);
                }
                return out;
            }
            _ => {}
        }
        match SplashAction::parse(message) {
            Some(SplashAction::Retry) => {
                self.recovery.reset();
                out.push(ShellEffect::StopWatchdog);
                self.app_url = None;
                self.paused_app_url = None;
                self.reset_splash_and_restart(None, &mut out);
            }
            Some(SplashAction::EnableWsl) => {
                let status = "Waiting for administrator approval…";
                self.splash_state.set_status(status, 10);
                out.push(ShellEffect::EvalSplash(splash::update_status_script(
                    status, 10,
                )));
                out.push(ShellEffect::StartEnableWsl);
            }
            Some(SplashAction::RestartWsl) => {
                let status = "Restarting WSL…";
                self.recovery.reset();
                out.push(ShellEffect::StopWatchdog);
                self.app_url = None;
                self.paused_app_url = None;
                self.splash_state.set_status(status, 10);
                out.push(ShellEffect::EvalSplash(splash::update_status_script(
                    status, 10,
                )));
                out.push(ShellEffect::StartRestartWsl);
            }
            Some(SplashAction::MigrateStart) => {
                let status = "Migrating data to OpenSciDesk 1.0…";
                self.splash_state.set_status(status, 15);
                out.push(ShellEffect::EvalSplash(splash::update_status_script(
                    status, 15,
                )));
                out.push(ShellEffect::StartMigration);
            }
            Some(SplashAction::MigrateSkip) => {
                let status = "Starting fresh with OpenSciDesk 1.0…";
                self.splash_state.set_status(status, 15);
                out.push(ShellEffect::EvalSplash(splash::update_status_script(
                    status, 15,
                )));
                out.push(ShellEffect::SkipMigration);
            }
            Some(SplashAction::OpenBrowser) => {
                if self.app_url.is_some() || self.paused_app_url.is_some() {
                    out.push(ShellEffect::MintAndOpenBrowser);
                }
            }
            Some(SplashAction::OpenLogs) => out.push(ShellEffect::RevealLogs),
            Some(SplashAction::CopyDiagnostics) => out.push(ShellEffect::CopyDiagnostics {
                app_url: self.app_url.clone(),
                wsl_kind: self.last_wsl_kind.clone(),
            }),
            None => {}
        }
        out
    }

    pub fn on_reveal_splash(&mut self) -> Vec<ShellEffect> {
        if !self.splash_shown && !self.opts.browser_fallback {
            self.splash_shown = true;
            vec![ShellEffect::ShowWindow]
        } else {
            Vec::new()
        }
    }

    pub fn on_page_loaded(&mut self, url: &str) -> Vec<ShellEffect> {
        if url.starts_with("http")
            && self
                .app_url
                .as_deref()
                .is_some_and(|app| url_policy::is_same_origin(url, app))
        {
            let mut out = vec![
                ShellEffect::MarkStartup("app_ready"),
                ShellEffect::FlushStartupTrace,
            ];
            if !self.splash_shown && !self.opts.browser_fallback {
                self.splash_shown = true;
                out.push(ShellEffect::ShowWindow);
            }
            out
        } else {
            Vec::new()
        }
    }

    /// Server is still alive but `/health` kept timing out. Keep waiting
    /// without killing or auto-restarting it, and surface a manual restart.
    pub fn on_server_slow(&mut self) -> Vec<ShellEffect> {
        let mut out = vec![ShellEffect::Log(
            "server health watchdog: server is alive but timing out; keeping it running".into(),
        )];
        if let Some(url) = self.app_url.take() {
            self.paused_app_url = Some(url);
        }
        let has_url = self.paused_app_url.is_some();
        let detail = if self.opts.offers_restart_wsl_on_loss {
            "The local OpenSciDesk server appears busy and has not responded yet. Waiting for it to finish — you can also restart it manually, restart WSL, or open the logs."
        } else {
            "The local OpenSciDesk server appears busy and has not responded yet. Waiting for it to finish — you can also restart it manually or open the logs."
        };
        let failure = ShellFailure {
            title: "OpenSciDesk is busy or not responding".into(),
            detail: detail.into(),
            show_wsl: false,
            show_browser: has_url,
            show_restart_wsl: self.opts.offers_restart_wsl_on_loss,
            show_migrate: false,
            wsl_kind: self.last_wsl_kind.clone(),
        };
        if self.opts.browser_fallback {
            out.push(ShellEffect::ShowMessageBox {
                title: failure.title,
                detail: failure.detail,
            });
        } else {
            self.splash_ready = false;
            self.splash_state = SplashState::new(self.opts.locale);
            self.push_error(failure, &mut out);
            out.push(ShellEffect::LoadSplashHtml(splash::splash_html(
                self.opts.locale,
            )));
            self.splash_shown = true;
            out.push(ShellEffect::ShowWindow);
        }
        out
    }

    /// Server answered `/v2/health` again after a `ServerSlow` notice.
    /// Same server process, so the existing session cookie still works.
    pub fn on_server_recovered(&mut self) -> Vec<ShellEffect> {
        let Some(base) = self.paused_app_url.take() else {
            return Vec::new();
        };
        self.app_url = Some(base.clone());
        self.ipc_policy.set_app_origin(&base);
        self.splash_ready = false;
        let mut out = vec![ShellEffect::Log(
            "server health watchdog: server responded again".into(),
        )];
        if !self.opts.browser_fallback {
            out.push(ShellEffect::LoadBase(base));
        }
        out
    }

    pub fn on_server_lost(&mut self, now: Instant) -> Vec<ShellEffect> {
        let mut out = vec![
            ShellEffect::Log("server health watchdog: server lost".into()),
            ShellEffect::StopWatchdog,
        ];
        self.app_url = None;
        self.paused_app_url = None;
        self.splash_state = SplashState::new(self.opts.locale);
        if self.recovery.try_claim_auto_restart(now) {
            let status = "Connection lost — reconnecting to OpenSciDesk…";
            out.push(ShellEffect::Log(status.into()));
            self.reset_splash_and_restart(Some(status), &mut out);
        } else {
            let detail = if self.opts.offers_restart_wsl_on_loss {
                "The local OpenSciDesk server is no longer responding. Restart it, restart WSL, or open the logs for details."
            } else {
                "The local OpenSciDesk server is no longer responding. Restart it or open the logs for details."
            };
            self.splash_ready = false;
            self.push_error(
                ShellFailure {
                    title: "OpenSciDesk server stopped".into(),
                    detail: detail.into(),
                    show_wsl: false,
                    show_browser: false,
                    show_restart_wsl: self.opts.offers_restart_wsl_on_loss,
                    show_migrate: false,
                    wsl_kind: self.last_wsl_kind.clone(),
                },
                &mut out,
            );
            if !self.opts.browser_fallback {
                out.push(ShellEffect::LoadSplashHtml(splash::splash_html(
                    self.opts.locale,
                )));
            }
            self.splash_shown = true;
            out.push(ShellEffect::ShowWindow);
        }
        out
    }

    pub fn on_wake(&mut self) -> Vec<ShellEffect> {
        if self.opts.browser_fallback {
            if self.app_url.is_some() {
                vec![ShellEffect::MintAndOpenBrowser]
            } else {
                Vec::new()
            }
        } else {
            vec![ShellEffect::ShowWindow]
        }
    }

    pub fn on_menu(&mut self, id: &str) -> Vec<ShellEffect> {
        match id {
            MENU_OPEN => self.on_wake(),
            MENU_QUIT => vec![ShellEffect::Quit],
            MENU_RELOAD => {
                if self.app_url.is_some() && !self.opts.browser_fallback {
                    vec![ShellEffect::ReloadWebview]
                } else {
                    let mut out = Vec::new();
                    self.reset_splash_and_restart(None, &mut out);
                    out
                }
            }
            #[cfg(any(target_os = "macos", test))]
            MENU_ZOOM_IN => self.apply_zoom((self.current_zoom + 0.1).min(3.0)),
            #[cfg(any(target_os = "macos", test))]
            MENU_ZOOM_OUT => self.apply_zoom((self.current_zoom - 0.1).max(0.5)),
            #[cfg(any(target_os = "macos", test))]
            MENU_ZOOM_RESET => self.apply_zoom(1.0),
            MENU_BROWSER => {
                if self.app_url.is_some() || self.paused_app_url.is_some() {
                    vec![ShellEffect::MintAndOpenBrowser]
                } else {
                    Vec::new()
                }
            }
            MENU_LOGS => vec![ShellEffect::RevealLogs],
            _ => Vec::new(),
        }
    }

    #[cfg(any(target_os = "macos", test))]
    fn apply_zoom(&mut self, zoom: f64) -> Vec<ShellEffect> {
        self.current_zoom = zoom;
        vec![
            ShellEffect::SetZoom(zoom),
            ShellEffect::SaveWindowState {
                zoom,
                fallback: self.state_fallback,
            },
        ]
    }

    #[cfg(any(target_os = "windows", test))]
    pub fn on_enable_wsl_done(&mut self, outcome: Result<bool, String>) -> Vec<ShellEffect> {
        // `Ok(true)` = enabled, `Ok(false)` = reboot required.
        self.ipc_policy.set_wsl_busy(false);
        let mut out = Vec::new();
        match outcome {
            Ok(true) => {
                let status = "WSL2 enabled. Retrying…";
                self.splash_state.set_status(status, 5);
                out.push(ShellEffect::EvalSplash(splash::update_status_script(
                    status, 5,
                )));
                self.request_backend_start(&mut out);
            }
            Ok(false) => {
                self.push_error(
                    ShellFailure {
                        title: "Restart Windows to finish enabling WSL2".into(),
                        detail: "WSL2 was enabled. Restart your PC, then open OpenSciDesk again."
                            .into(),
                        show_wsl: false,
                        show_browser: false,
                        show_restart_wsl: false,
                        show_migrate: false,
                        wsl_kind: self.last_wsl_kind.clone(),
                    },
                    &mut out,
                );
            }
            Err(detail) => {
                self.push_error(
                    ShellFailure {
                        title: "Enabling WSL2 failed".into(),
                        detail,
                        show_wsl: true,
                        show_browser: false,
                        show_restart_wsl: true,
                        show_migrate: false,
                        wsl_kind: self.last_wsl_kind.clone(),
                    },
                    &mut out,
                );
            }
        }
        out
    }

    #[cfg(any(target_os = "windows", test))]
    pub fn on_restart_wsl_done(&mut self, result: Result<(), String>) -> Vec<ShellEffect> {
        self.ipc_policy.set_wsl_busy(false);
        let mut out = Vec::new();
        match result {
            Ok(()) => {
                let status = "WSL restarted. Retrying…";
                self.splash_state.set_status(status, 5);
                out.push(ShellEffect::EvalSplash(splash::update_status_script(
                    status, 5,
                )));
                self.request_backend_start(&mut out);
            }
            Err(detail) => {
                self.push_error(
                    ShellFailure {
                        title: "Restarting WSL failed".into(),
                        detail,
                        show_wsl: false,
                        show_browser: false,
                        show_restart_wsl: true,
                        show_migrate: false,
                        wsl_kind: self.last_wsl_kind.clone(),
                    },
                    &mut out,
                );
            }
        }
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ipc_policy::IpcPolicyState;

    fn launch(port: u16, tok: &str) -> LaunchUrl {
        LaunchUrl::parse(
            &format!("http://127.0.0.1:{port}/#token={tok}"),
            "127.0.0.1",
            port,
        )
        .unwrap()
    }

    fn make_shell(offers_restart_wsl_on_loss: bool, has_tray: bool) -> ShellState {
        let opts = ShellOptions {
            locale: Locale::En,
            browser_fallback: false,
            has_tray,
            has_backend: true,
            offers_restart_wsl_on_loss,
            initial_zoom: 1.0,
            initial_state: SavedWindowState::default(),
        };
        let policy = IpcPolicy::new(IpcPolicyState {
            splash_active: true,
            ..Default::default()
        });
        ShellState::new(opts, policy)
    }

    #[test]
    fn ignores_stale_worker_events_and_drains_queued_retry() {
        let mut s = make_shell(false, true);
        let g1 = s.claim_initial_backend().unwrap();
        assert_eq!(g1, 1);

        // Retry while g1 is still running queues a restart instead of dropping it.
        let fx = s.on_ipc("retry");
        assert!(fx.contains(&ShellEffect::StopWatchdog));
        assert!(!fx.iter().any(|e| matches!(e, ShellEffect::StartBackend { .. })));

        // Stale g0 event is ignored.
        assert!(s.on_status(0, "old".into(), 10).is_empty());

        // When g1 finishes with Ready, queued restart triggers g2 instead of loading stale URL.
        let fx = s.on_ready(g1, launch(8760, "old"));
        assert_eq!(fx, vec![ShellEffect::StartBackend { generation: 2 }]);

        // Stale g1 failure after g2 started is ignored.
        assert!(s
            .on_failed(
                g1,
                ShellFailure {
                    title: "err".into(),
                    detail: "stale".into(),
                    show_wsl: false,
                    show_browser: false,
                    show_restart_wsl: false,
                    show_migrate: false,
                    wsl_kind: None,
                }
            )
            .is_empty());

        // g2 ready succeeds normally and never stores token in app_url / CopyDiagnostics / Debug.
        let url2 = launch(8761, "secret_new_tok");
        let fx = s.on_ready(2, url2.clone());
        assert!(fx.contains(&ShellEffect::LoadUrl(url2)));
        assert_eq!(s.app_url.as_deref(), Some("http://127.0.0.1:8761/"));
        let dbg = format!("{fx:?}");
        assert!(!dbg.contains("secret_new_tok"));
        assert!(fx.contains(&ShellEffect::StartWatchdog {
            host: "127.0.0.1".into(),
            port: 8761
        }));
        let diag_fx = s.on_ipc("copy_diagnostics");
        assert_eq!(
            diag_fx,
            vec![ShellEffect::CopyDiagnostics {
                app_url: Some("http://127.0.0.1:8761/".into()),
                wsl_kind: None,
            }]
        );
    }

    #[test]
    fn server_lost_auto_recovers_once_then_shows_manual_error() {
        let mut s = make_shell(true, true);
        let g1 = s.claim_initial_backend().unwrap();
        let _ = s.on_ready(g1, launch(8760, "t"));
        let t0 = Instant::now();

        let fx1 = s.on_server_lost(t0);
        assert!(fx1.contains(&ShellEffect::StopWatchdog));
        assert!(fx1.contains(&ShellEffect::StartBackend { generation: 2 }));
        assert_eq!(s.app_url, None);

        let _ = s.on_ready(2, launch(8760, "t"));
        let fx2 = s.on_server_lost(t0 + Duration::from_secs(30));
        assert!(!fx2.iter().any(|e| matches!(e, ShellEffect::StartBackend { .. })));
        assert!(fx2.contains(&ShellEffect::ShowWindow));
        assert!(s.ipc_policy.check("about:blank", "restart_wsl"));
    }

    #[test]
    fn reload_page_loaded_debounce_and_close_policy() {
        let mut s = make_shell(false, true);
        let g1 = s.claim_initial_backend().unwrap();
        assert_eq!(s.on_close_requested(), vec![ShellEffect::HideWindow]);
        s.set_has_tray(false);
        assert_eq!(s.on_close_requested(), vec![ShellEffect::Quit]);

        // Reload while app_url is None queues a restart.
        let fx = s.on_menu(MENU_RELOAD);
        assert!(fx.iter().any(|e| matches!(e, ShellEffect::LoadSplashHtml(_))));
        // Ready for g1 drains the queued restart to g2 instead of loading stale URL.
        assert_eq!(
            s.on_ready(g1, launch(8760, "abc")),
            vec![ShellEffect::StartBackend { generation: 2 }]
        );
        // Once g2 is ready, app_url is live and Reload refreshes the WebView.
        let _ = s.on_ready(2, launch(8760, "abc"));
        assert_eq!(s.on_menu(MENU_RELOAD), vec![ShellEffect::ReloadWebview]);
        assert!(s.on_log(2, "backend log".into()).contains(&ShellEffect::Log("backend log".into())));
        assert_eq!(s.on_reveal_splash(), vec![ShellEffect::ShowWindow]);
        assert!(s.on_reveal_splash().is_empty());
        let custom = SavedWindowState { x: 10, y: 20, ..SavedWindowState::default() };
        s.update_saved_fallback(custom);
        assert_eq!(s.state_fallback, custom);

        // PageLoaded matches redirected origin (window was already revealed above).
        let fx = s.on_page_loaded("http://127.0.0.1:8760/");
        assert_eq!(
            fx,
            vec![
                ShellEffect::MarkStartup("app_ready"),
                ShellEffect::FlushStartupTrace
            ]
        );
        // Late splash_ready after app_url is set is ignored.
        assert!(s.on_ipc("splash_ready").is_empty());
        assert!(s.on_page_loaded("http://127.0.0.1:9999/").is_empty());

        // Debounce deadline fires once after 500ms.
        let t0 = Instant::now();
        s.on_moved_or_resized(t0);
        assert!(s.next_control_deadline().is_some());
        assert!(s.poll_dirty(t0 + Duration::from_millis(200)).is_empty());
        let saved = s.poll_dirty(t0 + Duration::from_millis(500));
        assert!(matches!(saved.as_slice(), [ShellEffect::SaveWindowState { .. }]));
        assert!(s.next_control_deadline().is_none());

        // Zoom updates and persists.
        let zfx = s.on_menu(MENU_ZOOM_IN);
        assert!(matches!(
            zfx.as_slice(),
            [ShellEffect::SetZoom(_), ShellEffect::SaveWindowState { .. }]
        ));
    }

    #[test]
    fn wsl_recovery_callbacks_clear_busy_and_restart() {
        let mut s = make_shell(true, true);
        let fx = s.on_enable_wsl_done(Ok(true));
        assert!(fx.iter().any(|e| matches!(e, ShellEffect::StartBackend { .. })));
        let fx_reboot = s.on_enable_wsl_done(Ok(false));
        assert!(!fx_reboot.iter().any(|e| matches!(e, ShellEffect::StartBackend { .. })));

        // RestartWslDone while worker gen 1 is still active MUST queue gen 2 instead
        // of spawning a concurrent worker.
        let fx_restart = s.on_restart_wsl_done(Ok(()));
        assert!(!fx_restart.iter().any(|e| matches!(e, ShellEffect::StartBackend { .. })));
        let fx_drained = s.on_failed(
            1,
            ShellFailure {
                title: "stopped".into(),
                detail: "shutdown".into(),
                show_wsl: false,
                show_browser: false,
                show_restart_wsl: true,
                show_migrate: false,
                wsl_kind: None,
            },
        );
        assert_eq!(fx_drained, vec![ShellEffect::StartBackend { generation: 2 }]);

        // Recovery IPC updates splash_state status for replay.
        let _ = s.on_ipc("restart_wsl");
        assert!(s.splash_state.status.contains("Restarting WSL"));
    }

    #[test]
    fn fast_warm_launch_shows_window_before_splash_ready() {
        let mut s = make_shell(false, true);
        let g1 = s.claim_initial_backend().unwrap();
        let _ = s.on_ready(g1, launch(8760, "t"));
        let fx = s.on_ipc("app_ready");
        assert!(fx.contains(&ShellEffect::ShowWindow));
        assert!(s.on_ipc("splash_ready").is_empty());
    }

    #[test]
    fn retry_without_backend_reemits_fatal_failure() {
        let opts = ShellOptions {
            locale: Locale::En,
            browser_fallback: false,
            has_tray: true,
            has_backend: false,
            offers_restart_wsl_on_loss: false,
            initial_zoom: 1.0,
            initial_state: SavedWindowState::default(),
        };
        let policy = IpcPolicy::new(IpcPolicyState {
            splash_active: true,
            ..Default::default()
        });
        let mut s = ShellState::new(opts, policy);
        let _ = s.on_ipc("splash_ready");
        let _ = s.on_failed(
            0,
            ShellFailure {
                title: "This installation is incomplete".into(),
                detail: "missing runtime".into(),
                show_wsl: false,
                show_browser: false,
                show_restart_wsl: false,
                show_migrate: false,
                wsl_kind: None,
            },
        );
        let fx = s.on_ipc("retry");
        assert!(!fx.iter().any(|e| matches!(e, ShellEffect::StartBackend { .. })));
        assert!(!fx.iter().any(|e| matches!(e, ShellEffect::LoadSplashHtml(_))));
        assert!(fx.iter().any(|e| matches!(
            e,
            ShellEffect::EvalSplash(js) if js.contains("This installation is incomplete")
        )));
    }

    #[test]
    fn server_slow_keeps_waiting_without_auto_restart_and_recovers_with_load_base() {
        let mut s = make_shell(false, true);
        let g1 = s.claim_initial_backend().unwrap();
        let _ = s.on_ready(g1, launch(8760, "t"));

        let fx = s.on_server_slow();
        assert!(!fx.iter().any(|e| matches!(e, ShellEffect::StopWatchdog)));
        assert!(!fx.iter().any(|e| matches!(e, ShellEffect::StartBackend { .. })));
        assert!(fx.iter().any(|e| matches!(e, ShellEffect::LoadSplashHtml(_))));
        assert!(fx.contains(&ShellEffect::ShowWindow));
        assert_eq!(
            s.on_menu(MENU_BROWSER),
            vec![ShellEffect::MintAndOpenBrowser]
        );
        assert_eq!(
            s.on_ipc("open_browser"),
            vec![ShellEffect::MintAndOpenBrowser]
        );

        let rec = s.on_server_recovered();
        assert!(rec.contains(&ShellEffect::LoadBase("http://127.0.0.1:8760/".into())));
        assert!(!rec.iter().any(|e| matches!(e, ShellEffect::StartBackend { .. })));
    }

    #[test]
    fn relogin_migration_and_browser_fallback_emit_mint_effects() {
        let mut s = make_shell(false, true);
        let g1 = s.claim_initial_backend().unwrap();
        let _ = s.on_ready(g1, launch(8760, "secret"));
        assert_eq!(s.on_ipc("relogin"), vec![ShellEffect::MintAndLoad]);
        assert_eq!(s.on_menu(MENU_BROWSER), vec![ShellEffect::MintAndOpenBrowser]);

        let mig = s.on_ipc("migrate_start");
        assert!(mig.contains(&ShellEffect::StartMigration));
        let skip = s.on_ipc("migrate_skip");
        assert!(skip.contains(&ShellEffect::SkipMigration));

        // Browser fallback mode emits MintAndOpenBrowser on ready and wake.
        let opts = ShellOptions {
            locale: Locale::En,
            browser_fallback: true,
            has_tray: true,
            has_backend: true,
            offers_restart_wsl_on_loss: false,
            initial_zoom: 1.0,
            initial_state: SavedWindowState::default(),
        };
        let policy = IpcPolicy::new(IpcPolicyState::default());
        let mut bf = ShellState::new(opts, policy);
        let bg = bf.claim_initial_backend().unwrap();
        let ready_fx = bf.on_ready(bg, launch(8760, "tok"));
        assert!(ready_fx.contains(&ShellEffect::MintAndOpenBrowser));
        assert_eq!(bf.on_wake(), vec![ShellEffect::MintAndOpenBrowser]);
    }
}
