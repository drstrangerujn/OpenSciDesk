//! Pieces shared by the Windows and macOS WebView shells.

use crate::url_policy;
use std::path::Path;
use std::sync::{Arc, Mutex};
use tao::event_loop::EventLoopProxy;
use tray_icon::{MouseButton, MouseButtonState, TrayIcon, TrayIconBuilder, TrayIconEvent};
use wry::WebViewBuilder;

pub const MENU_OPEN: &str = "open";
pub const MENU_RELOAD: &str = "reload";
pub const MENU_BROWSER: &str = "open_browser";
pub const MENU_LOGS: &str = "open_logs";
pub const MENU_QUIT: &str = "quit";

/// Events delivered to the UI thread.
#[allow(dead_code)]
#[derive(Debug)]
pub enum UserEvent {
    Status(String, u8),
    Log(String),
    Ready(String),
    Failed {
        title: String,
        detail: String,
        show_wsl: bool,
        show_browser: bool,
    },
    Wake,
    Menu(muda::MenuId),
    TrayActivate,
    Ipc(String),
    Navigate(String),
    SmokeIpc(String),
    SmokeTimeout,
    EnableWslDone(Result<crate::wsl::WslEnableOutcome, String>),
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
    proxy: &EventLoopProxy<UserEvent>,
) -> WebViewBuilder<'a> {
    let nav_policy = policy.clone();
    let popup_policy = policy.clone();
    let ipc_proxy = proxy.clone();
    let popup_proxy = proxy.clone();
    builder
        .with_ipc_handler(move |request| {
            let _ = ipc_proxy.send_event(UserEvent::Ipc(request.body().clone()));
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

/// Forward muda menu clicks to the event loop.
pub fn forward_menu_events(proxy: &EventLoopProxy<UserEvent>) {
    let proxy = Mutex::new(proxy.clone());
    muda::MenuEvent::set_event_handler(Some(move |event: muda::MenuEvent| {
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
    let _ = std::fs::create_dir_all(path);
    let _ = open::that_detached(path);
}

/// Tray / menu-bar icon with the standard launcher actions.
pub fn build_tray(icon_candidates: &[&Path], quit_label: &str) -> Result<TrayIcon, String> {
    use muda::{Menu, MenuItem, PredefinedMenuItem};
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
