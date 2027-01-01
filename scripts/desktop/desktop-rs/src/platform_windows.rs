//! Windows shell: WebView2 window + tray icon that starts the Linux payload
//! inside a dedicated WSL2 distribution.

use crate::config::{self, Config};
use crate::gui_common::{self, GuiHost, NavPolicy, ShellContext, UserEvent};
use crate::ipc_policy::{IpcPolicy, IpcPolicyState};
use crate::launch;
use crate::logging::{self, Logger};
use crate::manifest::{self, PackageFacts};
use crate::shell_state::{ShellFailure, ShellOptions, ShellState};
use crate::single_instance::{self, InstanceRole, NotifyOutcome};
use crate::splash::{self, Locale};
use crate::url_policy;
use crate::win_util::wide;
use crate::window_state::SavedWindowState;
use crate::wsl::{self, BackendError, Progress, WslBackend};
use serde::Serialize;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tao::dpi::LogicalSize;
use tao::event::{Event, StartCause};
use tao::event_loop::{ControlFlow, EventLoop, EventLoopBuilder, EventLoopProxy};
use tao::window::{Window, WindowBuilder};
use tray_icon::TrayIcon;
use wry::{PageLoadEvent, WebContext, WebView, WebViewBuilder};

const SMOKE_TIMEOUT: Duration = Duration::from_secs(15);
const SMOKE_PROBE_TIMEOUT: Duration = Duration::from_secs(15);
const HARD_SMOKE_TIMEOUT: Duration = Duration::from_secs(60);

/// Modal Win32 message box (used before/without a WebView).
fn message_box(title: &str, text: &str) {
    use windows_sys::Win32::UI::WindowsAndMessaging::{MessageBoxW, MB_ICONERROR, MB_OK};
    let (title, text) = (wide(title), wide(text));
    unsafe {
        MessageBoxW(
            std::ptr::null_mut(),
            text.as_ptr(),
            title.as_ptr(),
            MB_OK | MB_ICONERROR,
        );
    }
}

fn webview2_data_dir(config: &Config) -> PathBuf {
    config::env_first(&["LOCALAPPDATA"])
        .map(|local| PathBuf::from(local).join("OpenSciDesk").join("webview2"))
        .unwrap_or_else(|| config.data_dir.join("webview2"))
}

/// Open a local 0600 redirect file in an Edge/Chrome app window, or via the
/// default handler. Never puts a launch token into browser argv.
fn open_in_browser_app(redirect_path: &Path, run_dir: &Path) {
    let Ok(canon) = url_policy::validate_local_redirect(redirect_path, run_dir) else {
        return;
    };
    let clean = config::strip_verbatim_prefix(&canon);
    let file_url = format!(
        "file:///{}",
        clean
            .to_string_lossy()
            .replace('\\', "/")
            .trim_start_matches('/')
    );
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
            .arg(format!("--app={file_url}"))
            .spawn()
            .is_ok()
        {
            return;
        }
    }
    let _ = url_policy::open_local_redirect(&canon, run_dir);
}

fn failure_payload(err: BackendError) -> ShellFailure {
    let show_wsl = err.kind.is_some_and(|k| k.offers_enable());
    let show_restart_wsl = err.kind.is_some();
    let wsl_kind = err.kind.map(|k| k.as_str().to_string());
    let title = match err.kind {
        Some(wsl::WslProbeKind::WslMissingOrDisabled) => "WSL2 is required",
        Some(wsl::WslProbeKind::VirtualizationDisabled) => "Virtualization is disabled",
        Some(wsl::WslProbeKind::Wsl1Only) => "WSL2 is required",
        _ => "OpenSciDesk could not start",
    };
    ShellFailure {
        title: title.to_string(),
        detail: err.message,
        show_wsl,
        show_browser: false,
        show_restart_wsl,
        show_migrate: err.show_migrate,
        wsl_kind,
    }
}

fn spawn_wsl_backend(
    backend: Option<Arc<WslBackend>>,
    generation: u64,
    proxy: EventLoopProxy<UserEvent>,
) {
    let Some(backend) = backend else {
        return;
    };
    std::thread::spawn(move || {
        let report = |p: Progress| {
            let _ = proxy.send_event(match p {
                Progress::Status(text, pct) => UserEvent::Status(generation, text, pct),
                Progress::Log(line) => UserEvent::Log(generation, line),
            });
        };
        let event = match backend.ensure_running_and_get_url(&report) {
            Ok(url) => UserEvent::Ready(generation, url),
            Err(err) => UserEvent::Failed(generation, failure_payload(err)),
        };
        let _ = proxy.send_event(event);
    });
}

struct WindowsHost {
    backend: Option<Arc<WslBackend>>,
    run_dir: PathBuf,
    data_dir: PathBuf,
    icon_rgba: (Vec<u8>, u32, u32),
    logger: Logger,
}

impl GuiHost for WindowsHost {
    fn on_init(&mut self) -> Option<TrayIcon> {
        let (rgba, w, h) = self.icon_rgba.clone();
        match gui_common::build_tray_from_rgba(rgba, w, h, "Quit and Stop Server") {
            Ok(icon) => Some(icon),
            Err(err) => {
                self.logger.log(&format!("tray icon unavailable: {err}"));
                None
            }
        }
    }

    fn on_start_backend(&mut self, generation: u64, proxy: EventLoopProxy<UserEvent>) {
        spawn_wsl_backend(self.backend.clone(), generation, proxy);
    }

    fn on_shutdown(&mut self) {
        if let Some(backend) = &self.backend {
            backend.stop_server();
        }
    }

    fn child_alive_probe(&self) -> Option<gui_common::ChildAliveProbe> {
        let backend = self.backend.clone()?;
        Some(Arc::new(move || backend.is_child_alive()))
    }

    fn current_boot_id(&self) -> Option<String> {
        self.backend.as_ref().and_then(|b| b.current_boot_id())
    }

    fn on_mint_and_load(&mut self, proxy: EventLoopProxy<UserEvent>) {
        let Some(backend) = self.backend.clone() else {
            return;
        };
        let logger = self.logger.clone();
        std::thread::spawn(move || match backend.mint_launch_url() {
            Ok(url) => {
                let _ = proxy.send_event(UserEvent::LoadMinted(url));
            }
            Err(err) => logger.log(&format!("relogin mint failed: {err}")),
        });
    }

    fn on_mint_and_open_browser(&mut self) {
        let Some(backend) = self.backend.clone() else {
            return;
        };
        let run_dir = self.run_dir.clone();
        let logger = self.logger.clone();
        std::thread::spawn(move || match backend.mint_launch_url() {
            Ok(url) => match launch::write_redirect(&run_dir, &url) {
                Ok(path) => open_in_browser_app(&path, &run_dir),
                Err(err) => logger.log(&format!("write_redirect failed: {err}")),
            },
            Err(err) => logger.log(&format!("mint for browser failed: {err}")),
        });
    }

    fn on_start_migration(&mut self, proxy: EventLoopProxy<UserEvent>) {
        let _ = proxy.send_event(UserEvent::Ipc("retry".into()));
    }

    fn on_skip_migration(&mut self, proxy: EventLoopProxy<UserEvent>) {
        let data_dir = self.data_dir.clone();
        let logger = self.logger.clone();
        std::thread::spawn(move || {
            if let Err(err) = config::mark_migration_skipped(&data_dir) {
                logger.log(&format!("cannot write migration.json: {err}"));
            }
            let _ = proxy.send_event(UserEvent::Ipc("retry".into()));
        });
    }

    fn on_enable_wsl(&mut self, proxy: EventLoopProxy<UserEvent>) {
        std::thread::spawn(move || {
            let _ = proxy.send_event(UserEvent::EnableWslDone(wsl::enable_wsl2_elevated()));
        });
    }

    fn on_restart_wsl(&mut self, proxy: EventLoopProxy<UserEvent>) {
        let backend = self.backend.clone();
        std::thread::spawn(move || {
            let result = match backend {
                Some(backend) => backend.restart_wsl(),
                None => Err("WSL backend is unavailable.".into()),
            };
            let _ = proxy.send_event(UserEvent::RestartWslDone(result));
        });
    }

    fn on_message_box(&mut self, title: &str, detail: &str) {
        let title = title.to_string();
        let detail = detail.to_string();
        std::thread::spawn(move || message_box(&title, &detail));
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
        Ok(InstanceRole::Secondary) => match single_instance::notify_existing(&key) {
            NotifyOutcome::Quitting => {
                match single_instance::acquire_after_quitting(&key, Duration::from_secs(16)) {
                    Ok(InstanceRole::Primary(guard)) => Some(guard),
                    Ok(InstanceRole::Secondary) => return 0,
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
    let quitting = guard.as_ref().map(|g| g.quitting_flag());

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

    let event_loop: EventLoop<UserEvent> = EventLoopBuilder::with_user_event().build();
    let proxy = event_loop.create_proxy();
    if let Some(guard) = &guard {
        let wake_proxy = Mutex::new(proxy.clone());
        guard.start_wake_listener(move || {
            let p = config::lock_unpoisoned(&wake_proxy);
            let _ = p.send_event(UserEvent::Wake);
        });
    }
    gui_common::forward_menu_events(&proxy);
    gui_common::forward_tray_events(&proxy);

    let locale = Locale::detect();
    let policy = NavPolicy::default();
    let ipc_policy = IpcPolicy::new(IpcPolicyState {
        splash_active: true,
        ..Default::default()
    });
    let mut shell = ShellState::new(
        ShellOptions {
            locale,
            browser_fallback: false,
            has_tray: true,
            has_backend: backend.is_some(),
            offers_restart_wsl_on_loss: true,
            initial_zoom: 1.0,
            initial_state: SavedWindowState::default(),
        },
        ipc_policy.clone(),
    );
    // Start backend worker in parallel with window/WebView2 initialization.
    match &facts {
        Ok(_) => {
            if let Some(generation) = shell.claim_initial_backend() {
                spawn_wsl_backend(backend.clone(), generation, proxy.clone());
            }
        }
        Err(err) => {
            let _ = proxy.send_event(UserEvent::Failed(
                0,
                ShellFailure {
                    title: "This installation is incomplete".into(),
                    detail: err.clone(),
                    show_wsl: false,
                    show_browser: false,
                    show_restart_wsl: false,
                    show_migrate: false,
                    wsl_kind: None,
                },
            ));
        }
    }

    // Decode icon once and share between window icon and tray icon.
    let ico = config.app_dir.join("OpenSciDesk.ico");
    let png = config.app_dir.join("OpenSciDesk.png");
    let icon_rgba = gui_common::load_icon_rgba(&[ico.as_path(), png.as_path()]);
    let window_icon = tao::window::Icon::from_rgba(icon_rgba.0.clone(), icon_rgba.1, icon_rgba.2).ok();

    let (window, restored, bg) = match gui_common::create_main_window(
        &event_loop,
        &config.data_dir,
        (880.0, 620.0),
        (1320.0, 860.0),
        window_icon,
    ) {
        Ok(tuple) => tuple,
        Err(err) => {
            message_box("OpenSciDesk", &format!("Cannot create window: {err}"));
            return 1;
        }
    };

    let wv2_dir = webview2_data_dir(&config);
    let _ = std::fs::create_dir_all(&wv2_dir);
    let mut web_context = WebContext::new(Some(wv2_dir));
    let page_proxy = proxy.clone();
    let wv2_result = wry::webview_version();
    let webview_version = wv2_result.as_ref().ok().cloned();
    let webview: Option<WebView> = match wv2_result {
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
        gui_common::spawn_splash_fallback(proxy.clone());
    }
    let current_zoom = restored.as_ref().map(|s| s.zoom).unwrap_or(1.0);
    if let Some(webview) = &webview {
        if (current_zoom - 1.0).abs() > f64::EPSILON {
            let _ = webview.zoom(current_zoom);
        }
    }

    let initial_state = restored.unwrap_or(SavedWindowState {
        x: 0,
        y: 0,
        w: 1320,
        h: 860,
        maximized: false,
        zoom: current_zoom,
    });
    shell.set_window_init(browser_fallback, current_zoom, initial_state);

    let run_dir = config.v1_dir().join("run");
    launch::cleanup_old_redirects(&run_dir, Duration::from_secs(60));
    let host = WindowsHost {
        backend,
        run_dir,
        data_dir: config.data_dir.clone(),
        icon_rgba,
        logger: logger.clone(),
    };
    let ctx = ShellContext {
        config,
        server_version,
        webview_version,
        logger,
        policy,
        proxy,
        quitting,
    };
    gui_common::run_gui_shell(
        event_loop,
        window,
        webview,
        shell,
        ctx,
        host,
        (guard, web_context),
    )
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
    match serde_json::to_string_pretty(report) {
        Ok(mut json) => {
            json.push('\n');
            config::write_file_atomic(path, json.as_bytes()).is_ok()
        }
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
    {
        let mut guard = config::lock_unpoisoned(stage);
        guard.clear();
        guard.push_str(name);
    }
    let line = format!("{:.3}s {name}", start.elapsed().as_secs_f64());
    let mut lines = config::lock_unpoisoned(trace);
    lines.push(line);
    let body = lines.join("\n") + "\n";
    let _ = std::fs::write(log_path, body);
}

fn get_stage(stage: &Arc<Mutex<String>>) -> String {
    config::lock_unpoisoned(stage).clone()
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

    let distro = config::env_first(&["OPENSCIDESK_WSL_DISTRO"])
        .unwrap_or_else(|| wsl::DEDICATED_DISTRO.into());
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        let _ = tx.send(wsl::probe_wsl(&distro));
    });
    let wsl_state = match rx.recv_timeout(SMOKE_PROBE_TIMEOUT) {
        Ok(probe) => probe.kind.as_str().to_string(),
        Err(_) => "timeout".to_string(),
    };
    record_stage(
        &stage,
        &trace,
        &log_path,
        start,
        &format!("wsl_probe_done:{wsl_state}"),
    );

    let webview2_version = match wry::webview_version() {
        Ok(v) => {
            record_stage(
                &stage,
                &trace,
                &log_path,
                start,
                &format!("webview_version:{v}"),
            );
            Some(v)
        }
        Err(err) => {
            record_stage(&stage, &trace, &log_path, start, "webview_version:missing");
            errors.push(format!("WebView2 runtime unavailable: {err}"));
            None
        }
    };

    let mut report = SmokeReport {
        ok: false,
        version,
        webview2_version,
        wsl_state,
        errors,
    };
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
                                let status = if send_res.is_ok() {
                                    "ipc_send_ok"
                                } else {
                                    "ipc_send_err"
                                };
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
                            record_stage(
                                &to_stage,
                                &to_trace,
                                &to_log_path,
                                start,
                                "timeout_sending",
                            );
                            let res = timeout_proxy.send_event(UserEvent::SmokeTimeout);
                            let label = if res.is_ok() {
                                "timeout_send_ok"
                            } else {
                                "timeout_send_err"
                            };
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
                        UserEvent::Status(..) => "Status",
                        UserEvent::Log(..) => "Log",
                        UserEvent::Ready(..) => "Ready",
                        UserEvent::Failed(..) => "Failed",
                        UserEvent::NavigateInWebView(_) => "NavigateInWebView",
                        UserEvent::LoadMinted(_) => "LoadMinted",
                        UserEvent::Menu(_) => "Menu",
                        UserEvent::TrayActivate => "TrayActivate",
                        UserEvent::Ipc(_) => "Ipc",
                        UserEvent::EnableWslDone(_) => "EnableWslDone",
                        UserEvent::RestartWslDone(_) => "RestartWslDone",
                        UserEvent::RevealSplash => "RevealSplash",
                        UserEvent::PageLoaded(_) => "PageLoaded",
                        UserEvent::ServerSlow => "ServerSlow",
                        UserEvent::ServerRecovered => "ServerRecovered",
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
                    Event::UserEvent(UserEvent::SmokeIpc(message)) if message == "smoke_ok" => {
                        Some(true)
                    }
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
