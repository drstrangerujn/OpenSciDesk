//! Shared GUI shell helpers and unified event loop for macOS and Windows.

use crate::config::{self, Config};
use crate::diagnostics::{self, DiagnosticsInfo};
use crate::health::{self, HealthIdentity};
use crate::ipc_policy::IpcPolicy;
use crate::launch::LaunchUrl;
use crate::logging::Logger;
use crate::shell_state::{ShellEffect, ShellFailure, ShellState};
use crate::startup_trace;
use crate::url_policy;
use crate::window_state::{self, MonitorRect, SavedWindowState};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime};
use tao::dpi::{LogicalSize, PhysicalPosition, PhysicalSize};
use tao::event::{Event, StartCause, WindowEvent};
use tao::event_loop::{ControlFlow, EventLoop, EventLoopProxy};
use tao::window::{Theme, Window, WindowBuilder};
use tray_icon::menu::{Menu, MenuEvent, MenuItem, MenuId, PredefinedMenuItem};
use tray_icon::{MouseButton, MouseButtonState, TrayIcon, TrayIconBuilder, TrayIconEvent};
use wry::{WebView, WebViewBuilder};

pub use crate::shell_state::{MENU_BROWSER, MENU_LOGS, MENU_OPEN, MENU_QUIT, MENU_RELOAD};
#[cfg(target_os = "macos")]
pub use crate::shell_state::{MENU_ZOOM_IN, MENU_ZOOM_OUT, MENU_ZOOM_RESET};

const SPLASH_FALLBACK: Duration = Duration::from_millis(400);
const HARD_EXIT_TIMEOUT: Duration = Duration::from_secs(15);

/// Optional probe reporting whether the managed backend child is still alive.
/// Returns `None` for reused/external servers where no child handle is owned.
pub type ChildAliveProbe = Arc<dyn Fn() -> Option<bool> + Send + Sync>;

/// Events delivered to the UI thread.
#[derive(Debug)]
pub enum UserEvent {
    Status(u64, String, u8),
    #[cfg(target_os = "windows")]
    Log(u64, String),
    Ready(u64, LaunchUrl),
    Failed(u64, ShellFailure),
    NavigateInWebView(String),
    LoadMinted(LaunchUrl),
    Wake,
    Menu(MenuId),
    TrayActivate,
    Ipc(String),
    RevealSplash,
    PageLoaded(String),
    ServerSlow,
    ServerRecovered,
    ServerLost,
    #[cfg(target_os = "windows")]
    SmokeIpc(String),
    #[cfg(target_os = "windows")]
    SmokeTimeout,
    #[cfg(target_os = "windows")]
    EnableWslDone(Result<crate::wsl::WslEnableOutcome, String>),
    #[cfg(target_os = "windows")]
    RestartWslDone(Result<(), String>),
}

/// Platform-specific hooks plugged into [`run_gui_shell`].
pub trait GuiHost: 'static {
    fn on_init(&mut self) -> Option<TrayIcon>;
    fn on_start_backend(&mut self, generation: u64, proxy: EventLoopProxy<UserEvent>);
    fn on_shutdown(&mut self);
    fn child_alive_probe(&self) -> Option<ChildAliveProbe> {
        None
    }
    fn current_boot_id(&self) -> Option<String> {
        None
    }
    fn on_mint_and_load(&mut self, proxy: EventLoopProxy<UserEvent>);
    fn on_mint_and_open_browser(&mut self);
    fn on_start_migration(&mut self, proxy: EventLoopProxy<UserEvent>);
    fn on_skip_migration(&mut self, proxy: EventLoopProxy<UserEvent>);
    #[cfg(target_os = "windows")]
    fn on_enable_wsl(&mut self, proxy: EventLoopProxy<UserEvent>);
    #[cfg(target_os = "windows")]
    fn on_restart_wsl(&mut self, proxy: EventLoopProxy<UserEvent>);
    #[cfg(target_os = "windows")]
    fn on_message_box(&mut self, title: &str, detail: &str);
}

/// Thread-safe holder for the navigation policy; updated once the app URL
/// is known.
#[derive(Clone, Default)]
pub struct NavPolicy {
    inner: Arc<Mutex<(Vec<String>, u16)>>,
}

impl NavPolicy {
    pub fn set_app_url(&self, url: &str) {
        if let Some(parts) = url_policy::split_http_url(url) {
            let mut hosts: Vec<String> = ["127.0.0.1", "localhost", "::1"]
                .iter()
                .map(|s| s.to_string())
                .collect();
            if !hosts.iter().any(|h| h.eq_ignore_ascii_case(&parts.host)) {
                hosts.push(parts.host.clone());
            }
            *config::lock_unpoisoned(&self.inner) = (hosts, parts.port);
        }
    }

    pub fn is_external(&self, url: &str) -> bool {
        let guard = config::lock_unpoisoned(&self.inner);
        let hosts: Vec<&str> = guard.0.iter().map(String::as_str).collect();
        url_policy::is_external_url(url, &hosts, guard.1)
    }
}

/// Attach IPC, navigation and popup handlers implementing the URL policy.
pub fn with_policy_handlers<'a>(
    builder: WebViewBuilder<'a>,
    policy: &NavPolicy,
    ipc_policy: &IpcPolicy,
    proxy: &EventLoopProxy<UserEvent>,
) -> WebViewBuilder<'a> {
    let nav_policy = policy.clone();
    let popup_policy = policy.clone();
    let ipc_proxy = proxy.clone();
    let ipc_policy = ipc_policy.clone();
    let popup_proxy = proxy.clone();
    builder
        .with_ipc_handler(move |request| {
            let origin = request.uri().to_string();
            let message = request.body().clone();
            if ipc_policy.check(&origin, &message) {
                let _ = ipc_proxy.send_event(UserEvent::Ipc(message));
            }
        })
        .with_navigation_handler(move |url| {
            if nav_policy.is_external(&url) {
                let _ = url_policy::open_external(&url);
                false
            } else {
                true
            }
        })
        .with_new_window_req_handler(move |url| {
            if popup_policy.is_external(&url) {
                let _ = url_policy::open_external(&url);
            } else if url_policy::split_http_url(&url).is_some() {
                let _ = popup_proxy.send_event(UserEvent::NavigateInWebView(url));
            }
            false
        })
}

/// Forward tray/menu clicks to the event loop.
pub fn forward_menu_events(proxy: &EventLoopProxy<UserEvent>) {
    let proxy = Mutex::new(proxy.clone());
    MenuEvent::set_event_handler(Some(move |event: MenuEvent| {
        let proxy = config::lock_unpoisoned(&proxy);
        let _ = proxy.send_event(UserEvent::Menu(event.id));
    }));
}

/// Forward left clicks on the tray icon as [`UserEvent::TrayActivate`].
pub fn forward_tray_events(proxy: &EventLoopProxy<UserEvent>) {
    let proxy = Mutex::new(proxy.clone());
    TrayIconEvent::set_event_handler(Some(move |event: TrayIconEvent| {
        let activate = matches!(
            event,
            TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } | TrayIconEvent::DoubleClick {
                button: MouseButton::Left,
                ..
            }
        );
        if activate {
            let proxy = config::lock_unpoisoned(&proxy);
            let _ = proxy.send_event(UserEvent::TrayActivate);
        }
    }));
}

/// RGBA icon pixels: a shipped PNG/ICO when present, otherwise a generated mark.
pub fn load_icon_rgba(candidates: &[&Path]) -> (Vec<u8>, u32, u32) {
    for path in candidates {
        if let Ok(img) = image::open(path) {
            let img = image::imageops::thumbnail(&img.to_rgba8(), 64, 64);
            let (w, h) = img.dimensions();
            return (img.into_raw(), w, h);
        }
    }
    generated_icon(64)
}

fn generated_icon(size: u32) -> (Vec<u8>, u32, u32) {
    let mut rgba = Vec::with_capacity((size * size * 4) as usize);
    let c = (size as f32 - 1.0) / 2.0;
    let radius = size as f32 * 0.46;
    for y in 0..size {
        for x in 0..size {
            let (dx, dy) = (x as f32 - c, y as f32 - c);
            let d = (dx * dx + dy * dy).sqrt();
            let pixel = if d <= radius * 0.38 {
                [255, 255, 255, 255]
            } else if d <= radius {
                [47, 111, 235, 255]
            } else {
                [0, 0, 0, 0]
            };
            rgba.extend_from_slice(&pixel);
        }
    }
    (rgba, size, size)
}

/// Open a directory (or file) with the OS file manager.
pub fn reveal(path: &Path) {
    if !path.exists() && path.extension().is_none() {
        let _ = std::fs::create_dir_all(path);
    }
    let _ = open::that_detached(path);
}

/// Build a tray icon from already-decoded RGBA pixels.
pub fn build_tray_from_rgba(
    rgba: Vec<u8>,
    w: u32,
    h: u32,
    quit_label: &str,
) -> Result<TrayIcon, String> {
    let menu = Menu::new();
    menu.append_items(&[
        &MenuItem::with_id(MENU_OPEN, "Open OpenSciDesk", true, None),
        &MenuItem::with_id(MENU_RELOAD, "Reload", true, None),
        &MenuItem::with_id(MENU_BROWSER, "Open in Browser", true, None),
        &MenuItem::with_id(MENU_LOGS, "Open Logs", true, None),
        &PredefinedMenuItem::separator(),
        &MenuItem::with_id(MENU_QUIT, quit_label, true, None),
    ])
    .map_err(|e| e.to_string())?;
    let icon = tray_icon::Icon::from_rgba(rgba, w, h).map_err(|e| e.to_string())?;
    TrayIconBuilder::new()
        .with_menu(Box::new(menu))
        .with_tooltip("OpenSciDesk")
        .with_icon(icon)
        .build()
        .map_err(|e| e.to_string())
}

/// Tray / menu-bar icon loading pixels from `icon_candidates`.
#[cfg(target_os = "macos")]
pub fn build_tray(icon_candidates: &[&Path], quit_label: &str) -> Result<TrayIcon, String> {
    let (rgba, w, h) = load_icon_rgba(icon_candidates);
    build_tray_from_rgba(rgba, w, h, quit_label)
}

/// Theme-matched page/window background colour.
pub fn theme_background(theme: Theme) -> (u8, u8, u8, u8) {
    match theme {
        Theme::Dark => (0x16, 0x18, 0x1d, 255),
        _ => (0xf5, 0xf6, 0xf8, 255),
    }
}

/// Shared show/restore helper.
pub fn show_window(window: &Window) {
    window.set_visible(true);
    window.set_minimized(false);
    window.set_focus();
}

/// Shared center-on-current-monitor helper (used when no saved geometry exists).
pub fn center_window(window: &Window) {
    if let Some(monitor) = window.current_monitor().or_else(|| window.primary_monitor()) {
        let screen = monitor.size();
        let origin = monitor.position();
        let size = window.outer_size();
        let x = origin.x + (screen.width.saturating_sub(size.width) / 2) as i32;
        let y = origin.y + (screen.height.saturating_sub(size.height) / 2) as i32;
        window.set_outer_position(PhysicalPosition::new(x, y));
    }
}

/// Tuple returned by [`create_main_window`].
pub type CreatedWindow = (Window, Option<SavedWindowState>, (u8, u8, u8, u8));

/// Create the main hidden window restoring clamped geometry when available.
pub fn create_main_window(
    event_loop: &EventLoop<UserEvent>,
    data_dir: &Path,
    min_size: (f64, f64),
    default_size: (f64, f64),
    icon: Option<tao::window::Icon>,
) -> Result<CreatedWindow, String> {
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
    let restored = window_state::load(data_dir)
        .map(|saved| window_state::clamp_to_monitors(&saved, &monitors));
    let mut builder = WindowBuilder::new()
        .with_title("OpenSciDesk")
        .with_min_inner_size(LogicalSize::new(min_size.0, min_size.1))
        .with_visible(false)
        .with_background_color((0xf5, 0xf6, 0xf8, 255));
    if let Some(icon) = icon {
        builder = builder.with_window_icon(Some(icon));
    }
    if let Some(saved) = &restored {
        builder = builder
            .with_inner_size(PhysicalSize::new(saved.w.max(1), saved.h.max(1)))
            .with_position(PhysicalPosition::new(saved.x, saved.y))
            .with_maximized(saved.maximized);
    } else {
        builder = builder.with_inner_size(LogicalSize::new(default_size.0, default_size.1));
    }
    let window = builder.build(event_loop).map_err(|e| e.to_string())?;
    let bg = theme_background(window.theme());
    window.set_background_color(Some(bg));
    if restored.is_none() {
        center_window(&window);
    }
    startup_trace::mark("window");
    Ok((window, restored, bg))
}

/// Snapshot current window geometry and zoom with `fallback` for missing values.
/// When minimized, preserve the last non-minimized rectangle so Win32 `-32000`
/// coordinates are never persisted. When maximized, keep the size to go back to.
pub fn capture_window_state(
    window: &Window,
    zoom: f64,
    fallback: &SavedWindowState,
) -> SavedWindowState {
    if window.is_minimized() {
        return SavedWindowState {
            maximized: false,
            zoom,
            ..*fallback
        };
    }
    let pos = window.outer_position().ok();
    let size = window.inner_size();
    let current = SavedWindowState {
        x: pos.map(|p| p.x).unwrap_or(fallback.x),
        y: pos.map(|p| p.y).unwrap_or(fallback.y),
        w: if size.width > 0 { size.width } else { fallback.w },
        h: if size.height > 0 { size.height } else { fallback.h },
        maximized: window.is_maximized(),
        zoom,
    };
    window_state::keep_normal_size(current, fallback)
}

/// Reload the current page without dropping the current route.
pub fn reload_webview(webview: &WebView) {
    let _ = webview.evaluate_script("window.location.reload();");
}

/// Fallback timer so early splash errors are never stuck hidden.
pub fn spawn_splash_fallback(proxy: EventLoopProxy<UserEvent>) {
    let _ = std::thread::Builder::new()
        .name("openscidesk-splash".into())
        .spawn(move || {
            std::thread::sleep(SPLASH_FALLBACK);
            let _ = proxy.send_event(UserEvent::RevealSplash);
        });
}

/// Write redacted diagnostics to `logs/diagnostics.txt` and reveal it.
pub fn write_and_reveal_diagnostics(info: &DiagnosticsInfo<'_>, logger: &Logger) {
    match diagnostics::write_diagnostics(info) {
        Ok(path) => {
            logger.log(&format!("diagnostics written to {}", path.display()));
            reveal(&path);
        }
        Err(err) => logger.log(&format!("diagnostics failed: {err}")),
    }
}

/// Generation-scoped handle for a running health watchdog thread.
pub struct WatchdogHandle {
    stop: Arc<AtomicBool>,
}

impl WatchdogHandle {
    pub fn stop(&self) {
        self.stop.store(true, Ordering::SeqCst);
    }
}

impl Drop for WatchdogHandle {
    fn drop(&mut self) {
        self.stop();
    }
}

/// Probe `/v2/health` every 5 s after the app is ready. Auto-restarts only when
/// the managed child exits or `/v2/health` refuses connections; if the server is
/// alive and timing out, emits [`UserEvent::ServerSlow`] and keeps probing.
pub fn start_health_watchdog(
    host: &str,
    port: u16,
    expected: HealthIdentity,
    child_alive: Option<ChildAliveProbe>,
    proxy: EventLoopProxy<UserEvent>,
) -> WatchdogHandle {
    let stop = Arc::new(AtomicBool::new(false));
    let thread_stop = stop.clone();
    let host = host.to_string();
    let _ = std::thread::Builder::new()
        .name("openscidesk-health".into())
        .spawn(move || {
            let mut tracker = health::WatchdogTracker::new(3);
            loop {
                for step in 0..50 {
                    if thread_stop.load(Ordering::SeqCst) {
                        return;
                    }
                    if step % 10 == 0 {
                        if let Some(false) = child_alive.as_ref().and_then(|f| f()) {
                            if !thread_stop.load(Ordering::SeqCst) {
                                let _ = proxy.send_event(UserEvent::ServerLost);
                            }
                            return;
                        }
                    }
                    std::thread::sleep(Duration::from_millis(100));
                }
                if thread_stop.load(Ordering::SeqCst) {
                    return;
                }
                let alive = child_alive.as_ref().and_then(|f| f());
                let outcome = health::probe_watchdog_with_timeout(
                    &host,
                    port,
                    &expected,
                    health::WATCHDOG_CONNECT_TIMEOUT,
                );
                let verdict = tracker.observe_probe(outcome, alive, Instant::now(), SystemTime::now());
                if thread_stop.load(Ordering::SeqCst) {
                    return;
                }
                match verdict {
                    health::WatchdogVerdict::Lost => {
                        let _ = proxy.send_event(UserEvent::ServerLost);
                        return;
                    }
                    health::WatchdogVerdict::Slow => {
                        let _ = proxy.send_event(UserEvent::ServerSlow);
                    }
                    health::WatchdogVerdict::Recovered => {
                        let _ = proxy.send_event(UserEvent::ServerRecovered);
                    }
                    health::WatchdogVerdict::Ok | health::WatchdogVerdict::TransientFailure(_) => {}
                }
            }
        });
    WatchdogHandle { stop }
}

/// Parameters for [`run_gui_shell`].
pub struct ShellContext {
    pub config: Config,
    pub server_version: String,
    pub webview_version: Option<String>,
    pub logger: Logger,
    pub policy: NavPolicy,
    pub proxy: EventLoopProxy<UserEvent>,
    pub quitting: Option<Arc<AtomicBool>>,
}

/// Unified event loop executing [`ShellEffect`]s emitted by [`ShellState`].
pub fn run_gui_shell<H: GuiHost, K: 'static>(
    event_loop: EventLoop<UserEvent>,
    window: Window,
    webview: Option<WebView>,
    mut shell: ShellState,
    ctx: ShellContext,
    mut host: H,
    keep_alive: K,
) -> ! {
    let logs_dir = ctx.config.logs_dir();
    let mut tray: Option<TrayIcon> = None;
    let mut watchdog: Option<WatchdogHandle> = None;
    let mut shutdown_done = false;

    event_loop.run(move |event, _target, control_flow| {
        let _ = &keep_alive;
        let now = Instant::now();
        let mut effects = shell.poll_dirty(now);

        match event {
            Event::NewEvents(StartCause::Init) => {
                tray = host.on_init();
                shell.set_has_tray(tray.is_some());
            }
            Event::WindowEvent { event, .. } => match event {
                WindowEvent::CloseRequested => effects.extend(shell.on_close_requested()),
                WindowEvent::Moved(_) | WindowEvent::Resized(_) => shell.on_moved_or_resized(now),
                _ => {}
            },
            #[cfg(target_os = "macos")]
            Event::Reopen { .. } => show_window(&window),
            Event::LoopDestroyed => {
                watchdog.take();
                if let Some(q) = &ctx.quitting {
                    q.store(true, Ordering::SeqCst);
                }
                if !shutdown_done {
                    shutdown_done = true;
                    host.on_shutdown();
                }
                startup_trace::flush(&ctx.logger);
            }
            Event::UserEvent(user_event) => match user_event {
                UserEvent::Status(generation, text, pct) => {
                    effects.extend(shell.on_status(generation, text, pct))
                }
                #[cfg(target_os = "windows")]
                UserEvent::Log(generation, line) => effects.extend(shell.on_log(generation, line)),
                UserEvent::Ready(generation, url) => effects.extend(shell.on_ready(generation, url)),
                UserEvent::Failed(generation, failure) => {
                    effects.extend(shell.on_failed(generation, failure))
                }
                UserEvent::NavigateInWebView(url) => {
                    if let Some(wv) = &webview {
                        let _ = wv.load_url(&url);
                    }
                }
                UserEvent::LoadMinted(url) => {
                    if let Some(wv) = &webview {
                        let _ = wv.load_url(url.expose());
                    }
                }
                UserEvent::Wake | UserEvent::TrayActivate => effects.extend(shell.on_wake()),
                UserEvent::Menu(id) => effects.extend(shell.on_menu(id.as_ref())),
                UserEvent::Ipc(msg) => effects.extend(shell.on_ipc(&msg)),
                UserEvent::RevealSplash => effects.extend(shell.on_reveal_splash()),
                UserEvent::PageLoaded(url) => effects.extend(shell.on_page_loaded(&url)),
                UserEvent::ServerSlow => effects.extend(shell.on_server_slow()),
                UserEvent::ServerRecovered => effects.extend(shell.on_server_recovered()),
                UserEvent::ServerLost => effects.extend(shell.on_server_lost(now)),
                #[cfg(target_os = "windows")]
                UserEvent::EnableWslDone(res) => {
                    let mapped = res.map(|out| matches!(out, crate::wsl::WslEnableOutcome::Success));
                    effects.extend(shell.on_enable_wsl_done(mapped));
                }
                #[cfg(target_os = "windows")]
                UserEvent::RestartWslDone(res) => effects.extend(shell.on_restart_wsl_done(res)),
                #[cfg(target_os = "windows")]
                UserEvent::SmokeIpc(_) | UserEvent::SmokeTimeout => {}
            },
            _ => {}
        }

        for effect in effects {
            match effect {
                ShellEffect::Log(line) => ctx.logger.log(&line),
                ShellEffect::EvalSplash(js) => {
                    if let Some(wv) = &webview {
                        let _ = wv.evaluate_script(&js);
                    }
                }
                ShellEffect::LoadSplashHtml(html) => {
                    if let Some(wv) = &webview {
                        let _ = wv.load_html(html);
                    }
                }
                ShellEffect::LoadUrl(url) => {
                    if let Some(wv) = &webview {
                        let _ = wv.load_url(url.expose());
                    }
                }
                ShellEffect::LoadBase(base) => {
                    if let Some(wv) = &webview {
                        let _ = wv.load_url(&base);
                    }
                }
                ShellEffect::ReloadWebview => {
                    if let Some(wv) = &webview {
                        reload_webview(wv);
                    }
                }
                #[cfg(any(target_os = "macos", test))]
                ShellEffect::SetZoom(zoom) => {
                    if let Some(wv) = &webview {
                        let _ = wv.zoom(zoom);
                    }
                }
                ShellEffect::StartMigration => {
                    host.on_start_migration(ctx.proxy.clone());
                }
                ShellEffect::SkipMigration => {
                    host.on_skip_migration(ctx.proxy.clone());
                }
                ShellEffect::MintAndLoad => {
                    host.on_mint_and_load(ctx.proxy.clone());
                }
                ShellEffect::MintAndOpenBrowser => {
                    host.on_mint_and_open_browser();
                }
                ShellEffect::OpenExternal(url) => {
                    let _ = url_policy::open_external(&url);
                }
                ShellEffect::RevealLogs => reveal(&logs_dir),
                ShellEffect::CopyDiagnostics { app_url, wsl_kind } => {
                    let port = app_url
                        .as_deref()
                        .and_then(url_policy::split_http_url)
                        .map(|p| p.port);
                    write_and_reveal_diagnostics(
                        &DiagnosticsInfo {
                            logs_dir: &logs_dir,
                            shell_version: env!("CARGO_PKG_VERSION"),
                            server_version: Some(&ctx.server_version),
                            webview_version: ctx.webview_version.as_deref(),
                            wsl_kind: wsl_kind.as_deref(),
                            port,
                        },
                        &ctx.logger,
                    );
                }
                ShellEffect::ShowWindow => show_window(&window),
                ShellEffect::HideWindow => window.set_visible(false),
                ShellEffect::ShowMessageBox { title: _t, detail: _d } => {
                    #[cfg(target_os = "windows")]
                    host.on_message_box(&_t, &_d);
                }
                ShellEffect::SaveWindowState { zoom, fallback } => {
                    let state = capture_window_state(&window, zoom, &fallback);
                    let _ = window_state::save(&ctx.config.data_dir, &state);
                    shell.update_saved_fallback(state);
                }
                ShellEffect::SetNavOrigin(url) => ctx.policy.set_app_url(&url),
                ShellEffect::StartWatchdog { host: wh, port } => {
                    let expected = HealthIdentity::expected(ctx.server_version.clone(), None)
                        .with_boot_id(host.current_boot_id());
                    watchdog = Some(start_health_watchdog(
                        &wh,
                        port,
                        expected,
                        host.child_alive_probe(),
                        ctx.proxy.clone(),
                    ));
                }
                ShellEffect::StopWatchdog => {
                    watchdog.take();
                }
                ShellEffect::StartBackend { generation } => {
                    host.on_start_backend(generation, ctx.proxy.clone());
                }
                ShellEffect::StartEnableWsl => {
                    #[cfg(target_os = "windows")]
                    host.on_enable_wsl(ctx.proxy.clone());
                }
                ShellEffect::StartRestartWsl => {
                    #[cfg(target_os = "windows")]
                    host.on_restart_wsl(ctx.proxy.clone());
                }
                ShellEffect::MarkStartup(name) => startup_trace::mark(name),
                ShellEffect::FlushStartupTrace => startup_trace::flush(&ctx.logger),
                ShellEffect::Quit => {
                    watchdog.take();
                    if let Some(q) = &ctx.quitting {
                        q.store(true, Ordering::SeqCst);
                    }
                    window.set_visible(false);
                    tray.take();
                    let state = capture_window_state(
                        &window,
                        shell.current_zoom,
                        &shell.state_fallback,
                    );
                    let _ = window_state::save(&ctx.config.data_dir, &state);
                    if !shutdown_done {
                        shutdown_done = true;
                        std::thread::spawn(|| {
                            std::thread::sleep(HARD_EXIT_TIMEOUT);
                            std::process::exit(0);
                        });
                        host.on_shutdown();
                    }
                    *control_flow = ControlFlow::Exit;
                }
            }
        }

        if *control_flow != ControlFlow::Exit {
            *control_flow = match shell.next_control_deadline() {
                Some(at) => ControlFlow::WaitUntil(at),
                None => ControlFlow::Wait,
            };
        }
    })
}
