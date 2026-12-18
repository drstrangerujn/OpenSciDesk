//! macOS shell: WKWebView window around the bundled Python runtime in
//! `OpenSciDesk.app/Contents/Resources`.

use crate::config::{self, Config};
use crate::diagnostics::{self, DiagnosticsInfo};
use crate::downloads;
use crate::gui_common::{
    self, NavPolicy, UserEvent, MENU_BROWSER, MENU_LOGS, MENU_OPEN, MENU_QUIT, MENU_RELOAD,
    MENU_ZOOM_IN, MENU_ZOOM_OUT, MENU_ZOOM_RESET,
};
use crate::health::{self, HealthIdentity, HealthProbeResult, ProgressDeadline};
use crate::ipc_policy::{IpcPolicy, IpcPolicyState};
use crate::logging::{self, Logger};
use crate::process_util::{run_with_timeout, spawn_managed, CmdOutput, ManagedChild};
use crate::single_instance::{UnixInstance, UnixRole};
use crate::splash::{self, Locale, SplashAction, SplashError, SplashState};
use crate::startup_trace;
use crate::url_policy;
use crate::window_state::{self, MonitorRect, SavedWindowState};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tao::dpi::{LogicalSize, PhysicalPosition, PhysicalSize};
use tao::event::{Event, StartCause, WindowEvent};
use tao::event_loop::{ControlFlow, EventLoop, EventLoopBuilder, EventLoopProxy};
use tao::window::{Window, WindowBuilder};
use tray_icon::menu::accelerator::{Accelerator, Code, Modifiers};
use tray_icon::menu::{AboutMetadata, Menu, MenuItem, PredefinedMenuItem, Submenu};
use wry::{PageLoadEvent, WebView, WebViewBuilder};

const HEALTH_DEADLINE: Duration = Duration::from_secs(35);
const HEALTH_HARD_DEADLINE: Duration = Duration::from_secs(300);
const CLI_TIMEOUT: Duration = Duration::from_secs(20);
const TERM_GRACE: Duration = Duration::from_secs(3);
const SPLASH_FALLBACK: Duration = Duration::from_millis(400);

/// Starts (or reuses) the bundled server and owns the managed child process.
struct MacBackend {
    python: PathBuf,
    src: PathBuf,
    config: Config,
    logger: Logger,
    child: Mutex<Option<ManagedChild>>,
    shutting_down: AtomicBool,
}

impl MacBackend {
    fn new(config: Config, logger: Logger) -> Self {
        // <App>.app/Contents/MacOS/OpenSciDesk -> <App>.app/Contents/Resources
        let resources = config
            .app_dir
            .parent()
            .map(|contents| contents.join("Resources"))
            .unwrap_or_else(|| config.app_dir.join("..").join("Resources"));
        Self {
            python: resources.join("runtime").join("bin").join("python3"),
            src: resources.join("src"),
            config,
            logger,
            child: Mutex::new(None),
            shutting_down: AtomicBool::new(false),
        }
    }

    fn command(&self, port: u16, nonce: Option<&str>) -> Command {
        let mut cmd = Command::new(&self.python);
        let bin_dir = self.python.parent().map(Path::to_path_buf).unwrap_or_default();
        let existing = std::env::var_os("PATH")
            .unwrap_or_else(|| "/usr/bin:/bin:/usr/sbin:/sbin".into());
        let mut paths = vec![bin_dir];
        paths.extend(std::env::split_paths(&existing));
        let path = std::env::join_paths(paths).unwrap_or(existing);
        let data = &self.config.data_dir;
        cmd.env("PATH", path)
            .env("PYTHONPATH", &self.src)
            .env("OPENAI4S_DATA_DIR", data)
            .env("OPENSCIDESK_DATA_DIR", data)
            .env("OPENAI4S_HOST", &self.config.bind_host)
            .env("OPENAI4S_PORT", port.to_string())
            .env("OPENAI4S_KERNEL_SANDBOX", "enforce")
            .env(config::SLIM_RUNTIME_ENV, config::slim_runtime_value())
            .env("PYTHONUSERBASE", data.join("pysite"))
            .env("PYTHONPYCACHEPREFIX", data.join("pycache"))
            .env("MPLBACKEND", "Agg")
            .current_dir(data);
        if let Some(nonce) = nonce {
            cmd.env("OPENSCIDESK_LAUNCH_NONCE", nonce);
        }
        cmd
    }

    fn cli(&self, port: u16, sub: &str) -> Option<CmdOutput> {
        let mut cmd = self.command(port, None);
        cmd.args(["-P", "-m", "openscidesk", sub]);
        run_with_timeout(&mut cmd, CLI_TIMEOUT).ok()
    }

    fn cli_url(&self, port: u16) -> Option<String> {
        self.cli(port, "url")
            .filter(CmdOutput::success)
            .and_then(|out| url_policy::extract_http_url(&out.stdout_lossy()))
    }

    fn app_out(&self) -> PathBuf {
        self.config.logs_dir().join("app.out")
    }

    fn begin_shutdown(&self) {
        self.shutting_down.store(true, Ordering::SeqCst);
    }

    fn ensure_running(&self, progress: &dyn Fn(String, u8)) -> Result<String, String> {
        if !self.python.is_file() || !self.src.is_dir() {
            return Err(format!(
                "The bundled runtime is missing:\n{}\n{}",
                self.python.display(),
                self.src.display()
            ));
        }
        std::fs::create_dir_all(self.config.logs_dir())
            .map_err(|e| format!("cannot create {}: {e}", self.config.logs_dir().display()))?;
        let _ = std::fs::create_dir_all(self.config.data_dir.join("pycache"));

        let version = config::app_version(&self.config.app_dir);
        let nonce = health::generate_nonce();
        let expected = HealthIdentity::expected(version, Some(&nonce));

        progress("Checking for a running OpenSciDesk…".into(), 10);
        let preferred = self.config.preferred_port;
        match health::classify_identity(&self.config.client_host, preferred, &expected) {
            HealthProbeResult::Healthy(_) => {
                config::save_last_port(&self.config.data_dir, preferred);
                let url = self
                    .cli_url(preferred)
                    .unwrap_or_else(|| format!("http://127.0.0.1:{preferred}/"));
                self.logger.log(&format!(
                    "reusing running server at {}",
                    logging::redact_url(&url)
                ));
                return Ok(url);
            }
            HealthProbeResult::VersionMismatch(_) => {
                self.logger.log("stopping stale server with mismatched version/nonce");
                let _ = self.cli(preferred, "stop");
            }
            HealthProbeResult::Foreign | HealthProbeResult::Unreachable => {}
        }

        if self.shutting_down.load(Ordering::SeqCst) {
            return Err("OpenSciDesk is shutting down.".into());
        }

        progress("Starting OpenSciDesk server…".into(), 30);
        let port = config::allocate_loopback_port(preferred);
        let app_out = self.app_out();
        let _ = logging::rotate_if_larger(&app_out, logging::MAX_LOG_BYTES);
        let log = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&app_out)
            .map_err(|e| format!("cannot open {}: {e}", app_out.display()))?;
        let log_err = log.try_clone().map_err(|e| e.to_string())?;
        let port_text = port.to_string();
        let mut cmd = self.command(port, Some(&nonce));
        cmd.args(["-u", "-P", "-m", "openscidesk", "serve", "--no-browser"])
            .args(["--host", &self.config.bind_host, "--port", &port_text])
            .stdout(Stdio::from(log))
            .stderr(Stdio::from(log_err));

        let mut previous = {
            let mut guard = self.child.lock().unwrap();
            if self.shutting_down.load(Ordering::SeqCst) {
                return Err("OpenSciDesk is shutting down.".into());
            }
            guard.take()
        };
        if let Some(mut old) = previous.take() {
            let _ = old.terminate(Duration::from_millis(500));
        }
        let child = spawn_managed(&mut cmd).map_err(|e| format!("cannot start the server: {e}"))?;
        self.logger
            .log(&format!("spawned server pid {} on port {port}", child.id()));
        {
            let mut guard = self.child.lock().unwrap();
            if self.shutting_down.load(Ordering::SeqCst) {
                drop(guard);
                let mut child = child;
                let _ = child.terminate(Duration::from_millis(200));
                return Err("OpenSciDesk is shutting down.".into());
            }
            *guard = Some(child);
        }

        progress("Waiting for OpenSciDesk to respond…".into(), 60);
        let start = Instant::now();
        let mut deadline = ProgressDeadline::new(HEALTH_DEADLINE, HEALTH_HARD_DEADLINE);
        let mut slow_notice = false;
        loop {
            if let Some(child) = self.child.lock().unwrap().as_mut() {
                if let Ok(Some(status)) = child.try_wait() {
                    return Err(format!(
                        "The server exited during startup ({status}).\nSee {}",
                        app_out.display()
                    ));
                }
            }
            if health::probe_identity(&self.config.client_host, port, &expected) {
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
        config::save_last_port(&self.config.data_dir, port);
        progress("Opening OpenSciDesk…".into(), 100);
        Ok(self
            .cli_url(port)
            .unwrap_or_else(|| format!("http://127.0.0.1:{port}/")))
    }

    /// Terminate the managed server: close lifeline, SIGTERM group, 3 s grace,
    /// then SIGKILL.
    fn shutdown(&self) {
        self.shutting_down.store(true, Ordering::SeqCst);
        if let Some(mut child) = self.child.lock().unwrap().take() {
            let status = child.terminate(TERM_GRACE);
            self.logger.log(&format!("server stopped: {status:?}"));
        }
    }
}

fn start_backend(backend: Arc<MacBackend>, busy: Arc<AtomicBool>, proxy: EventLoopProxy<UserEvent>) {
    if busy.swap(true, Ordering::SeqCst) {
        return;
    }
    std::thread::spawn(move || {
        let report = |text: String, pct: u8| {
            let _ = proxy.send_event(UserEvent::Status(text, pct));
        };
        let event = match backend.ensure_running(&report) {
            Ok(url) => UserEvent::Ready(url),
            Err(detail) => UserEvent::Failed {
                title: "OpenSciDesk could not start".into(),
                detail,
                show_wsl: false,
                show_browser: false,
                show_restart_wsl: false,
                wsl_kind: None,
            },
        };
        busy.store(false, Ordering::SeqCst);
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
    // Custom quit item so the managed server is always stopped cleanly.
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
    // Predefined items map to the native responder actions, so the standard
    // shortcuts (Cmd+C/V/X/Z/Shift+Z/A) work inside WKWebView.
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

#[allow(clippy::too_many_arguments)]
fn quit_app(
    window: &Window,
    backend: &Arc<MacBackend>,
    tray: &mut Option<tray_icon::TrayIcon>,
    data_dir: &Path,
    zoom: f64,
    fallback: &SavedWindowState,
    watchdog_stop: &AtomicBool,
    control_flow: &mut ControlFlow,
) {
    backend.begin_shutdown();
    watchdog_stop.store(true, Ordering::SeqCst);
    window.set_visible(false);
    tray.take();
    let state = capture_window_state(window, zoom, fallback);
    let _ = window_state::save(data_dir, &state);
    std::thread::spawn(|| {
        std::thread::sleep(Duration::from_secs(8));
        std::process::exit(0);
    });
    backend.shutdown();
    *control_flow = ControlFlow::Exit;
}

fn capture_window_state(window: &Window, zoom: f64, fallback: &SavedWindowState) -> SavedWindowState {
    let pos = window.outer_position().ok();
    let size = window.inner_size();
    SavedWindowState {
        x: pos.map(|p| p.x).unwrap_or(fallback.x),
        y: pos.map(|p| p.y).unwrap_or(fallback.y),
        w: if size.width > 0 { size.width } else { fallback.w },
        h: if size.height > 0 { size.height } else { fallback.h },
        maximized: window.is_maximized(),
        zoom,
    }
}

fn copy_diagnostics(
    logs_dir: &Path,
    config: &Config,
    app_url: Option<&str>,
    wsl_kind: Option<&str>,
    logger: &Logger,
) {
    let server_version = config::app_version(&config.app_dir);
    let port = app_url
        .and_then(url_policy::split_http_url)
        .map(|p| p.port);
    let info = DiagnosticsInfo {
        logs_dir,
        shell_version: env!("CARGO_PKG_VERSION"),
        server_version: Some(&server_version),
        webview_version: None,
        wsl_kind,
        port,
    };
    match diagnostics::write_diagnostics(&info) {
        Ok(path) => {
            logger.log(&format!("diagnostics written to {}", path.display()));
            gui_common::reveal(&path);
        }
        Err(err) => logger.log(&format!("diagnostics failed: {err}")),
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
        Ok(UnixRole::Secondary) => {
            UnixInstance::notify_existing(&config.data_dir);
            return 0;
        }
        Err(err) => {
            logger.log(&format!("single-instance check failed: {err}"));
            None
        }
    };

    let event_loop: EventLoop<UserEvent> = EventLoopBuilder::with_user_event().build();
    let proxy = event_loop.create_proxy();
    if let Some(instance) = &instance {
        let wake = Mutex::new(proxy.clone());
        if let Err(err) = instance.start_wake_listener(move || {
            if let Ok(p) = wake.lock() {
                let _ = p.send_event(UserEvent::Wake);
            }
        }) {
            logger.log(&err);
        }
    }
    gui_common::forward_menu_events(&proxy);
    gui_common::forward_tray_events(&proxy);

    // Start the backend worker before window/WebView creation.
    let backend = Arc::new(MacBackend::new(config.clone(), logger.clone()));
    let busy = Arc::new(AtomicBool::new(false));
    start_backend(backend.clone(), busy.clone(), proxy.clone());

    let monitors: Vec<MonitorRect> = event_loop
        .available_monitors()
        .map(|m| {
            let pos = m.position();
            let size = m.size();
            MonitorRect {
                x: pos.x,
                y: pos.y,
                w: size.width,
                h: size.height,
            }
        })
        .collect();
    let restored = window_state::load(&config.data_dir)
        .map(|saved| window_state::clamp_to_monitors(&saved, &monitors));
    let mut builder = WindowBuilder::new()
        .with_title("OpenSciDesk")
        .with_min_inner_size(LogicalSize::new(960.0, 640.0))
        .with_visible(false)
        .with_background_color((0xf5, 0xf6, 0xf8, 255));
    if let Some(saved) = &restored {
        builder = builder
            .with_inner_size(PhysicalSize::new(saved.w.max(1), saved.h.max(1)))
            .with_position(PhysicalPosition::new(saved.x, saved.y))
            .with_maximized(saved.maximized);
    } else {
        builder = builder.with_inner_size(LogicalSize::new(1360.0, 880.0));
    }
    let window = match builder.build(&event_loop) {
        Ok(window) => window,
        Err(err) => {
            eprintln!("OpenSciDesk: cannot create window: {err}");
            return 1;
        }
    };
    let bg = gui_common::theme_background(window.theme());
    window.set_background_color(Some(bg));
    if restored.is_none() {
        gui_common::center_window(&window);
    }
    startup_trace::mark("window");

    let locale = Locale::detect();
    let policy = NavPolicy::default();
    let ipc_policy = IpcPolicy::new(IpcPolicyState {
        splash_active: true,
        ..Default::default()
    });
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
    let mut current_zoom = restored.as_ref().map(|s| s.zoom).unwrap_or(1.0);
    if (current_zoom - 1.0).abs() > f64::EPSILON {
        let _ = webview.zoom(current_zoom);
    }

    // 400 ms fallback show timer so early errors are never invisible.
    {
        let fallback_proxy = proxy.clone();
        std::thread::spawn(move || {
            std::thread::sleep(SPLASH_FALLBACK);
            let _ = fallback_proxy.send_event(UserEvent::RevealSplash);
        });
    }

    let logs_dir = config.logs_dir();
    let mut menu: Option<Menu> = None;
    let mut tray: Option<tray_icon::TrayIcon> = None;
    let icon_path = config
        .app_dir
        .parent()
        .map(|contents| contents.join("Resources").join("OpenSciDesk.png"))
        .unwrap_or_default();
    let mut app_url: Option<String> = None;
    let mut splash_state = SplashState::new(locale);
    let mut splash_ready = false;
    let mut splash_shown = false;
    let mut last_wsl_kind: Option<String> = None;
    let mut dirty_since: Option<Instant> = None;
    let mut state_fallback = restored.unwrap_or(SavedWindowState {
        x: 0,
        y: 0,
        w: 1360,
        h: 880,
        maximized: false,
        zoom: current_zoom,
    });
    let watchdog_started = Arc::new(AtomicBool::new(false));
    let watchdog_stop = Arc::new(AtomicBool::new(false));

    event_loop.run(move |event, _target, control_flow| {
        *control_flow = ControlFlow::Wait;
        let _ = (&instance, &menu, &tray);
        if let Some(at) = dirty_since {
            if Instant::now() >= at {
                let state = capture_window_state(&window, current_zoom, &state_fallback);
                let _ = window_state::save(&config.data_dir, &state);
                state_fallback = state;
                dirty_since = None;
            }
        }
        let eval = |js: String| {
            let _ = webview.evaluate_script(&js);
        };
        match event {
            Event::NewEvents(StartCause::Init) => match build_menu() {
                Ok(m) => {
                    m.init_for_nsapp();
                    menu = Some(m);
                    // The menu-bar item must be created once the loop runs.
                    match gui_common::build_tray(&[icon_path.as_path()], "Quit OpenSciDesk") {
                        Ok(icon) => tray = Some(icon),
                        Err(err) => logger.log(&format!("menu-bar item unavailable: {err}")),
                    }
                }
                Err(err) => logger.log(&format!("menu unavailable: {err}")),
            },
            Event::WindowEvent { event, .. } => match event {
                WindowEvent::CloseRequested => window.set_visible(false),
                WindowEvent::Moved(_) | WindowEvent::Resized(_) => {
                    dirty_since = Some(Instant::now() + Duration::from_millis(500));
                    *control_flow = ControlFlow::WaitUntil(Instant::now() + Duration::from_millis(500));
                }
                _ => {}
            },
            Event::Reopen { .. } => gui_common::show_window(&window),
            Event::LoopDestroyed => {
                watchdog_stop.store(true, Ordering::SeqCst);
                backend.shutdown();
                startup_trace::flush(&logger);
            }
            Event::UserEvent(user_event) => match user_event {
                UserEvent::Status(text, pct) => {
                    logger.log(&text);
                    splash_state.set_status(&text, pct);
                    ipc_policy.clear_error();
                    if splash_ready {
                        eval(splash::update_status_script(&text, pct));
                    }
                }
                UserEvent::Ready(url) => {
                    startup_trace::mark("server_ready");
                    policy.set_app_url(&url);
                    ipc_policy.set_app_origin(&url);
                    app_url = Some(url.clone());
                    let _ = webview.load_url(&url);
                    if let Some(parts) = url_policy::split_http_url(&url) {
                        watchdog_stop.store(false, Ordering::SeqCst);
                        let expected =
                            HealthIdentity::expected(config::app_version(&config.app_dir), None);
                        gui_common::start_health_watchdog(
                            &watchdog_started,
                            &parts.host,
                            parts.port,
                            expected,
                            proxy.clone(),
                            watchdog_stop.clone(),
                        );
                    }
                }
                UserEvent::Failed {
                    title,
                    detail,
                    show_wsl,
                    show_browser,
                    show_restart_wsl,
                    wsl_kind,
                } => {
                    logger.log(&format!("{title}: {detail}"));
                    last_wsl_kind = wsl_kind;
                    let show_browser = show_browser || app_url.is_some();
                    splash_state.fail(SplashError {
                        title: title.clone(),
                        detail: detail.clone(),
                        show_wsl,
                        show_browser,
                        show_restart_wsl,
                    });
                    ipc_policy.set_error(true, show_wsl, show_restart_wsl);
                    if splash_ready {
                        eval(splash::show_error_script(
                            &title,
                            &detail,
                            show_wsl,
                            show_browser,
                            show_restart_wsl,
                        ));
                    }
                }
                UserEvent::Ipc(message) => {
                    if message == "splash_ready" {
                        if !splash_ready {
                            splash_ready = true;
                            startup_trace::mark("splash_ready");
                            eval(splash_state.replay_script());
                            if !splash_shown {
                                splash_shown = true;
                                gui_common::show_window(&window);
                            }
                        }
                        return;
                    }
                    if message == "app_ready" {
                        startup_trace::mark("app_ready");
                        startup_trace::flush(&logger);
                        return;
                    }
                    if message == "focus_window" {
                        gui_common::show_window(&window);
                        return;
                    }
                    match SplashAction::parse(&message) {
                        Some(SplashAction::Retry) => {
                            ipc_policy.set_splash(true);
                            ipc_policy.clear_error();
                            watchdog_started.store(false, Ordering::SeqCst);
                            watchdog_stop.store(false, Ordering::SeqCst);
                            splash_ready = false;
                            splash_state = SplashState::new(locale);
                            let _ = webview.load_html(&splash::splash_html(locale));
                            start_backend(backend.clone(), busy.clone(), proxy.clone());
                        }
                        Some(SplashAction::OpenBrowser) => {
                            if let Some(url) = &app_url {
                                let _ = url_policy::open_external(url);
                            }
                        }
                        Some(SplashAction::OpenLogs) => gui_common::reveal(&logs_dir),
                        Some(SplashAction::CopyDiagnostics) => {
                            copy_diagnostics(
                                &logs_dir,
                                &config,
                                app_url.as_deref(),
                                last_wsl_kind.as_deref(),
                                &logger,
                            );
                        }
                        Some(SplashAction::EnableWsl) | Some(SplashAction::RestartWsl) | None => {}
                    }
                }
                UserEvent::RevealSplash => {
                    if !splash_shown {
                        splash_shown = true;
                        gui_common::show_window(&window);
                    }
                }
                UserEvent::PageLoaded(url) => {
                    if url.starts_with("http")
                        && app_url
                            .as_deref()
                            .is_some_and(|app| url.starts_with(app))
                    {
                        startup_trace::mark("app_ready");
                        startup_trace::flush(&logger);
                    }
                }
                UserEvent::ServerLost => {
                    logger.log("server health watchdog: server lost");
                    let title = "OpenSciDesk server stopped";
                    let detail = "The local OpenSciDesk server is no longer responding. Restart it or open the logs for details.";
                    splash_state = SplashState::new(locale);
                    splash_state.fail(SplashError {
                        title: title.into(),
                        detail: detail.into(),
                        show_wsl: false,
                        show_browser: false,
                        show_restart_wsl: false,
                    });
                    ipc_policy.set_error(true, false, false);
                    splash_ready = false;
                    let _ = webview.load_html(&splash::splash_html(locale));
                    splash_shown = true;
                    gui_common::show_window(&window);
                }
                UserEvent::Wake | UserEvent::TrayActivate => gui_common::show_window(&window),
                UserEvent::Navigate(url) => {
                    let _ = webview.load_url(&url);
                }
                UserEvent::Menu(id) => match id.as_ref() {
                    MENU_OPEN => gui_common::show_window(&window),
                    MENU_QUIT => quit_app(
                        &window,
                        &backend,
                        &mut tray,
                        &config.data_dir,
                        current_zoom,
                        &state_fallback,
                        &watchdog_stop,
                        control_flow,
                    ),
                    MENU_RELOAD => match &app_url {
                        Some(_) => gui_common::reload_webview(&webview),
                        None => start_backend(backend.clone(), busy.clone(), proxy.clone()),
                    },
                    MENU_ZOOM_IN => {
                        current_zoom = (current_zoom + 0.1).min(3.0);
                        let _ = webview.zoom(current_zoom);
                        let state = capture_window_state(&window, current_zoom, &state_fallback);
                        let _ = window_state::save(&config.data_dir, &state);
                        state_fallback = state;
                    }
                    MENU_ZOOM_OUT => {
                        current_zoom = (current_zoom - 0.1).max(0.5);
                        let _ = webview.zoom(current_zoom);
                        let state = capture_window_state(&window, current_zoom, &state_fallback);
                        let _ = window_state::save(&config.data_dir, &state);
                        state_fallback = state;
                    }
                    MENU_ZOOM_RESET => {
                        current_zoom = 1.0;
                        let _ = webview.zoom(current_zoom);
                        let state = capture_window_state(&window, current_zoom, &state_fallback);
                        let _ = window_state::save(&config.data_dir, &state);
                        state_fallback = state;
                    }
                    MENU_BROWSER => {
                        if let Some(url) = &app_url {
                            let _ = url_policy::open_external(url);
                        }
                    }
                    MENU_LOGS => gui_common::reveal(&logs_dir),
                    _ => {}
                },
            },
            _ => {}
        }
    })
}
