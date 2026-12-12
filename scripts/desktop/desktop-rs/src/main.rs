//! OpenSciDesk desktop launcher and WebView shell.
//!
//! * Windows: WebView2 window + tray that runs the Linux payload in WSL2.
//! * macOS: WKWebView window around the bundled Python runtime.
//! * Linux: zero-GTK supervisor that opens the default browser.
#![cfg_attr(all(not(debug_assertions), target_os = "windows"), windows_subsystem = "windows")]
// Shared modules (manifest, WSL orchestration, single-instance pipes) are
// fully used only by the Windows shell; macOS and the headless Linux launcher
// use subsets, so dead-code lints stay strict on Windows only.
#![cfg_attr(not(target_os = "windows"), allow(dead_code))]

mod config;
#[cfg(any(target_os = "macos", test))]
mod downloads;
mod logging;
mod manifest;
mod process_util;
mod single_instance;
mod splash;
mod url_policy;
mod wsl;

#[cfg(any(target_os = "windows", target_os = "macos"))]
mod gui_common;
#[cfg(target_os = "linux")]
mod platform_linux;
#[cfg(target_os = "macos")]
mod platform_macos;
#[cfg(target_os = "windows")]
mod platform_windows;

fn main() {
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
