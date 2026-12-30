//! macOS shell: WKWebView window around the bundled Python runtime in
//! `OpenSciDesk.app/Contents/Resources`.

use crate::config::{self, Config};
use crate::downloads;
use crate::gui_common::{
    self, GuiHost, NavPolicy, ShellContext, UserEvent, MENU_BROWSER, MENU_LOGS, MENU_QUIT,
    MENU_RELOAD, MENU_ZOOM_IN, MENU_ZOOM_OUT, MENU_ZOOM_RESET,
};
use crate::health::{self, HealthIdentity, ProgressDeadline};
use crate::ipc_policy::{IpcPolicy, IpcPolicyState};
use crate::logging::{self, Logger};
use crate::process_util::ManagedChild;
use crate::shell_state::{ShellFailure, ShellOptions, ShellState};
use crate::single_instance::{NotifyOutcome, UnixInstance, UnixRole};
use crate::splash::{self, Locale};
use crate::unix_runtime::{PythonRuntime, ReuseOutcome};
use crate::url_policy;
use crate::window_state::SavedWindowState;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tao::event_loop::{EventLoop, EventLoopBuilder, EventLoopProxy};
use tray_icon::menu::accelerator::{Accelerator, Code, Modifiers};
use tray_icon::menu::{AboutMetadata, Menu, MenuItem, PredefinedMenuItem, Submenu};
use tray_icon::TrayIcon;
use wry::{PageLoadEvent, WebView, WebViewBuilder};

const HEALTH_DEADLINE: Duration = Duration::from_secs(35);
const HEALTH_HARD_DEADLINE: Duration = Duration::from_secs(300);
const TERM_GRACE: Duration = Duration::from_secs(12);

/// Starts (or reuses) the bundled server and owns the managed child process.
struct MacBackend {
    runtime: PythonRuntime,
    logger: Logger,
    child: Mutex<Option<ManagedChild>>,
    reused_port: Mutex<Option<u16>>,
    shutting_down: AtomicBool,
}

impl MacBackend {
    fn new(config: Config, logger: Logger) -> Self {
        let resources = config
            .app_dir
            .parent()
            .map(|contents| contents.join("Resources"))
            .unwrap_or_else(|| config.app_dir.join("..").join("Resources"));
        let runtime = PythonRuntime {
            python: resources.join("runtime").join("bin").join("python3"),
            src: resources.join("src"),
            enforce_sandbox: true,
            config,
        };
        Self {
            runtime,
            logger,
            child: Mutex::new(None),
            reused_port: Mutex::new(None),
            shutting_down: AtomicBool::new(false),
        }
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

    fn ensure_running(&self, progress: &dyn Fn(String, u8)) -> Result<String, String> {
        self.runtime.validate()?;
        std::fs::create_dir_all(self.runtime.config.logs_dir()).map_err(|e| {
            format!(
                "cannot create {}: {e}",
                self.runtime.config.logs_dir().display()
            )
        })?;
        let _ = std::fs::create_dir_all(self.runtime.config.data_dir.join("pycache"));

        let version = config::app_version(&self.runtime.config.app_dir);
        progress("Checking for a running OpenSciDesk…".into(), 10);
        match self.runtime.try_reuse_or_stop_stale(&version, &self.logger) {
            ReuseOutcome::Reused(url) => {
                *config::lock_unpoisoned(&self.reused_port) =
                    url_policy::split_http_url(&url).map(|p| p.port);
                return Ok(url);
            }
            ReuseOutcome::StopFailed(err) => return Err(err),
            ReuseOutcome::NotRunning => {}
        }
        if self.shutting_down.load(Ordering::SeqCst) {
            return Err("OpenSciDesk is shutting down.".into());
        }

        progress("Starting OpenSciDesk server…".into(), 30);
        // Stop any previous child BEFORE allocating a port so retries keep the
        // same origin (and localStorage).
        let previous = {
            let mut guard = config::lock_unpoisoned(&self.child);
            if self.shutting_down.load(Ordering::SeqCst) {
                return Err("OpenSciDesk is shutting down.".into());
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
            return Err("OpenSciDesk is shutting down.".into());
        }

        let nonce = health::generate_nonce();
        let spawn_expected = HealthIdentity::expected(version, Some(&nonce));
        let port = config::allocate_port(
            &self.runtime.config.bind_host,
            self.runtime.config.preferred_port,
        );

        let (child, app_out) = self.runtime.spawn_serve(port, &nonce)?;
        self.logger
            .log(&format!("spawned server pid {} on port {port}", child.id()));
        {
            let mut guard = config::lock_unpoisoned(&self.child);
            if self.shutting_down.load(Ordering::SeqCst) {
                drop(guard);
                let mut child = child;
                let _ = child.terminate(TERM_GRACE);
                return Err("OpenSciDesk is shutting down.".into());
            }
            *guard = Some(child);
            *config::lock_unpoisoned(&self.reused_port) = None;
        }

        progress("Waiting for OpenSciDesk to respond…".into(), 60);
        let start = Instant::now();
        let mut deadline = ProgressDeadline::new(HEALTH_DEADLINE, HEALTH_HARD_DEADLINE);
        let mut slow_notice = false;
        loop {
            if self.shutting_down.load(Ordering::SeqCst) {
                return Err("OpenSciDesk is shutting down.".into());
            }
            if let Some(child) = config::lock_unpoisoned(&self.child).as_mut() {
                if let Ok(Some(status)) = child.try_wait() {
                    return Err(format!(
                        "The server exited during startup ({status}).\nSee {}",
                        app_out.display()
                    ));
                }
            }
            if health::probe_identity(&self.runtime.config.client_host, port, &spawn_expected) {
                break;
            }
            if !slow_notice && start.elapsed() >= Duration::from_secs(10) {
                slow_notice = true;
                progress("First launch can take a minute…".into(), 70);
            }
            let log_size = std::fs::metadata(&app_out).map(|m| m.len()).unwrap_or(0);
            if deadline.expired(Instant::now(), log_size) {
                return Err(format!(
                    "OpenSciDesk did not answer within {} seconds.\nSee {}",
                    HEALTH_DEADLINE.as_secs(),
                    app_out.display()
                ));
            }
            std::thread::sleep(health::poll_interval(start.elapsed()));
        }
        config::save_last_port(&self.runtime.config.data_dir, port);
        progress("Opening OpenSciDesk…".into(), 100);
        Ok(self.runtime.resolve_url(port))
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
            Err(detail) => UserEvent::Failed(
                generation,
                ShellFailure {
                    title: "OpenSciDesk could not start".into(),
                    detail,
                    show_wsl: false,
                    show_browser: false,
                    show_restart_wsl: false,
                    wsl_kind: None,
                },
            ),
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

    let backend = Arc::new(MacBackend::new(config.clone(), logger.clone()));
    let locale = Locale::detect();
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
