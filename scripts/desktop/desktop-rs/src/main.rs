//! OpenSciDesk desktop launcher and WebView shell.
//!
//! * Windows: WebView2 window + tray that runs the Linux payload in WSL2.
//! * macOS: WKWebView window around the bundled Python runtime.
//! * Linux: zero-GTK supervisor that opens the default browser.
#![cfg_attr(all(not(debug_assertions), target_os = "windows"), windows_subsystem = "windows")]

mod config;
#[cfg(any(target_os = "windows", target_os = "macos", test))]
mod diagnostics;
#[cfg(any(target_os = "macos", test))]
mod downloads;
mod health;
#[cfg(any(target_os = "windows", target_os = "macos", test))]
mod ipc_policy;
mod launch;
mod logging;
#[cfg(any(target_os = "windows", test))]
mod manifest;
mod ownership;
mod process_util;
#[cfg(any(target_os = "windows", target_os = "macos", test))]
mod shell_state;
#[cfg(any(target_os = "windows", target_os = "macos", test))]
mod single_instance;
#[cfg(any(target_os = "windows", target_os = "macos", test))]
mod splash;
mod startup_trace;
#[cfg(unix)]
mod unix_runtime;
mod url_policy;
#[cfg(any(target_os = "windows", target_os = "macos", test))]
mod window_state;
#[cfg(target_os = "windows")]
mod win_util;
#[cfg(any(target_os = "windows", test))]
mod wsl;

#[cfg(any(target_os = "windows", target_os = "macos"))]
mod gui_common;
#[cfg(target_os = "linux")]
mod platform_linux;
#[cfg(target_os = "macos")]
mod platform_macos;
#[cfg(target_os = "windows")]
mod platform_windows;

fn install_panic_hook() {
    let default = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        let logs_dir = config::Config::from_env()
            .map(|c| c.logs_dir())
            .unwrap_or_else(|_| config::resolve_data_dir().join("logs"));
        let logger = logging::Logger::new(&logs_dir, "desktop.log");
        let location = info
            .location()
            .map(|l| format!("{}:{}:{}", l.file(), l.line(), l.column()))
            .unwrap_or_else(|| "unknown location".to_string());
        let message = if let Some(text) = info.payload().downcast_ref::<&str>() {
            (*text).to_string()
        } else if let Some(text) = info.payload().downcast_ref::<String>() {
            text.clone()
        } else {
            "non-string panic payload".to_string()
        };
        logger.log(&format!("panic at {location}: {message}"));
        default(info);
        std::process::abort();
    }));
}

fn main() {
    install_panic_hook();
    startup_trace::init();
    #[cfg(target_os = "windows")]
    let code = platform_windows::run();
    #[cfg(target_os = "macos")]
    let code = platform_macos::run();
    #[cfg(target_os = "linux")]
    let code = platform_linux::run();
    #[cfg(not(any(target_os = "windows", target_os = "macos", target_os = "linux")))]
    let code = {
        eprintln!("OpenSciDesk: unsupported platform");
        1
    };
    std::process::exit(code);
}
