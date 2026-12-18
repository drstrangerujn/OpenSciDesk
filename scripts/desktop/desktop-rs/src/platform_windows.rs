//! Windows shell: WebView2 window + tray icon that starts the Linux payload
//! inside a dedicated WSL2 distribution.

use crate::config::{self, Config};
use crate::diagnostics::{self, DiagnosticsInfo};
use crate::gui_common::{
    self, NavPolicy, UserEvent, MENU_BROWSER, MENU_LOGS, MENU_OPEN, MENU_QUIT, MENU_RELOAD,
};
use crate::health::HealthIdentity;
use crate::ipc_policy::{IpcPolicy, IpcPolicyState};
use crate::logging::{self, Logger};
use crate::manifest::{self, PackageFacts};
use crate::single_instance::{self, InstanceRole};
use crate::splash::{self, Locale, SplashAction, SplashError, SplashState};
use crate::startup_trace;
use crate::url_policy;
use crate::win_util::wide;
use crate::window_state::{self, MonitorRect, SavedWindowState};
use crate::wsl::{self, BackendError, Progress, WslBackend, WslEnableOutcome};
use serde::Serialize;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tao::dpi::{LogicalSize, PhysicalPosition, PhysicalSize};
use tao::event::{Event, StartCause, WindowEvent};
use tao::event_loop::{ControlFlow, EventLoop, EventLoopBuilder, EventLoopProxy};
use tao::window::{Window, WindowBuilder};
use tray_icon::TrayIcon;
use wry::{PageLoadEvent, WebContext, WebView, WebViewBuilder};

const SMOKE_TIMEOUT: Duration = Duration::from_secs(15);
const SMOKE_PROBE_TIMEOUT: Duration = Duration::from_secs(15);
const HARD_SMOKE_TIMEOUT: Duration = Duration::from_secs(60);
const SPLASH_FALLBACK: Duration = Duration::from_millis(400);

/// Modal Win32 message box (used before/without a WebView).
fn message_box(title: &str, text: &str) {
    use windows_sys::Win32::UI::WindowsAndMessaging::{MessageBoxW, MB_ICONERROR, MB_OK};
    let (title, text) = (wide(title), wide(text));
    unsafe {
        MessageBoxW(std::ptr::null_mut(), text.as_ptr(), title.as_ptr(), MB_OK | MB_ICONERROR);
    }
}

fn webview2_data_dir(config: &Config) -> PathBuf {
    config::env_first(&["LOCALAPPDATA"])
        .map(|local| PathBuf::from(local).join("OpenSciDesk").join("webview2"))
        .unwrap_or_else(|| config.data_dir.join("webview2"))
}

/// Open `url` in an Edge/Chrome app window, or the default browser.
fn open_in_browser_app(url: &str) {
    let mut candidates: Vec<PathBuf> = Vec::new();
    for (var, rel) in [
        ("ProgramFiles(x86)", r"Microsoft\Edge\Application\msedge.exe"),
        ("ProgramFiles", r"Microsoft\Edge\Application\msedge.exe"),
        ("ProgramFiles", r"Google\Chrome\Application\chrome.exe"),
        ("ProgramFiles(x86)", r"Google\Chrome\Application\chrome.exe"),
        ("LOCALAPPDATA", r"Google\Chrome\Application\chrome.exe"),
    ] {
        if let Some(base) = config::env_first(&[var]) {
            candidates.push(PathBuf::from(base).join(rel));
        }
    }
    if let Some(browser) = candidates.into_iter().find(|p| p.is_file()) {
        if std::process::Command::new(browser)
            .arg(format!("--app={url}"))
            .spawn()
            .is_ok()
        {
            return;
        }
    }
    let _ = url_policy::open_external(url);
}

fn icon_rgba(app_dir: &Path) -> (Vec<u8>, u32, u32) {
    let ico = app_dir.join("OpenSciDesk.ico");
    let png = app_dir.join("OpenSciDesk.png");
    gui_common::load_icon_rgba(&[ico.as_path(), png.as_path()])
}

fn build_tray(app_dir: &Path) -> Result<TrayIcon, String> {
    let ico = app_dir.join("OpenSciDesk.ico");
    let png = app_dir.join("OpenSciDesk.png");
    gui_common::build_tray(&[ico.as_path(), png.as_path()], "Quit and Stop Server")
}

fn failure_event(err: BackendError) -> UserEvent {
    let show_wsl = err.kind.is_some_and(|k| k.offers_enable());
    let show_restart_wsl = err.kind.is_some();
    let wsl_kind = err.kind.map(|k| k.as_str().to_string());
    let title = match err.kind {
        Some(wsl::WslProbeKind::WslMissingOrDisabled) => "WSL2 is required",
        Some(wsl::WslProbeKind::VirtualizationDisabled) => "Virtualization is disabled",
        Some(wsl::WslProbeKind::Wsl1Only) => "WSL2 is required",
        _ => "OpenSciDesk could not start",
    };
    UserEvent::Failed {
        title: title.to_string(),
        detail: err.message,
        show_wsl,
        show_browser: false,
        show_restart_wsl,
        wsl_kind,
    }
}

/// Run the backend start sequence on a worker thread.
fn start_backend(
    backend: Option<Arc<WslBackend>>,
    busy: Arc<AtomicBool>,
    proxy: EventLoopProxy<UserEvent>,
) {
    let Some(backend) = backend else {
        return;
    };
    if busy.swap(true, Ordering::SeqCst) {
        return;
    }
    std::thread::spawn(move || {
        let report = |p: Progress| {
            let _ = proxy.send_event(match p {
                Progress::Status(text, pct) => UserEvent::Status(text, pct),
                Progress::Log(line) => UserEvent::Log(line),
            });
        };
        let event = match backend.ensure_running_and_get_url(&report) {
            Ok(url) => UserEvent::Ready(url),
            Err(err) => failure_event(err),
        };
        busy.store(false, Ordering::SeqCst);
        let _ = proxy.send_event(event);
    });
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

#[allow(clippy::too_many_arguments)]
fn quit_app(
    window: &Window,
    backend: &Option<Arc<WslBackend>>,
    tray: &mut Option<TrayIcon>,
    data_dir: &Path,
    zoom: f64,
    fallback: &SavedWindowState,
    control_flow: &mut ControlFlow,
) {
    if let Some(backend) = backend {
        backend.begin_shutdown();
    }
    window.set_visible(false);
    tray.take();
    let state = capture_window_state(window, zoom, fallback);
    let _ = window_state::save(data_dir, &state);
    // Hard-exit watchdog starts before any blocking shutdown work.
    std::thread::spawn(|| {
        std::thread::sleep(Duration::from_secs(8));
        std::process::exit(0);
    });
    if let Some(backend) = backend {
        backend.stop_server();
    }
    *control_flow = ControlFlow::Exit;
}

fn apply_splash_error(
    eval: &dyn Fn(String),
    splash_ready: bool,
    splash_state: &mut SplashState,
    ipc_policy: &IpcPolicy,
    error: SplashError,
) {
    let show_wsl = error.show_wsl;
    let show_browser = error.show_browser;
    let show_restart_wsl = error.show_restart_wsl;
    let title = error.title.clone();
    let detail = error.detail.clone();
    splash_state.fail(error);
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

fn copy_diagnostics(
    logs_dir: &Path,
    shell_version: &str,
    server_version: Option<&str>,
    webview_version: Option<&str>,
    app_url: Option<&str>,
    wsl_kind: Option<&str>,
    logger: &Logger,
) {
    let port = app_url
        .and_then(url_policy::split_http_url)
        .map(|p| p.port);
    let info = DiagnosticsInfo {
        logs_dir,
        shell_version,
        server_version,
        webview_version,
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
    match args.as_slice() {
        [] => run_app(),
        [flag, path] if flag == "--smoke-test" => run_smoke_test(Path::new(path)),
        [flag] if flag == "--version" || flag == "-V" => {
            println!("OpenSciDesk {}", env!("CARGO_PKG_VERSION"));
            0
        }
        _ => {
            message_box(
                "OpenSciDesk",
                "Usage: OpenSciDesk.exe [--smoke-test <absolute-report.json>]",
            );
            2
        }
    }
}

fn run_app() -> i32 {
    let config = match Config::from_env() {
        Ok(config) => config,
        Err(err) => {
            message_box("OpenSciDesk", &err);
            return 1;
        }
    };
    let _ = std::fs::create_dir_all(config.logs_dir());
    logging::rotate_logs(&config.logs_dir());
    let logger = Logger::new(&config.logs_dir(), "desktop.log");
    logger.log(&format!(
        "OpenSciDesk {} starting from {}",
        env!("CARGO_PKG_VERSION"),
        config.app_dir.display()
    ));

    let key = single_instance::build_instance_key(&config.app_dir);
    let guard = match single_instance::acquire(&key) {
        Ok(InstanceRole::Primary(guard)) => Some(guard),
        Ok(InstanceRole::Secondary) => {
            single_instance::notify_existing(&key);
            return 0;
        }
        Err(err) => {
            logger.log(&format!("single-instance check failed: {err}"));
            None
        }
    };

    let facts: Result<PackageFacts, String> = manifest::read_package_facts(&config.app_dir);
    let server_version = facts
        .as_ref()
        .ok()
        .map(|f| f.version.clone())
        .unwrap_or_else(|| config::app_version(&config.app_dir));
    let backend = facts
        .as_ref()
        .ok()
        .map(|f| Arc::new(WslBackend::new(config.clone(), f.clone(), logger.clone())));
    let busy = Arc::new(AtomicBool::new(false));

    let event_loop: EventLoop<UserEvent> = EventLoopBuilder::with_user_event().build();
    let proxy = event_loop.create_proxy();
    if let Some(guard) = &guard {
        let wake_proxy = std::sync::Mutex::new(proxy.clone());
        guard.start_wake_listener(move || {
            if let Ok(p) = wake_proxy.lock() {
                let _ = p.send_event(UserEvent::Wake);
            }
        });
    }
    gui_common::forward_menu_events(&proxy);
    gui_common::forward_tray_events(&proxy);

    // Start the backend worker before window/WebView creation.
    match &facts {
        Ok(_) => start_backend(backend.clone(), busy.clone(), proxy.clone()),
        Err(err) => {
            let _ = proxy.send_event(UserEvent::Failed {
                title: "This installation is incomplete".into(),
                detail: err.clone(),
                show_wsl: false,
                show_browser: false,
                show_restart_wsl: false,
                wsl_kind: None,
            });
        }
    }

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

    let (rgba, w, h) = icon_rgba(&config.app_dir);
    let mut builder = WindowBuilder::new()
        .with_title("OpenSciDesk")
        .with_min_inner_size(LogicalSize::new(880.0, 620.0))
        .with_window_icon(tao::window::Icon::from_rgba(rgba, w, h).ok())
        .with_visible(false)
        .with_background_color((0xf5, 0xf6, 0xf8, 255));
    if let Some(saved) = &restored {
        builder = builder
            .with_inner_size(PhysicalSize::new(saved.w.max(1), saved.h.max(1)))
            .with_position(PhysicalPosition::new(saved.x, saved.y))
            .with_maximized(saved.maximized);
    } else {
        builder = builder.with_inner_size(LogicalSize::new(1320.0, 860.0));
    }
    let window = match builder.build(&event_loop) {
        Ok(window) => window,
        Err(err) => {
            message_box("OpenSciDesk", &format!("Cannot create window: {err}"));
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
    let wv2_dir = webview2_data_dir(&config);
    let _ = std::fs::create_dir_all(&wv2_dir);
    let mut web_context = WebContext::new(Some(wv2_dir));
    let page_proxy = proxy.clone();
    let webview_version = wry::webview_version().ok();
    let webview: Option<WebView> = match wry::webview_version() {
        Ok(version) => {
            logger.log(&format!("WebView2 runtime {version}"));
            let builder = WebViewBuilder::with_web_context(&mut web_context)
                .with_html(splash::splash_html(locale))
                .with_background_color(bg)
                .with_devtools(cfg!(debug_assertions))
                .with_on_page_load_handler(move |event, url| {
                    if matches!(event, PageLoadEvent::Finished) {
                        let _ = page_proxy.send_event(UserEvent::PageLoaded(url));
                    }
                });
            match gui_common::with_policy_handlers(builder, &policy, &ipc_policy, &proxy)
                .build(&window)
            {
                Ok(webview) => Some(webview),
                Err(err) => {
                    logger.log(&format!("WebView2 initialisation failed: {err}"));
                    None
                }
            }
        }
        Err(err) => {
            logger.log(&format!("WebView2 runtime unavailable: {err}"));
            None
        }
    };
    let browser_fallback = webview.is_none();
    if browser_fallback {
        gui_common::show_window(&window);
    } else {
        let fallback_proxy = proxy.clone();
        std::thread::spawn(move || {
            std::thread::sleep(SPLASH_FALLBACK);
            let _ = fallback_proxy.send_event(UserEvent::RevealSplash);
        });
    }
    let current_zoom = restored.as_ref().map(|s| s.zoom).unwrap_or(1.0);
    if let Some(webview) = &webview {
        if (current_zoom - 1.0).abs() > f64::EPSILON {
            let _ = webview.zoom(current_zoom);
        }
    }

    let logs_dir = config.logs_dir();
    let mut tray: Option<TrayIcon> = None;
    let mut app_url: Option<String> = None;
    let mut splash_state = SplashState::new(locale);
    let mut splash_ready = false;
    let mut splash_shown = false;
    let mut last_wsl_kind: Option<String> = None;
    let mut dirty_since: Option<Instant> = None;
    let mut state_fallback = restored.unwrap_or(SavedWindowState {
        x: 0,
        y: 0,
        w: 1320,
        h: 860,
        maximized: false,
        zoom: current_zoom,
    });
    let watchdog_started = Arc::new(AtomicBool::new(false));
    let watchdog_stop = Arc::new(AtomicBool::new(false));

    event_loop.run(move |event, _target, control_flow| {
        *control_flow = ControlFlow::Wait;
        // Keep these alive for the lifetime of the loop.
        let _ = (&guard, &web_context);
        if let Some(at) = dirty_since {
            if Instant::now() >= at {
                let state = capture_window_state(&window, current_zoom, &state_fallback);
                let _ = window_state::save(&config.data_dir, &state);
                state_fallback = state;
                dirty_since = None;
            }
        }

        let eval = |js: String| {
            if let Some(webview) = &webview {
                let _ = webview.evaluate_script(&js);
            }
        };
        match event {
            Event::NewEvents(StartCause::Init) => match build_tray(&config.app_dir) {
                Ok(icon) => tray = Some(icon),
                Err(err) => logger.log(&format!("tray icon unavailable: {err}")),
            },
            Event::WindowEvent { event, .. } => match event {
                WindowEvent::CloseRequested => {
                    if tray.is_some() && !browser_fallback {
                        window.set_visible(false);
                    } else {
                        quit_app(
                            &window,
                            &backend,
                            &mut tray,
                            &config.data_dir,
                            current_zoom,
                            &state_fallback,
                            control_flow,
                        );
                    }
                }
                WindowEvent::Moved(_) | WindowEvent::Resized(_) => {
                    dirty_since = Some(Instant::now() + Duration::from_millis(500));
                    *control_flow =
                        ControlFlow::WaitUntil(Instant::now() + Duration::from_millis(500));
                }
                _ => {}
            },
            Event::LoopDestroyed => {
                if let Some(backend) = &backend {
                    backend.begin_shutdown();
                }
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
                UserEvent::Log(line) => {
                    logger.log(&line);
                    splash_state.push_log(&line);
                    if splash_ready {
                        eval(splash::append_log_script(&line));
                    }
                }
                UserEvent::Ready(url) => {
                    startup_trace::mark("server_ready");
                    policy.set_app_url(&url);
                    ipc_policy.set_app_origin(&url);
                    app_url = Some(url.clone());
                    match &webview {
                        Some(webview) => {
                            let _ = webview.load_url(&url);
                        }
                        None => open_in_browser_app(&url),
                    }
                    if let Some(parts) = url_policy::split_http_url(&url) {
                        watchdog_stop.store(false, Ordering::SeqCst);
                        let expected = HealthIdentity::expected(server_version.clone(), None);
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
                    if browser_fallback {
                        std::thread::spawn(move || message_box(&title, &detail));
                    } else {
                        let show_browser = show_browser || app_url.is_some();
                        apply_splash_error(
                            &eval,
                            splash_ready,
                            &mut splash_state,
                            &ipc_policy,
                            SplashError {
                                title,
                                detail,
                                show_wsl,
                                show_browser,
                                show_restart_wsl,
                            },
                        );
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
                            if let Some(webview) = &webview {
                                let _ = webview.load_html(&splash::splash_html(locale));
                            }
                            start_backend(backend.clone(), busy.clone(), proxy.clone());
                        }
                        Some(SplashAction::EnableWsl) => {
                            eval(splash::update_status_script(
                                "Waiting for administrator approval…",
                                10,
                            ));
                            let proxy = proxy.clone();
                            std::thread::spawn(move || {
                                let _ = proxy.send_event(UserEvent::EnableWslDone(
                                    wsl::enable_wsl2_elevated(),
                                ));
                            });
                        }
                        Some(SplashAction::RestartWsl) => {
                            eval(splash::update_status_script("Restarting WSL…", 10));
                            let proxy = proxy.clone();
                            let backend = backend.clone();
                            std::thread::spawn(move || {
                                let result = match backend {
                                    Some(backend) => backend.restart_wsl(),
                                    None => Err("WSL backend is unavailable.".into()),
                                };
                                let _ = proxy.send_event(UserEvent::RestartWslDone(result));
                            });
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
                                env!("CARGO_PKG_VERSION"),
                                Some(&server_version),
                                webview_version.as_deref(),
                                app_url.as_deref(),
                                last_wsl_kind.as_deref(),
                                &logger,
                            );
                        }
                        None => {}
                    }
                }
                UserEvent::EnableWslDone(result) => {
                    ipc_policy.set_wsl_busy(false);
                    match result {
                        Ok(WslEnableOutcome::Success) => {
                            eval(splash::update_status_script("WSL2 enabled. Retrying…", 5));
                            start_backend(backend.clone(), busy.clone(), proxy.clone());
                        }
                        Ok(WslEnableOutcome::RebootRequired) => {
                            apply_splash_error(
                                &eval,
                                splash_ready,
                                &mut splash_state,
                                &ipc_policy,
                                SplashError {
                                    title: "Restart Windows to finish enabling WSL2".into(),
                                    detail: "WSL2 was enabled. Restart your PC, then open OpenSciDesk again.".into(),
                                    show_wsl: false,
                                    show_browser: false,
                                    show_restart_wsl: false,
                                },
                            );
                        }
                        Err(err) => {
                            apply_splash_error(
                                &eval,
                                splash_ready,
                                &mut splash_state,
                                &ipc_policy,
                                SplashError {
                                    title: "Enabling WSL2 failed".into(),
                                    detail: err,
                                    show_wsl: true,
                                    show_browser: false,
                                    show_restart_wsl: true,
                                },
                            );
                        }
                    }
                }
                UserEvent::RestartWslDone(result) => {
                    ipc_policy.set_wsl_busy(false);
                    match result {
                        Ok(()) => {
                            eval(splash::update_status_script("WSL restarted. Retrying…", 5));
                            start_backend(backend.clone(), busy.clone(), proxy.clone());
                        }
                        Err(err) => {
                            apply_splash_error(
                                &eval,
                                splash_ready,
                                &mut splash_state,
                                &ipc_policy,
                                SplashError {
                                    title: "Restarting WSL failed".into(),
                                    detail: err,
                                    show_wsl: false,
                                    show_browser: false,
                                    show_restart_wsl: true,
                                },
                            );
                        }
                    }
                }
                UserEvent::RevealSplash => {
                    if !splash_shown && !browser_fallback {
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
                    if let Some(webview) = &webview {
                        let _ = webview.load_html(&splash::splash_html(locale));
                    }
                    splash_shown = true;
                    gui_common::show_window(&window);
                }
                UserEvent::Wake | UserEvent::TrayActivate => {
                    if browser_fallback {
                        if let Some(url) = &app_url {
                            open_in_browser_app(url);
                        }
                    } else {
                        gui_common::show_window(&window);
                    }
                }
                UserEvent::Navigate(url) => {
                    if let Some(webview) = &webview {
                        let _ = webview.load_url(&url);
                    }
                }
                UserEvent::Menu(id) => match id.as_ref() {
                    MENU_OPEN => {
                        if browser_fallback {
                            if let Some(url) = &app_url {
                                open_in_browser_app(url);
                            }
                        } else {
                            gui_common::show_window(&window);
                        }
                    }
                    MENU_RELOAD => match (&webview, &app_url) {
                        (Some(webview), Some(_)) => gui_common::reload_webview(webview),
                        _ => start_backend(backend.clone(), busy.clone(), proxy.clone()),
                    },
                    MENU_BROWSER => {
                        if let Some(url) = &app_url {
                            let _ = url_policy::open_external(url);
                        }
                    }
                    MENU_LOGS => gui_common::reveal(&logs_dir),
                    MENU_QUIT => quit_app(
                        &window,
                        &backend,
                        &mut tray,
                        &config.data_dir,
                        current_zoom,
                        &state_fallback,
                        control_flow,
                    ),
                    _ => {}
                },
                UserEvent::SmokeIpc(_) | UserEvent::SmokeTimeout => {}
            },
            _ => {}
        }
    })
}

#[derive(Serialize)]
struct SmokeReport {
    ok: bool,
    version: Option<String>,
    webview2_version: Option<String>,
    wsl_state: String,
    errors: Vec<String>,
}

fn write_report(path: &Path, report: &SmokeReport) -> bool {
    if let Some(parent) = path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    match serde_json::to_string_pretty(report) {
        Ok(json) => std::fs::write(path, json + "\n").is_ok(),
        Err(_) => false,
    }
}

fn record_stage(
    stage: &Arc<Mutex<String>>,
    trace: &Arc<Mutex<Vec<String>>>,
    log_path: &Path,
    start: Instant,
    name: &str,
) {
    if let Ok(mut guard) = stage.lock() {
        guard.clear();
        guard.push_str(name);
    }
    let line = format!("{:.3}s {name}", start.elapsed().as_secs_f64());
    if let Ok(mut lines) = trace.lock() {
        lines.push(line);
        let body = lines.join("\n") + "\n";
        let _ = std::fs::write(log_path, body);
    }
}

fn get_stage(stage: &Arc<Mutex<String>>) -> String {
    stage
        .lock()
        .map(|g| g.clone())
        .unwrap_or_else(|_| "unknown".to_string())
}

fn run_smoke_test(report_path: &Path) -> i32 {
    if !report_path.is_absolute() {
        eprintln!("--smoke-test requires an absolute report path");
        return 2;
    }
    let start = Instant::now();
    let log_path = Arc::new(report_path.with_extension("log"));
    if let Some(parent) = log_path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let _ = std::fs::write(&*log_path, "");
    let stage = Arc::new(Mutex::new("init".to_string()));
    let trace = Arc::new(Mutex::new(Vec::<String>::new()));
    let done = Arc::new(AtomicBool::new(false));
    let smoke_wv2_dir =
        std::env::temp_dir().join(format!("openscidesk-smoke-wv2-{}", std::process::id()));

    record_stage(&stage, &trace, &log_path, start, "init");

    let wd_stage = stage.clone();
    let wd_trace = trace.clone();
    let wd_log_path = log_path.clone();
    let wd_done = done.clone();
    let wd_report_path = report_path.to_path_buf();
    let wd_wv2_dir = smoke_wv2_dir.clone();
    std::thread::spawn(move || {
        std::thread::sleep(HARD_SMOKE_TIMEOUT);
        if !wd_done.load(Ordering::SeqCst) {
            let current_stage = get_stage(&wd_stage);
            record_stage(
                &wd_stage,
                &wd_trace,
                &wd_log_path,
                start,
                &format!("watchdog_timeout:{current_stage}"),
            );
            let rep = SmokeReport {
                ok: false,
                version: None,
                webview2_version: wry::webview_version().ok(),
                wsl_state: "watchdog".to_string(),
                errors: vec![format!(
                    "smoke watchdog timed out after 60s at stage={current_stage}"
                )],
            };
            let _ = write_report(&wd_report_path, &rep);
            let _ = std::fs::remove_dir_all(&wd_wv2_dir);
            std::process::exit(1);
        }
    });

    let mut errors: Vec<String> = Vec::new();
    let mut version = None;
    let config = match Config::from_env() {
        Ok(config) => {
            record_stage(&stage, &trace, &log_path, start, "config_ok");
            Some(config)
        }
        Err(err) => {
            record_stage(&stage, &trace, &log_path, start, "config_err");
            errors.push(err);
            None
        }
    };
    if let Some(config) = &config {
        match manifest::read_package_facts(&config.app_dir) {
            Ok(facts) => version = Some(facts.version),
            Err(err) => errors.push(format!("package: {err}")),
        }
    }

    let distro = config::env_first(&["OPENSCIDESK_WSL_DISTRO"]).unwrap_or_else(|| wsl::DEDICATED_DISTRO.into());
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        let _ = tx.send(wsl::probe_wsl(&distro));
    });
    let wsl_state = match rx.recv_timeout(SMOKE_PROBE_TIMEOUT) {
        Ok(probe) => probe.kind.as_str().to_string(),
        Err(_) => "timeout".to_string(),
    };
    record_stage(&stage, &trace, &log_path, start, &format!("wsl_probe_done:{wsl_state}"));

    let webview2_version = match wry::webview_version() {
        Ok(v) => {
            record_stage(&stage, &trace, &log_path, start, &format!("webview_version:{v}"));
            Some(v)
        }
        Err(err) => {
            record_stage(&stage, &trace, &log_path, start, "webview_version:missing");
            errors.push(format!("WebView2 runtime unavailable: {err}"));
            None
        }
    };

    let mut report = SmokeReport { ok: false, version, webview2_version, wsl_state, errors };
    if report.webview2_version.is_none() {
        done.store(true, Ordering::SeqCst);
        let _ = write_report(report_path, &report);
        return 1;
    }

    let event_loop: EventLoop<UserEvent> = EventLoopBuilder::with_user_event().build();
    let proxy = event_loop.create_proxy();
    let window = match WindowBuilder::new()
        .with_title("OpenSciDesk smoke test")
        .with_inner_size(LogicalSize::new(320.0, 240.0))
        .with_visible(true)
        .build(&event_loop)
    {
        Ok(window) => {
            record_stage(&stage, &trace, &log_path, start, "window_built");
            window
        }
        Err(err) => {
            record_stage(&stage, &trace, &log_path, start, "window_build_err");
            report.errors.push(format!("window: {err}"));
            done.store(true, Ordering::SeqCst);
            let _ = write_report(report_path, &report);
            return 1;
        }
    };
    let _ = std::fs::create_dir_all(&smoke_wv2_dir);
    let mut web_context = WebContext::new(Some(smoke_wv2_dir.clone()));

    let report_path = report_path.to_path_buf();
    let mut report = Some(report);
    let mut window: Option<Window> = Some(window);
    let mut webview: Option<WebView> = None;
    let mut started = false;
    event_loop.run(move |event, _target, control_flow| {
        *control_flow = ControlFlow::Wait;
        match event {
            Event::NewEvents(StartCause::Init) if !started => {
                started = true;
                record_stage(&stage, &trace, &log_path, start, "init_start");
                let html = "<!doctype html><meta charset=utf-8><title>smoke</title><script>if(window.ipc){window.ipc.postMessage(\"smoke_ok\");}else if(window.chrome&&window.chrome.webview){window.chrome.webview.postMessage(\"smoke_ok\");}</script>";
                let ipc_proxy = proxy.clone();
                let ipc_stage = stage.clone();
                let ipc_trace = trace.clone();
                let ipc_log_path = log_path.clone();
                let page_stage = stage.clone();
                let page_trace = trace.clone();
                let page_log_path = log_path.clone();
                let built = window
                    .as_ref()
                    .ok_or_else(|| "missing smoke window".to_string())
                    .and_then(|win| {
                        WebViewBuilder::with_web_context(&mut web_context)
                            .with_html(html)
                            .with_ipc_handler(move |req| {
                                let body = req.body().clone();
                                let body_len = body.len();
                                let send_res = ipc_proxy.send_event(UserEvent::SmokeIpc(body));
                                let status = if send_res.is_ok() { "ipc_send_ok" } else { "ipc_send_err" };
                                record_stage(
                                    &ipc_stage,
                                    &ipc_trace,
                                    &ipc_log_path,
                                    start,
                                    &format!("ipc_raw:{body_len}:{status}"),
                                );
                            })
                            .with_on_page_load_handler(move |load_event, _url| {
                                let next = match load_event {
                                    PageLoadEvent::Started => "page_load_started",
                                    PageLoadEvent::Finished => "page_load_finished",
                                };
                                record_stage(&page_stage, &page_trace, &page_log_path, start, next);
                            })
                            .build(win)
                            .map_err(|err| format!("WebView2 initialisation failed: {err}"))
                    });
                match built {
                    Ok(wv) => {
                        record_stage(&stage, &trace, &log_path, start, "webview_build_ok");
                        webview = Some(wv);
                        let timeout_proxy = proxy.clone();
                        let to_stage = stage.clone();
                        let to_trace = trace.clone();
                        let to_log_path = log_path.clone();
                        std::thread::spawn(move || {
                            std::thread::sleep(SMOKE_TIMEOUT);
                            record_stage(&to_stage, &to_trace, &to_log_path, start, "timeout_sending");
                            let res = timeout_proxy.send_event(UserEvent::SmokeTimeout);
                            let label = if res.is_ok() { "timeout_send_ok" } else { "timeout_send_err" };
                            record_stage(&to_stage, &to_trace, &to_log_path, start, label);
                        });
                    }
                    Err(err) => {
                        record_stage(&stage, &trace, &log_path, start, "webview_build_err");
                        drop(window.take());
                        let _ = std::fs::remove_dir_all(&smoke_wv2_dir);
                        done.store(true, Ordering::SeqCst);
                        if let Some(mut rep) = report.take() {
                            rep.errors.push(err);
                            rep.ok = false;
                            let _ = write_report(&report_path, &rep);
                        }
                        *control_flow = ControlFlow::ExitWithCode(1);
                        std::process::exit(1);
                    }
                }
            }
            _ => {
                if let Event::UserEvent(ref ev) = event {
                    let variant = match ev {
                        UserEvent::SmokeIpc(_) => "SmokeIpc",
                        UserEvent::SmokeTimeout => "SmokeTimeout",
                        UserEvent::Wake => "Wake",
                        UserEvent::Status(_, _) => "Status",
                        UserEvent::Log(_) => "Log",
                        UserEvent::Ready(_) => "Ready",
                        UserEvent::Failed { .. } => "Failed",
                        UserEvent::Menu(_) => "Menu",
                        UserEvent::TrayActivate => "TrayActivate",
                        UserEvent::Ipc(_) => "Ipc",
                        UserEvent::Navigate(_) => "Navigate",
                        UserEvent::EnableWslDone(_) => "EnableWslDone",
                        UserEvent::RestartWslDone(_) => "RestartWslDone",
                        UserEvent::RevealSplash => "RevealSplash",
                        UserEvent::PageLoaded(_) => "PageLoaded",
                        UserEvent::ServerLost => "ServerLost",
                    };
                    record_stage(
                        &stage,
                        &trace,
                        &log_path,
                        start,
                        &format!("user_event:{variant}"),
                    );
                }
                let finished = match event {
                    Event::UserEvent(UserEvent::SmokeIpc(message)) if message == "smoke_ok" => Some(true),
                    Event::UserEvent(UserEvent::SmokeTimeout) => Some(false),
                    _ => None,
                };
                if let Some(ipc_ok) = finished {
                    if let Some(mut rep) = report.take() {
                        if !ipc_ok {
                            let last_stage = get_stage(&stage);
                            rep.errors.push(format!(
                                "WebView2 IPC round-trip timed out after 15s (last stage={last_stage})"
                            ));
                        }
                        rep.ok = ipc_ok && rep.errors.is_empty();
                        let written = write_report(&report_path, &rep);
                        let code = if rep.ok && written { 0 } else { 1 };
                        done.store(true, Ordering::SeqCst);
                        record_stage(
                            &stage,
                            &trace,
                            &log_path,
                            start,
                            &format!("report_written:ok={}:code={code}", rep.ok),
                        );
                        std::thread::spawn(move || {
                            std::thread::sleep(Duration::from_secs(3));
                            std::process::exit(code);
                        });
                        record_stage(&stage, &trace, &log_path, start, "dropping_webview");
                        drop(webview.take());
                        drop(window.take());
                        let _ = std::fs::remove_dir_all(&smoke_wv2_dir);
                        record_stage(&stage, &trace, &log_path, start, "exiting");
                        *control_flow = ControlFlow::ExitWithCode(code);
                        std::process::exit(code);
                    }
                }
            }
        }
    })
}
