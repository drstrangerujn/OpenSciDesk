//! IPC origin/state gating shared by the WebView shells.

use crate::url_policy;
use std::sync::{Arc, Mutex};

/// State used to decide whether an IPC message is allowed.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct IpcPolicyState {
    /// Origin of the loaded app, e.g. `http://127.0.0.1:8760`.
    pub app_origin: Option<String>,
    /// True while the splash document is the active page.
    pub splash_active: bool,
    /// True while the splash is showing an error screen.
    pub error_active: bool,
    /// Whether the error screen offered "Enable WSL2".
    pub show_wsl: bool,
    /// Whether the error screen offered "Restart WSL".
    pub show_restart_wsl: bool,
    /// Prevents double-clicking a privileged recovery action.
    pub wsl_busy: bool,
}

/// True when `origin` is the splash document (loaded via `with_html`).
pub fn is_splash_origin(origin: &str) -> bool {
    let origin = origin.trim();
    origin.is_empty()
        || origin.eq_ignore_ascii_case("about:blank")
        || origin.eq_ignore_ascii_case("about:srcdoc")
}

fn is_app_origin(origin: &str, app_origin: &str) -> bool {
    let (Some(origin), Some(app)) = (
        url_policy::split_http_url(origin),
        url_policy::split_http_url(app_origin),
    ) else {
        return false;
    };
    origin.scheme == app.scheme
        && origin.port == app.port
        && origin.host.eq_ignore_ascii_case(&app.host)
}

/// Pure IPC policy: splash actions are only accepted from the splash origin
/// while an error is active; the app origin gets a small allowlist.
pub fn ipc_allowed(origin: &str, message: &str, state: &IpcPolicyState) -> bool {
    let message = message.trim();
    if is_splash_origin(origin) {
        if message == "splash_ready" {
            return true;
        }
        if !state.splash_active || !state.error_active {
            return false;
        }
        return match message {
            "retry" | "open_logs" | "copy_diagnostics" | "open_browser" => true,
            "enable_wsl" => state.show_wsl && !state.wsl_busy,
            "restart_wsl" => state.show_restart_wsl && !state.wsl_busy,
            _ => false,
        };
    }
    if let Some(app_origin) = state.app_origin.as_deref() {
        if is_app_origin(origin, app_origin) {
            return matches!(message, "app_ready" | "focus_window");
        }
    }
    false
}

/// Thread-safe wrapper used by `gui_common::with_policy_handlers`.
#[derive(Clone, Default)]
pub struct IpcPolicy {
    inner: Arc<Mutex<IpcPolicyState>>,
}

impl IpcPolicy {
    pub fn new(state: IpcPolicyState) -> Self {
        Self {
            inner: Arc::new(Mutex::new(state)),
        }
    }

    /// Gate a message and atomically reserve privileged recovery actions.
    pub fn check(&self, origin: &str, message: &str) -> bool {
        let mut state = crate::config::lock_unpoisoned(&self.inner);
        if !ipc_allowed(origin, message, &state) {
            return false;
        }
        let message = message.trim();
        if matches!(message, "enable_wsl" | "restart_wsl") {
            state.wsl_busy = true;
        }
        true
    }

    #[cfg(any(target_os = "windows", target_os = "macos", test))]
    pub fn set_splash(&self, active: bool) {
        let mut state = crate::config::lock_unpoisoned(&self.inner);
        state.splash_active = active;
    }

    #[cfg(any(target_os = "windows", target_os = "macos", test))]
    pub fn set_app_origin(&self, url: &str) {
        let mut state = crate::config::lock_unpoisoned(&self.inner);
        state.app_origin = Some(url.to_string());
        state.splash_active = false;
        state.error_active = false;
    }

    #[cfg(any(target_os = "windows", target_os = "macos", test))]
    pub fn set_error(&self, active: bool, show_wsl: bool, show_restart_wsl: bool) {
        let mut state = crate::config::lock_unpoisoned(&self.inner);
        state.splash_active = true;
        state.error_active = active;
        state.show_wsl = show_wsl;
        state.show_restart_wsl = show_restart_wsl;
        state.wsl_busy = false;
    }

    #[cfg(any(target_os = "windows", target_os = "macos", test))]
    pub fn clear_error(&self) {
        let mut state = crate::config::lock_unpoisoned(&self.inner);
        state.error_active = false;
        state.show_wsl = false;
        state.show_restart_wsl = false;
        state.wsl_busy = false;
    }

    #[cfg(any(target_os = "windows", test))]
    pub fn set_wsl_busy(&self, busy: bool) {
        crate::config::lock_unpoisoned(&self.inner).wsl_busy = busy;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn error_state() -> IpcPolicyState {
        IpcPolicyState {
            app_origin: Some("http://127.0.0.1:8760".into()),
            splash_active: true,
            error_active: true,
            show_wsl: true,
            show_restart_wsl: true,
            wsl_busy: false,
        }
    }

    #[test]
    fn ipc_origin_gating() {
        let state = error_state();
        // Splash actions accepted from the splash origin while in error state.
        assert!(ipc_allowed("about:blank", "retry", &state));
        assert!(ipc_allowed("about:blank", "open_logs", &state));
        assert!(ipc_allowed("about:blank", "enable_wsl", &state));
        assert!(ipc_allowed("about:blank", "restart_wsl", &state));
        assert!(ipc_allowed("about:blank", "copy_diagnostics", &state));
        assert!(ipc_allowed("about:blank", "splash_ready", &state));

        // Not accepted from the app origin or a foreign origin.
        assert!(!ipc_allowed("http://127.0.0.1:8760/", "retry", &state));
        assert!(!ipc_allowed("http://127.0.0.1:8760/", "enable_wsl", &state));
        assert!(!ipc_allowed("http://evil.example/", "retry", &state));
        assert!(!ipc_allowed("http://127.0.0.1:9999/", "retry", &state));

        // Splash actions rejected when no error is active.
        let mut idle = state.clone();
        idle.error_active = false;
        assert!(!ipc_allowed("about:blank", "retry", &idle));
        assert!(!ipc_allowed("about:blank", "enable_wsl", &idle));
        assert!(ipc_allowed("about:blank", "splash_ready", &idle));

        // enable_wsl only when offered and not busy.
        let mut no_wsl = state.clone();
        no_wsl.show_wsl = false;
        assert!(!ipc_allowed("about:blank", "enable_wsl", &no_wsl));
        let mut busy = state.clone();
        busy.wsl_busy = true;
        assert!(!ipc_allowed("about:blank", "enable_wsl", &busy));

        // App origin strict allowlist.
        assert!(ipc_allowed("http://127.0.0.1:8760/index", "app_ready", &state));
        assert!(ipc_allowed("http://127.0.0.1:8760/", "focus_window", &state));
        assert!(!ipc_allowed("http://127.0.0.1:8760/", "reload", &state));
        assert!(!ipc_allowed("about:blank", "app_ready", &state));
    }

    #[test]
    fn policy_reserves_busy_actions() {
        let policy = IpcPolicy::new(error_state());
        assert!(policy.check("about:blank", "enable_wsl"));
        assert!(!policy.check("about:blank", "enable_wsl"));
        policy.set_wsl_busy(false);
        assert!(policy.check("about:blank", "enable_wsl"));
    }
}
