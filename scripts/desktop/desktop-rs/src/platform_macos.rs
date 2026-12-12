//! macOS shell: WKWebView window around the bundled Python runtime in
//! `OpenSciDesk.app/Contents/Resources`.

use crate::config::{self, Config};
use crate::downloads;
use crate::gui_common::{
    self, NavPolicy, UserEvent, MENU_BROWSER, MENU_LOGS, MENU_OPEN, MENU_QUIT, MENU_RELOAD,
};
use crate::logging::Logger;
use crate::process_util::{run_with_timeout, terminate_child, CmdOutput};
use crate::single_instance::{UnixInstance, UnixRole};
use crate::splash::{self, Locale, SplashAction};
use crate::url_policy;
use muda::accelerator::{Accelerator, Code, Modifiers};
use muda::{AboutMetadata, Menu, MenuItem, PredefinedMenuItem, Submenu};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tao::dpi::{LogicalSize, PhysicalPosition};
use tao::event::{Event, StartCause, WindowEvent};
use tao::event_loop::{ControlFlow, EventLoop, EventLoopBuilder, EventLoopProxy};
use tao::window::{Window, WindowBuilder};
use wry::{WebView, WebViewBuilder};

const HEALTH_DEADLINE: Duration = Duration::from_secs(35);
const CLI_TIMEOUT: Duration = Duration::from_secs(20);
const TERM_GRACE: Duration = Duration::from_secs(3);

/// Starts (or reuses) the bundled server and owns the managed child process.
struct MacBackend {
    python: PathBuf,
    src: PathBuf,
    config: Config,
    logger: Logger,
    child: Mutex<Option<Child>>,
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
        }
    }

    fn command(&self, port: u16) -> Command {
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
            .env("OPENAI4S_HOST", "127.0.0.1")
            .env("OPENAI4S_PORT", port.to_string())
            .env("OPENAI4S_KERNEL_SANDBOX", "enforce")
            .env(config::SLIM_RUNTIME_ENV, config::slim_runtime_value())
            .env("PYTHONUSERBASE", data.join("pysite"))
            .env("MPLBACKEND", "Agg")
            .current_dir(data);
        cmd
    }

    fn cli(&self, port: u16, sub: &str) -> Option<CmdOutput> {
        let mut cmd = self.command(port);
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

        progress("Checking for a running OpenSciDesk…".into(), 10);
        let preferred = self.config.preferred_port;
        if self.cli(preferred, "status").is_some_and(|out| out.success()) {
            if let Some(url) = self.cli_url(preferred) {
                let healthy = url_policy::split_http_url(&url)
                    .is_some_and(|p| config::probe_http_health(&p.host, p.port));
                if healthy {
                    self.logger.log(&format!("reusing running server at {url}"));
                    return Ok(url);
                }
            }
        }

        progress("Starting OpenSciDesk server…".into(), 30);
        let port = config::allocate_loopback_port(preferred);
        let log = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(self.app_out())
            .map_err(|e| format!("cannot open {}: {e}", self.app_out().display()))?;
        let log_err = log.try_clone().map_err(|e| e.to_string())?;
        let port_text = port.to_string();
        let child = self
            .command(port)
            .args(["-u", "-P", "-m", "openscidesk", "serve", "--no-browser"])
            .args(["--host", "127.0.0.1", "--port", &port_text])
            .stdin(Stdio::null())
            .stdout(Stdio::from(log))
            .stderr(Stdio::from(log_err))
            .spawn()
            .map_err(|e| format!("cannot start the server: {e}"))?;
        self.logger
            .log(&format!("spawned server pid {} on port {port}", child.id()));
        *self.child.lock().unwrap() = Some(child);

        progress("Waiting for OpenSciDesk to respond…".into(), 60);
        let deadline = Instant::now() + HEALTH_DEADLINE;
        loop {
            if let Some(child) = self.child.lock().unwrap().as_mut() {
                if let Ok(Some(status)) = child.try_wait() {
                    return Err(format!(
                        "The server exited during startup ({status}).\nSee {}",
                        self.app_out().display()
                    ));
                }
            }
            if config::probe_http_health("127.0.0.1", port) {
                break;
            }
            if Instant::now() >= deadline {
                return Err(format!(
                    "OpenSciDesk did not answer within {} seconds.\nSee {}",
                    HEALTH_DEADLINE.as_secs(),
                    self.app_out().display()
                ));
            }
            std::thread::sleep(Duration::from_millis(300));
        }
        progress("Opening OpenSciDesk…".into(), 100);
        Ok(self
            .cli_url(port)
            .unwrap_or_else(|| format!("http://127.0.0.1:{port}/")))
    }

    /// Terminate the managed server: SIGTERM, 3 s grace, then SIGKILL.
    fn shutdown(&self) {
        if let Some(mut child) = self.child.lock().unwrap().take() {
            let status = terminate_child(&mut child, TERM_GRACE);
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
            },
        };
        busy.store(false, Ordering::SeqCst);
        let _ = proxy.send_event(event);
    });
}

fn build_menu() -> Result<Menu, muda::Error> {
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

fn center_window(window: &Window) {
    if let Some(monitor) = window.current_monitor().or_else(|| window.primary_monitor()) {
        let screen = monitor.size();
        let origin = monitor.position();
        let size = window.outer_size();
        let x = origin.x + (screen.width.saturating_sub(size.width) / 2) as i32;
        let y = origin.y + (screen.height.saturating_sub(size.height) / 2) as i32;
        window.set_outer_position(PhysicalPosition::new(x, y));
    }
}

fn show_window(window: &Window) {
    window.set_visible(true);
    window.set_minimized(false);
    window.set_focus();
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

    let window = match WindowBuilder::new()
        .with_title("OpenSciDesk")
        .with_inner_size(LogicalSize::new(1360.0, 880.0))
        .with_min_inner_size(LogicalSize::new(960.0, 640.0))
        .with_visible(false)
        .build(&event_loop)
    {
        Ok(window) => window,
        Err(err) => {
            eprintln!("OpenSciDesk: cannot create window: {err}");
            return 1;
        }
    };
    center_window(&window);

    let locale = Locale::detect();
    let policy = NavPolicy::default();
    let download_logger = logger.clone();
    let builder = WebViewBuilder::new()
        .with_html(splash::splash_html(locale))
        .with_devtools(cfg!(debug_assertions))
        .with_download_started_handler(|url, path| {
            let dest = downloads::download_destination(&downloads::downloads_dir(), &url, path);
            *path = dest;
            true
        })
        .with_download_completed_handler(move |url, path, ok| {
            let state = if ok { "finished" } else { "failed" };
            download_logger.log(&format!("download {state}: {url} -> {path:?}"));
        });
    let webview: WebView =
        match gui_common::with_policy_handlers(builder, &policy, &proxy).build(&window) {
            Ok(webview) => webview,
            Err(err) => {
                eprintln!("OpenSciDesk: cannot create WebView: {err}");
                return 1;
            }
        };
    show_window(&window);

    let backend = Arc::new(MacBackend::new(config.clone(), logger.clone()));
    let busy = Arc::new(AtomicBool::new(false));
    start_backend(backend.clone(), busy.clone(), proxy.clone());

    let logs_dir = config.logs_dir();
    let mut menu: Option<Menu> = None;
    let mut tray: Option<tray_icon::TrayIcon> = None;
    let icon_path = config
        .app_dir
        .parent()
        .map(|contents| contents.join("Resources").join("OpenSciDesk.png"))
        .unwrap_or_default();
    let mut app_url: Option<String> = None;

    event_loop.run(move |event, _target, control_flow| {
        *control_flow = ControlFlow::Wait;
        let _ = (&instance, &menu, &tray);
        let eval = |js: String| {
            let _ = webview.evaluate_script(&js);
        };
        let quit = |control_flow: &mut ControlFlow| {
            window.set_visible(false);
            backend.shutdown();
            *control_flow = ControlFlow::Exit;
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
            Event::WindowEvent { event: WindowEvent::CloseRequested, .. } => quit(control_flow),
            Event::LoopDestroyed => backend.shutdown(),
            Event::UserEvent(user_event) => match user_event {
                UserEvent::Status(text, pct) => {
                    logger.log(&text);
                    eval(splash::update_status_script(&text, pct));
                }
                UserEvent::Log(line) => eval(splash::append_log_script(&line)),
                UserEvent::Ready(url) => {
                    policy.set_app_url(&url);
                    let _ = webview.load_url(&url);
                    app_url = Some(url);
                }
                UserEvent::Failed { title, detail, show_browser, .. } => {
                    logger.log(&format!("{title}: {detail}"));
                    let show_browser = show_browser || app_url.is_some();
                    eval(splash::show_error_script(&title, &detail, false, show_browser));
                    show_window(&window);
                }
                UserEvent::Wake | UserEvent::TrayActivate => show_window(&window),
                UserEvent::Navigate(url) => {
                    let _ = webview.load_url(&url);
                }
                UserEvent::Menu(id) => match id.as_ref() {
                    MENU_OPEN => show_window(&window),
                    MENU_QUIT => quit(control_flow),
                    MENU_RELOAD => match &app_url {
                        Some(url) => {
                            let _ = webview.load_url(url);
                        }
                        None => start_backend(backend.clone(), busy.clone(), proxy.clone()),
                    },
                    MENU_BROWSER => {
                        if let Some(url) = &app_url {
                            let _ = url_policy::open_external(url);
                        }
                    }
                    MENU_LOGS => gui_common::reveal(&logs_dir),
                    _ => {}
                },
                UserEvent::Ipc(message) => match SplashAction::parse(&message) {
                    Some(SplashAction::Retry) => {
                        let _ = webview.load_html(&splash::splash_html(locale));
                        start_backend(backend.clone(), busy.clone(), proxy.clone());
                    }
                    Some(SplashAction::OpenBrowser) => {
                        if let Some(url) = &app_url {
                            let _ = url_policy::open_external(url);
                        }
                    }
                    Some(SplashAction::OpenLogs) => gui_common::reveal(&logs_dir),
                    Some(SplashAction::EnableWsl) | None => {}
                },
                UserEvent::SmokeIpc(_) | UserEvent::SmokeTimeout | UserEvent::EnableWslDone(_) => {}
            },
            _ => {}
        }
    })
}
