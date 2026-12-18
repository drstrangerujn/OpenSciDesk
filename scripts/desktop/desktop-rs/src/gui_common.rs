//! Pieces shared by the Windows and macOS WebView shells.

use crate::health::{self, HealthIdentity};
use crate::ipc_policy::IpcPolicy;
use crate::url_policy;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tao::dpi::PhysicalPosition;
use tao::event_loop::EventLoopProxy;
use tao::window::{Theme, Window};
use tray_icon::menu::{Menu, MenuEvent, MenuItem, MenuId, PredefinedMenuItem};
use tray_icon::{MouseButton, MouseButtonState, TrayIcon, TrayIconBuilder, TrayIconEvent};
use wry::{WebView, WebViewBuilder};

pub const MENU_OPEN: &str = "open";
pub const MENU_RELOAD: &str = "reload";
pub const MENU_BROWSER: &str = "open_browser";
pub const MENU_LOGS: &str = "open_logs";
pub const MENU_QUIT: &str = "quit";
#[cfg(target_os = "macos")]
pub const MENU_ZOOM_IN: &str = "zoom_in";
#[cfg(target_os = "macos")]
pub const MENU_ZOOM_OUT: &str = "zoom_out";
#[cfg(target_os = "macos")]
pub const MENU_ZOOM_RESET: &str = "zoom_reset";

/// Events delivered to the UI thread.
#[derive(Debug)]
pub enum UserEvent {
    Status(String, u8),
    #[cfg(target_os = "windows")]
    Log(String),
    Ready(String),
    Failed {
        title: String,
        detail: String,
        show_wsl: bool,
        show_browser: bool,
        show_restart_wsl: bool,
        wsl_kind: Option<String>,
    },
    Wake,
    Menu(MenuId),
    TrayActivate,
    Ipc(String),
    Navigate(String),
    RevealSplash,
    PageLoaded(String),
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
            *self.inner.lock().unwrap() = (hosts, parts.port);
        }
    }

    pub fn is_external(&self, url: &str) -> bool {
        let guard = self.inner.lock().unwrap();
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
                let _ = popup_proxy.send_event(UserEvent::Navigate(url));
            }
            false
        })
}

/// Forward tray/menu clicks to the event loop.
pub fn forward_menu_events(proxy: &EventLoopProxy<UserEvent>) {
    let proxy = Mutex::new(proxy.clone());
    MenuEvent::set_event_handler(Some(move |event: MenuEvent| {
        if let Ok(proxy) = proxy.lock() {
            let _ = proxy.send_event(UserEvent::Menu(event.id));
        }
    }));
}

/// RGBA icon pixels: a shipped PNG/ICO when present, otherwise a generated
/// neutral mark so the launcher never depends on extra files.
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
    if path.is_dir() {
        let _ = std::fs::create_dir_all(path);
    }
    let _ = open::that_detached(path);
}

/// Tray / menu-bar icon with the standard launcher actions.
pub fn build_tray(icon_candidates: &[&Path], quit_label: &str) -> Result<TrayIcon, String> {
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
    let (rgba, w, h) = load_icon_rgba(icon_candidates);
    let icon = tray_icon::Icon::from_rgba(rgba, w, h).map_err(|e| e.to_string())?;
    TrayIconBuilder::new()
        .with_menu(Box::new(menu))
        .with_tooltip("OpenSciDesk")
        .with_icon(icon)
        .build()
        .map_err(|e| e.to_string())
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
            if let Ok(proxy) = proxy.lock() {
                let _ = proxy.send_event(UserEvent::TrayActivate);
            }
        }
    }));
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

/// Reload the current page without dropping the current route.
pub fn reload_webview(webview: &WebView) {
    // wry 0.47 does not expose WebView::reload on every engine; reloading via
    // the page keeps the current route and works on both WebView2 and WKWebView.
    let _ = webview.evaluate_script("window.location.reload();");
}

/// Probe `/health` every 5 s after the app is ready; after two consecutive
/// failures emit [`UserEvent::ServerLost`].
pub fn start_health_watchdog(
    started: &Arc<AtomicBool>,
    host: &str,
    port: u16,
    expected: HealthIdentity,
    proxy: EventLoopProxy<UserEvent>,
    stop: Arc<AtomicBool>,
) {
    if started.swap(true, Ordering::SeqCst) {
        return;
    }
    let host = host.to_string();
    let _ = std::thread::Builder::new()
        .name("openscidesk-health".into())
        .spawn(move || {
            let mut failures = 0u32;
            loop {
                for _ in 0..50 {
                    if stop.load(Ordering::SeqCst) {
                        return;
                    }
                    std::thread::sleep(Duration::from_millis(100));
                }
                if stop.load(Ordering::SeqCst) {
                    return;
                }
                if health::probe_identity(&host, port, &expected) {
                    failures = 0;
                } else {
                    failures += 1;
                    if failures >= 2 {
                        let _ = proxy.send_event(UserEvent::ServerLost);
                        return;
                    }
                }
            }
        });
}
