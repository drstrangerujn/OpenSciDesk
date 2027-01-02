//! macOS shell: WKWebView window around the bundled Python runtime in
//! `OpenSciDesk.app/Contents/Resources`.

use crate::config::{self, Config};
use crate::downloads;
use crate::gui_common::{
    self, GuiHost, NavPolicy, ShellContext, UserEvent, MENU_BROWSER, MENU_LOGS, MENU_QUIT,
    MENU_RELOAD, MENU_ZOOM_IN, MENU_ZOOM_OUT, MENU_ZOOM_RESET,
};
use crate::health::{self, HealthIdentity, HealthProbeResult, ProgressDeadline, ReadyState};
use crate::ipc_policy::{IpcPolicy, IpcPolicyState};
use crate::launch::{self, LaunchUrl, LockVerdict, StartupExit};
use crate::logging::{self, Logger};
use crate::process_util::{run_with_timeout, send_sigterm, ManagedChild};
use crate::shell_state::{ShellFailure, ShellOptions, ShellState};
use crate::single_instance::{NotifyOutcome, UnixInstance, UnixRole};
use crate::splash::{self, Locale};
use crate::unix_runtime::{self, PythonRuntime, ReuseOutcome};
use crate::url_policy;
use crate::window_state::SavedWindowState;
use std::net::TcpListener;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tao::event_loop::{EventLoop, EventLoopBuilder, EventLoopProxy};
use tray_icon::menu::accelerator::{Accelerator, Code, Modifiers};
use tray_icon::menu::{AboutMetadata, Menu, MenuId, MenuItem, PredefinedMenuItem, Submenu};
use tray_icon::TrayIcon;
use wry::{PageLoadEvent, WebView, WebViewBuilder};

const HEALTH_DEADLINE: Duration = Duration::from_secs(35);
const HEALTH_HARD_DEADLINE: Duration = Duration::from_secs(300);
const TERM_GRACE: Duration = Duration::from_secs(12);
const LEGACY_STOP_TIMEOUT: Duration = Duration::from_secs(35);
const MIGRATE_TIMEOUT: Duration = Duration::from_secs(300);

static SIGTERM_RECEIVED: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_sigterm(_sig: libc::c_int) {
    SIGTERM_RECEIVED.store(true, Ordering::SeqCst);
}

fn install_sigterm_handler(proxy: EventLoopProxy<UserEvent>) {
    unsafe {
        libc::signal(
            libc::SIGTERM,
            handle_sigterm as *const () as libc::sighandler_t,
        );
    }
    let _ = std::thread::Builder::new()
        .name("openscidesk-sigterm".into())
        .spawn(move || {
            while !SIGTERM_RECEIVED.load(Ordering::SeqCst) {
                std::thread::sleep(Duration::from_millis(100));
            }
            let _ = proxy.send_event(UserEvent::Menu(MenuId::new(MENU_QUIT)));
        });
}

fn simple_failure(title: impl Into<String>, detail: impl Into<String>) -> ShellFailure {
    ShellFailure {
        title: title.into(),
        detail: detail.into(),
        show_wsl: false,
        show_browser: false,
        show_restart_wsl: false,
        show_migrate: false,
        wsl_kind: None,
    }
}

fn port_is_free(bind_host: &str, port: u16) -> bool {
    let host = config::client_host_for(bind_host);
    TcpListener::bind((host.as_str(), port)).is_ok()
}

/// Starts (or reuses) the bundled server and owns the managed child process.
struct MacBackend {
    runtime: PythonRuntime,
    logger: Logger,
    locale: Locale,
    child: Mutex<Option<ManagedChild>>,
    reused_port: Mutex<Option<u16>>,
    boot_id: Mutex<Option<String>>,
    shutting_down: AtomicBool,
}

impl MacBackend {
    fn new(config: Config, logger: Logger, locale: Locale) -> Self {
        let resources = config
            .app_dir
            .parent()
            .map(|contents| contents.join("Resources"))
            .unwrap_or_else(|| config.app_dir.join("..").join("Resources"));
        let runtime = PythonRuntime {
            python: resources.join("runtime").join("bin").join("python3"),
            src: resources.join("src"),
            config,
        };
        Self {
            runtime,
            logger,
            locale,
            child: Mutex::new(None),
            reused_port: Mutex::new(None),
            boot_id: Mutex::new(None),
            shutting_down: AtomicBool::new(false),
        }
    }

    fn current_boot_id(&self) -> Option<String> {
        config::lock_unpoisoned(&self.boot_id).clone()
    }

    fn is_child_alive(&self) -> Option<bool> {
        let mut guard = config::lock_unpoisoned(&self.child);
        let child = guard.as_mut()?;
        match child.try_wait() {
            Ok(Some(_)) => Some(false),
            Ok(None) => Some(true),
            Err(_) => None,
        }
    }

    fn mint_fresh_url(&self) -> Result<LaunchUrl, String> {
        self.runtime.mint_from_state()
    }

    fn open_in_browser(&self) {
        let run_dir = self.runtime.run_dir();
        match self.mint_fresh_url() {
            Ok(url) => match launch::write_redirect(&run_dir, &url) {
                Ok(path) => {
                    if let Err(err) = url_policy::open_local_redirect(&path, &run_dir) {
                        self.logger.log(&format!("open_local_redirect failed: {err}"));
                    }
                }
                Err(err) => self.logger.log(&format!("write_redirect failed: {err}")),
            },
            Err(err) => self.logger.log(&format!("mint for browser failed: {err}")),
        }
    }

    fn migrate_legacy(&self, progress: &dyn Fn(String, u8)) -> Result<(), String> {
        let data_dir = &self.runtime.config.data_dir;
        let Some(source) = config::legacy_source(data_dir) else {
            return Ok(());
        };
        // Stop any running legacy v0.6 server before copying SQLite state.
        if unix_runtime::legacy_server(&source).is_some() {
            progress("Stopping previous OpenSciDesk server…".into(), 20);
            if let Ok(pid_text) = std::fs::read_to_string(source.join("openai4s.pid")) {
                if let Ok(pid) = pid_text.trim().parse::<u32>() {
                    send_sigterm(pid);
                    let deadline = Instant::now() + LEGACY_STOP_TIMEOUT;
                    while unix_runtime::pid_alive(pid) {
                        if Instant::now() >= deadline {
                            return Err(
                                "The previous OpenSciDesk server did not stop within 35 seconds."
                                    .to_string(),
                            );
                        }
                        std::thread::sleep(Duration::from_millis(100));
                    }
                }
            }
        }
        let dest = self.runtime.config.v1_dir();
        if dest.exists() {
            return Err(format!(
                "Cannot migrate into {}: target directory already exists.",
                dest.display()
            ));
        }
        // Keep staging outside `data_dir` so `v06_migrator` accepts `source == data_dir`
        // while remaining on the parent directory/volume for atomic rename into `dest`.
        let nonce = health::generate_nonce();
        let staging = data_dir
            .parent()
            .unwrap_or(data_dir)
            .join(format!("openscidesk-v1-migrating-{nonce}"));
        progress("Migrating data to OpenSciDesk 1.0…".into(), 45);
        let mut cmd = self.runtime.command(self.runtime.config.preferred_port, None);
        cmd.args(config::migrator_args(&source, &staging));
        let out = run_with_timeout(&mut cmd, MIGRATE_TIMEOUT)
            .map_err(|e| format!("Failed to launch migrator: {e}"))?;
        if !config::migrator_exit_ok(out.code) {
            let err = String::from_utf8_lossy(&out.stderr);
            return Err(format!(
                "Migration failed (exit {:?}). Partial files were kept at {}.\n{}",
                out.code,
                staging.display(),
                logging::redact_line(err.trim())
            ));
        }
        if let Some(parent) = dest.parent() {
            std::fs::create_dir_all(parent).map_err(|e| {
                format!(
                    "Migration finished, but creating {} failed: {e}",
                    parent.display()
                )
            })?;
        }
        std::fs::rename(&staging, &dest).map_err(|e| {
            format!(
                "Migration finished, but moving {} to {} failed: {e}",
                staging.display(),
                dest.display()
            )
        })?;
        Ok(())
    }

    fn ensure_running(&self, progress: &dyn Fn(String, u8)) -> Result<LaunchUrl, ShellFailure> {
        self.runtime
            .validate()
            .map_err(|e| simple_failure("OpenSciDesk could not start", e))?;
        std::fs::create_dir_all(self.runtime.config.logs_dir()).map_err(|e| {
            simple_failure(
                "OpenSciDesk could not start",
                format!(
                    "cannot create {}: {e}",
                    self.runtime.config.logs_dir().display()
                ),
            )
        })?;
        let _ = std::fs::create_dir_all(self.runtime.config.data_dir.join("pycache"));
        launch::cleanup_old_redirects(&self.runtime.run_dir(), Duration::from_secs(60));

        if !config::migration_skipped(&self.runtime.config.data_dir) {
            if let Some(source) = config::legacy_source(&self.runtime.config.data_dir) {
                return Err(ShellFailure {
                    title: "Migrate data from OpenSciDesk 0.6?".into(),
                    detail: format!(
                        "Existing OpenSciDesk 0.6 data was found in {}.\n\
                         Migration copies your data into v1.0 without modifying the original files. \
                         Work done later in v1.0 cannot be moved back to 0.6.",
                        source.display()
                    ),
                    show_wsl: false,
                    show_browser: false,
                    show_restart_wsl: false,
                    show_migrate: true,
                    wsl_kind: None,
                });
            }
        }

        let version = config::app_version(&self.runtime.config.app_dir);
        progress("Checking for a running OpenSciDesk…".into(), 10);
        match self.runtime.try_reuse_or_stop_stale(&version, &self.logger) {
            ReuseOutcome::Reused(url) => {
                *config::lock_unpoisoned(&self.reused_port) =
                    url_policy::split_http_url(url.base()).map(|p| p.port);
                *config::lock_unpoisoned(&self.boot_id) =
                    launch::read_server_state(&self.runtime.config.v1_dir()).map(|s| s.boot_id);
                return Ok(url);
            }
            ReuseOutcome::Busy(port) => {
                return Err(simple_failure(
                    "OpenSciDesk is busy or not responding",
                    format!(
                        "OpenSciDesk is already running on port {port} but is busy. \
                         Wait for running work to finish, then click Retry."
                    ),
                ));
            }
            ReuseOutcome::StopFailed(err) => {
                return Err(simple_failure("OpenSciDesk could not start", err));
            }
            ReuseOutcome::NotRunning => {}
        }
        if self.shutting_down.load(Ordering::SeqCst) {
            return Err(simple_failure(
                "OpenSciDesk could not start",
                "OpenSciDesk is shutting down.",
            ));
        }

        progress("Starting OpenSciDesk server…".into(), 30);
        // Stop any previous child BEFORE allocating a port so retries keep the
        // same origin (and localStorage).
        let previous = {
            let mut guard = config::lock_unpoisoned(&self.child);
            if self.shutting_down.load(Ordering::SeqCst) {
                return Err(simple_failure(
                    "OpenSciDesk could not start",
                    "OpenSciDesk is shutting down.",
                ));
            }
            guard.take()
        };
        if let Some(mut old) = previous {
            let _ = old.terminate(TERM_GRACE);
            let _ = config::wait_port_free_on(
                &self.runtime.config.bind_host,
                self.runtime.config.preferred_port,
                Duration::from_secs(2),
            );
        }
        if self.shutting_down.load(Ordering::SeqCst) {
            return Err(simple_failure(
                "OpenSciDesk could not start",
                "OpenSciDesk is shutting down.",
            ));
        }

        let mut retried_once = false;
        let mut attempt_port = config::allocate_port(
            &self.runtime.config.bind_host,
            self.runtime.config.preferred_port,
        );
        loop {
            let nonce = health::generate_nonce();
            let spawn_expected = HealthIdentity::expected(version.clone(), Some(&nonce));
            let spawned = self
                .runtime
                .spawn_serve(attempt_port, &nonce)
                .map_err(|e| simple_failure("OpenSciDesk could not start", e))?;
            let log_path = spawned.log_path;
            let log_offset = spawned.log_offset;
            let token_file = spawned.token_file;
            self.logger.log(&format!(
                "spawned server pid {} on port {attempt_port}",
                spawned.child.id()
            ));
            {
                let mut guard = config::lock_unpoisoned(&self.child);
                if self.shutting_down.load(Ordering::SeqCst) {
                    drop(guard);
                    let mut child = spawned.child;
                    let _ = child.terminate(TERM_GRACE);
                    return Err(simple_failure(
                        "OpenSciDesk could not start",
                        "OpenSciDesk is shutting down.",
                    ));
                }
                *guard = Some(spawned.child);
                *config::lock_unpoisoned(&self.reused_port) = None;
            }

            progress("Waiting for OpenSciDesk to respond…".into(), 60);
            let start = Instant::now();
            let mut deadline = ProgressDeadline::new(HEALTH_DEADLINE, HEALTH_HARD_DEADLINE);
            let mut slow_notice = false;
            let mut healthy = false;
            let mut recovering_notice = false;
            let mut retry_port: Option<u16> = None;

            loop {
                if self.shutting_down.load(Ordering::SeqCst) {
                    return Err(simple_failure(
                        "OpenSciDesk could not start",
                        "OpenSciDesk is shutting down.",
                    ));
                }
                let exited = config::lock_unpoisoned(&self.child)
                    .as_mut()
                    .and_then(|c| c.try_wait().ok().flatten());
                if let Some(status) = exited {
                    let is_free = port_is_free(&self.runtime.config.bind_host, attempt_port);
                    match launch::classify_exit(status.code(), &log_path, log_offset, is_free) {
                        StartupExit::LockHeld => {
                            let st = launch::read_server_state(&self.runtime.config.v1_dir());
                            let alive =
                                st.as_ref().is_some_and(|s| unix_runtime::pid_alive(s.pid));
                            let reuse_exp = HealthIdentity::expected(version.clone(), None);
                            let probe = match (&st, alive) {
                                (Some(s), true) => health::classify_identity(
                                    &self.runtime.config.client_host,
                                    s.port,
                                    &reuse_exp,
                                ),
                                _ => HealthProbeResult::Unreachable,
                            };
                            match launch::judge_lock(st.as_ref(), alive, &probe) {
                                LockVerdict::Reuse(reused_port) => {
                                    if let Some(s) = st.as_ref() {
                                        config::save_last_port(
                                            &self.runtime.config.data_dir,
                                            reused_port,
                                        );
                                        *config::lock_unpoisoned(&self.reused_port) =
                                            Some(reused_port);
                                        *config::lock_unpoisoned(&self.boot_id) =
                                            Some(s.boot_id.clone());
                                        return launch::mint(&self.runtime.config.client_host, s)
                                            .map_err(|e| {
                                                simple_failure("OpenSciDesk could not start", e)
                                            });
                                    }
                                    return Err(simple_failure(
                                        "OpenSciDesk could not start",
                                        "Another program is using this OpenSciDesk data folder.",
                                    ));
                                }
                                LockVerdict::WaitBusy(busy_port) => {
                                    return Err(simple_failure(
                                        "OpenSciDesk is busy or not responding",
                                        format!(
                                            "OpenSciDesk is already running on port {busy_port} \
                                             but is busy. Wait for running work to finish."
                                        ),
                                    ));
                                }
                                LockVerdict::Replace { port: old_port, .. } if !retried_once => {
                                    retried_once = true;
                                    match self.runtime.cli(old_port, "stop") {
                                        Some(ref out) if out.success() => {
                                            let _ = config::wait_port_free_on(
                                                &self.runtime.config.bind_host,
                                                old_port,
                                                Duration::from_secs(2),
                                            );
                                            retry_port = Some(config::allocate_port(
                                                &self.runtime.config.bind_host,
                                                old_port,
                                            ));
                                            break;
                                        }
                                        _ => {
                                            return Err(simple_failure(
                                                "OpenSciDesk could not start",
                                                format!(
                                                    "Could not stop outdated server on port {old_port}.\nSee {}",
                                                    log_path.display()
                                                ),
                                            ));
                                        }
                                    }
                                }
                                LockVerdict::Replace { port: old_port, .. } => {
                                    return Err(simple_failure(
                                        "OpenSciDesk could not start",
                                        format!(
                                            "Outdated server on port {old_port} still holds the data folder lock.\nSee {}",
                                            log_path.display()
                                        ),
                                    ));
                                }
                                LockVerdict::Foreign(msg) => {
                                    return Err(simple_failure(
                                        "OpenSciDesk could not start",
                                        format!("{msg}\nSee {}", log_path.display()),
                                    ));
                                }
                            }
                        }
                        StartupExit::PortTaken if !retried_once => {
                            retried_once = true;
                            retry_port =
                                Some(config::allocate_port(&self.runtime.config.bind_host, 0));
                            break;
                        }
                        StartupExit::PortTaken => {
                            return Err(simple_failure(
                                "OpenSciDesk could not start",
                                format!(
                                    "Port {attempt_port} is already in use.\nSee {}",
                                    log_path.display()
                                ),
                            ));
                        }
                        StartupExit::Crashed(tail) => {
                            return Err(simple_failure(
                                "OpenSciDesk could not start",
                                format!(
                                    "The server exited during startup ({status}):\n{tail}\nSee {}",
                                    log_path.display()
                                ),
                            ));
                        }
                    }
                }
                if !healthy {
                    if let HealthProbeResult::Healthy(ident) = health::classify_identity(
                        &self.runtime.config.client_host,
                        attempt_port,
                        &spawn_expected,
                    ) {
                        *config::lock_unpoisoned(&self.boot_id) = ident.boot_id;
                        healthy = true;
                    }
                }
                if healthy {
                    match health::probe_ready(&self.runtime.config.client_host, attempt_port) {
                        ReadyState::Ready => break,
                        ReadyState::Recovering => {
                            if !recovering_notice {
                                recovering_notice = true;
                                progress(
                                    splash::strings(self.locale).recovering.to_string(),
                                    80,
                                );
                            }
                        }
                        ReadyState::Unreachable => {}
                    }
                }
                if !slow_notice && start.elapsed() >= Duration::from_secs(10) {
                    slow_notice = true;
                    progress("First launch can take a minute…".into(), 70);
                }
                let log_size = std::fs::metadata(&log_path).map(|m| m.len()).unwrap_or(0);
                if deadline.expired(Instant::now(), log_size) {
                    return Err(simple_failure(
                        "OpenSciDesk could not start",
                        format!(
                            "OpenSciDesk did not answer within {} seconds.\nSee {}",
                            HEALTH_DEADLINE.as_secs(),
                            log_path.display()
                        ),
                    ));
                }
                std::thread::sleep(health::poll_interval(start.elapsed()));
            }
            if let Some(next_port) = retry_port {
                attempt_port = next_port;
                continue;
            }
            config::save_last_port(&self.runtime.config.data_dir, attempt_port);
            progress("Opening OpenSciDesk…".into(), 100);
            return self
                .runtime
                .take_or_mint_launch_url(&token_file, attempt_port)
                .map_err(|e| simple_failure("OpenSciDesk could not start", e));
        }
    }

    fn shutdown(&self) {
        self.shutting_down.store(true, Ordering::SeqCst);
        let child = config::lock_unpoisoned(&self.child).take();
        let reused_port = config::lock_unpoisoned(&self.reused_port).take();
        if let Some(mut child) = child {
            let status = child.terminate(TERM_GRACE);
            self.logger.log(&format!("server stopped: {status:?}"));
        } else if let Some(port) = reused_port {
            let out = self.runtime.cli_with_timeout(port, "stop", TERM_GRACE);
            self.logger.log(&format!(
                "reused server on port {port} stop: {:?}",
                out.as_ref().map(|o| (o.code, o.timed_out))
            ));
        }
    }
}

fn spawn_mac_backend(backend: Arc<MacBackend>, generation: u64, proxy: EventLoopProxy<UserEvent>) {
    std::thread::spawn(move || {
        let report = |text: String, pct: u8| {
            let _ = proxy.send_event(UserEvent::Status(generation, text, pct));
        };
        let event = match backend.ensure_running(&report) {
            Ok(url) => UserEvent::Ready(generation, url),
            Err(failure) => UserEvent::Failed(generation, failure),
        };
        let _ = proxy.send_event(event);
    });
}

fn build_menu() -> Result<Menu, tray_icon::menu::Error> {
    let sep = PredefinedMenuItem::separator;
    let about = AboutMetadata {
        name: Some("OpenSciDesk".into()),
        version: Some(env!("CARGO_PKG_VERSION").into()),
        ..Default::default()
    };
    let quit = MenuItem::with_id(
        MENU_QUIT,
        "Quit OpenSciDesk",
        true,
        Some(Accelerator::new(Some(Modifiers::SUPER), Code::KeyQ)),
    );
    let app_menu = Submenu::with_items(
        "OpenSciDesk",
        true,
        &[
            &PredefinedMenuItem::about(None, Some(about)),
            &sep(),
            &PredefinedMenuItem::services(None),
            &sep(),
            &PredefinedMenuItem::hide(None),
            &PredefinedMenuItem::hide_others(None),
            &PredefinedMenuItem::show_all(None),
            &sep(),
            &quit,
        ],
    )?;
    let edit_menu = Submenu::with_items(
        "Edit",
        true,
        &[
            &PredefinedMenuItem::undo(None),
            &PredefinedMenuItem::redo(None),
            &sep(),
            &PredefinedMenuItem::cut(None),
            &PredefinedMenuItem::copy(None),
            &PredefinedMenuItem::paste(None),
            &PredefinedMenuItem::select_all(None),
        ],
    )?;
    let view_menu = Submenu::with_items(
        "View",
        true,
        &[
            &MenuItem::with_id(
                MENU_RELOAD,
                "Reload",
                true,
                Some(Accelerator::new(Some(Modifiers::SUPER), Code::KeyR)),
            ),
            &sep(),
            &MenuItem::with_id(
                MENU_ZOOM_IN,
                "Zoom In",
                true,
                Some(Accelerator::new(Some(Modifiers::SUPER), Code::Equal)),
            ),
            &MenuItem::with_id(
                MENU_ZOOM_OUT,
                "Zoom Out",
                true,
                Some(Accelerator::new(Some(Modifiers::SUPER), Code::Minus)),
            ),
            &MenuItem::with_id(
                MENU_ZOOM_RESET,
                "Actual Size",
                true,
                Some(Accelerator::new(Some(Modifiers::SUPER), Code::Digit0)),
            ),
            &sep(),
            &MenuItem::with_id(MENU_BROWSER, "Open in Browser", true, None),
            &MenuItem::with_id(MENU_LOGS, "Open Logs", true, None),
            &sep(),
            &PredefinedMenuItem::fullscreen(None),
        ],
    )?;
    let window_menu = Submenu::with_items(
        "Window",
        true,
        &[
            &PredefinedMenuItem::minimize(None),
            &PredefinedMenuItem::maximize(None),
            &sep(),
            &PredefinedMenuItem::close_window(None),
            &sep(),
            &PredefinedMenuItem::bring_all_to_front(None),
        ],
    )?;
    window_menu.set_as_windows_menu_for_nsapp();
    let menu = Menu::new();
    menu.append_items(&[&app_menu, &edit_menu, &view_menu, &window_menu])?;
    Ok(menu)
}

struct MacHost {
    backend: Arc<MacBackend>,
    icon_path: PathBuf,
    logger: Logger,
    menu: Option<Menu>,
}

impl GuiHost for MacHost {
    fn on_init(&mut self) -> Option<TrayIcon> {
        match build_menu() {
            Ok(m) => {
                m.init_for_nsapp();
                self.menu = Some(m);
                match gui_common::build_tray(&[self.icon_path.as_path()], "Quit OpenSciDesk") {
                    Ok(icon) => Some(icon),
                    Err(err) => {
                        self.logger.log(&format!("menu-bar item unavailable: {err}"));
                        None
                    }
                }
            }
            Err(err) => {
                self.logger.log(&format!("menu unavailable: {err}"));
                None
            }
        }
    }

    fn on_start_backend(&mut self, generation: u64, proxy: EventLoopProxy<UserEvent>) {
        spawn_mac_backend(self.backend.clone(), generation, proxy);
    }

    fn on_shutdown(&mut self) {
        self.backend.shutdown();
    }

    fn child_alive_probe(&self) -> Option<gui_common::ChildAliveProbe> {
        let backend = self.backend.clone();
        Some(Arc::new(move || backend.is_child_alive()))
    }

    fn current_boot_id(&self) -> Option<String> {
        self.backend.current_boot_id()
    }

    fn on_mint_and_load(&mut self, proxy: EventLoopProxy<UserEvent>) {
        let backend = self.backend.clone();
        let logger = self.logger.clone();
        std::thread::spawn(move || match backend.mint_fresh_url() {
            Ok(url) => {
                let _ = proxy.send_event(UserEvent::LoadMinted(url));
            }
            Err(err) => logger.log(&format!("relogin mint failed: {err}")),
        });
    }

    fn on_mint_and_open_browser(&mut self) {
        let backend = self.backend.clone();
        std::thread::spawn(move || backend.open_in_browser());
    }

    fn on_start_migration(&mut self, proxy: EventLoopProxy<UserEvent>) {
        let backend = self.backend.clone();
        let logger = self.logger.clone();
        std::thread::spawn(move || {
            let report = |text: String, _pct: u8| {
                logger.log(&format!("migration: {text}"));
            };
            match backend.migrate_legacy(&report) {
                Ok(()) => {
                    let _ = proxy.send_event(UserEvent::Ipc("retry".into()));
                }
                Err(detail) => {
                    let _ = proxy.send_event(UserEvent::Failed(
                        0,
                        ShellFailure {
                            title: "Migration failed".into(),
                            detail,
                            show_wsl: false,
                            show_browser: false,
                            show_restart_wsl: false,
                            show_migrate: true,
                            wsl_kind: None,
                        },
                    ));
                }
            }
        });
    }

    fn on_skip_migration(&mut self, proxy: EventLoopProxy<UserEvent>) {
        let data_dir = self.backend.runtime.config.data_dir.clone();
        let logger = self.logger.clone();
        std::thread::spawn(move || {
            if let Err(err) = config::mark_migration_skipped(&data_dir) {
                logger.log(&format!("cannot write migration.json: {err}"));
            }
            let _ = proxy.send_event(UserEvent::Ipc("retry".into()));
        });
    }
}

pub fn run() -> i32 {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.iter().any(|a| a == "--version" || a == "-V") {
        println!("OpenSciDesk {}", env!("CARGO_PKG_VERSION"));
        return 0;
    }
    let config = match Config::from_env() {
        Ok(config) => config,
        Err(err) => {
            eprintln!("OpenSciDesk: {err}");
            return 1;
        }
    };
    let _ = std::fs::create_dir_all(config.logs_dir());
    logging::rotate_logs(&config.logs_dir());
    let logger = Logger::new(&config.logs_dir(), "desktop.log");
    logger.log(&format!("OpenSciDesk {} starting", env!("CARGO_PKG_VERSION")));

    let instance = match UnixInstance::acquire(&config.data_dir) {
        Ok(UnixRole::Primary(instance)) => Some(instance),
        Ok(UnixRole::Secondary) => match UnixInstance::notify_existing(&config.data_dir) {
            NotifyOutcome::Quitting => {
                match UnixInstance::acquire_after_quitting(
                    &config.data_dir,
                    Duration::from_secs(16),
                ) {
                    Ok(UnixRole::Primary(instance)) => Some(instance),
                    Ok(UnixRole::Secondary) => return 0,
                    Err(err) => {
                        logger.log(&format!("single-instance retry failed: {err}"));
                        None
                    }
                }
            }
            NotifyOutcome::Shown | NotifyOutcome::Failed => return 0,
        },
        Err(err) => {
            logger.log(&format!("single-instance check failed: {err}"));
            None
        }
    };
    let quitting = instance.as_ref().map(|inst| inst.quitting_flag());

    let event_loop: EventLoop<UserEvent> = EventLoopBuilder::with_user_event().build();
    let proxy = event_loop.create_proxy();
    if let Some(instance) = &instance {
        let wake = Mutex::new(proxy.clone());
        if let Err(err) = instance.start_wake_listener(move || {
            let p = config::lock_unpoisoned(&wake);
            let _ = p.send_event(UserEvent::Wake);
        }) {
            logger.log(&err);
        }
    }
    gui_common::forward_menu_events(&proxy);
    gui_common::forward_tray_events(&proxy);
    install_sigterm_handler(proxy.clone());

    let locale = Locale::detect();
    let backend = Arc::new(MacBackend::new(config.clone(), logger.clone(), locale));
    let policy = NavPolicy::default();
    let ipc_policy = IpcPolicy::new(IpcPolicyState {
        splash_active: true,
        ..Default::default()
    });
    let server_version = config::app_version(&config.app_dir);
    let mut shell = ShellState::new(
        ShellOptions {
            locale,
            browser_fallback: false,
            has_tray: true,
            has_backend: true,
            offers_restart_wsl_on_loss: false,
            initial_zoom: 1.0,
            initial_state: SavedWindowState::default(),
        },
        ipc_policy.clone(),
    );
    // Start backend worker in parallel with window/WKWebView initialization.
    if let Some(generation) = shell.claim_initial_backend() {
        spawn_mac_backend(backend.clone(), generation, proxy.clone());
    }

    let (window, restored, bg) = match gui_common::create_main_window(
        &event_loop,
        &config.data_dir,
        (960.0, 640.0),
        (1360.0, 880.0),
        None,
    ) {
        Ok(tuple) => tuple,
        Err(err) => {
            eprintln!("OpenSciDesk: cannot create window: {err}");
            return 1;
        }
    };

    let current_zoom = restored.as_ref().map(|s| s.zoom).unwrap_or(1.0);
    let initial_state = restored.unwrap_or(SavedWindowState {
        x: 0,
        y: 0,
        w: 1360,
        h: 880,
        maximized: false,
        zoom: current_zoom,
    });
    shell.set_window_init(false, current_zoom, initial_state);

    let download_logger = logger.clone();
    let page_proxy = proxy.clone();
    let builder = WebViewBuilder::new()
        .with_html(splash::splash_html(locale))
        .with_background_color(bg)
        .with_devtools(cfg!(debug_assertions))
        .with_download_started_handler(|url, path| {
            let dest = downloads::download_destination(&downloads::downloads_dir(), &url, path);
            *path = dest;
            true
        })
        .with_download_completed_handler(move |url, path, ok| {
            let state = if ok { "finished" } else { "failed" };
            download_logger.log(&format!(
                "download {state}: {} -> {path:?}",
                logging::redact_url(&url)
            ));
        })
        .with_on_page_load_handler(move |event, url| {
            if matches!(event, PageLoadEvent::Finished) {
                let _ = page_proxy.send_event(UserEvent::PageLoaded(url));
            }
        });
    let webview: WebView =
        match gui_common::with_policy_handlers(builder, &policy, &ipc_policy, &proxy)
            .build(&window)
        {
            Ok(webview) => webview,
            Err(err) => {
                eprintln!("OpenSciDesk: cannot create WebView: {err}");
                return 1;
            }
        };
    if (current_zoom - 1.0).abs() > f64::EPSILON {
        let _ = webview.zoom(current_zoom);
    }
    gui_common::spawn_splash_fallback(proxy.clone());

    let icon_path = config
        .app_dir
        .parent()
        .map(|contents| contents.join("Resources").join("OpenSciDesk.png"))
        .unwrap_or_default();
    let host = MacHost {
        backend,
        icon_path,
        logger: logger.clone(),
        menu: None,
    };
    let ctx = ShellContext {
        config,
        server_version,
        webview_version: None,
        logger,
        policy,
        proxy,
        quitting,
    };
    gui_common::run_gui_shell(event_loop, window, Some(webview), shell, ctx, host, instance)
}
