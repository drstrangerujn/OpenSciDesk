//! Launcher configuration shared by every platform: directories, host/port
//! resolution, loopback port allocation and a dependency-free `/health` probe.

use std::ffi::OsString;
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, MutexGuard};
use std::time::{Duration, Instant};

/// Port used when neither `OPENSCIDESK_PORT` nor `OPENAI4S_PORT` is set.
pub const DEFAULT_PORT: u16 = 8760;
/// Host used when neither `OPENSCIDESK_HOST` nor `OPENAI4S_HOST` is set.
pub const DEFAULT_HOST: &str = "127.0.0.1";
/// Environment variable that toggles the slim Python runtime.
pub const SLIM_RUNTIME_ENV: &str = "OPENSCIDESK_SLIM_RUNTIME";

const DATA_DIR_ENV: &[&str] = &["OPENSCIDESK_DATA_DIR", "OPENAI4S_DATA_DIR"];
const HOST_ENV: &[&str] = &["OPENSCIDESK_HOST", "OPENAI4S_HOST"];
const PORT_ENV: &[&str] = &["OPENSCIDESK_PORT", "OPENAI4S_PORT"];

/// Lock a mutex recovering cleanly if a previous holder panicked.
pub fn lock_unpoisoned<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|e| e.into_inner())
}

/// Atomically write `bytes` to `path` via a unique sibling temp file, cleaning
/// up on failure and retrying briefly on transient Windows sharing violations.
pub fn write_file_atomic(path: &Path, bytes: &[u8]) -> std::io::Result<()> {
    static SEQ: AtomicU64 = AtomicU64::new(0);
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let file_name = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("file");
    let seq = SEQ.fetch_add(1, Ordering::Relaxed);
    let tmp = path.with_file_name(format!(".{file_name}.{}.{seq}.tmp", std::process::id()));
    if let Err(err) = std::fs::write(&tmp, bytes) {
        let _ = std::fs::remove_file(&tmp);
        return Err(err);
    }
    let mut attempt = 0u8;
    loop {
        match std::fs::rename(&tmp, path) {
            Ok(()) => return Ok(()),
            Err(err)
                if cfg!(windows)
                    && err.kind() == std::io::ErrorKind::PermissionDenied
                    && attempt < 4 =>
            {
                attempt += 1;
                std::thread::sleep(Duration::from_millis(10 * u64::from(attempt)));
            }
            Err(err) => {
                let _ = std::fs::remove_file(&tmp);
                return Err(err);
            }
        }
    }
}

/// Fully resolved launcher configuration.
#[derive(Debug, Clone)]
pub struct Config {
    pub app_dir: PathBuf,
    pub data_dir: PathBuf,
    pub bind_host: String,
    pub client_host: String,
    pub preferred_port: u16,
}

impl Config {
    /// Resolve the configuration from the running executable and environment.
    pub fn from_env() -> Result<Self, String> {
        let app_dir = app_dir()?;
        let (bind_host, client_host) = resolve_hosts();
        let data_dir = resolve_data_dir();
        let env_port = env_first_with(PORT_ENV, |name| std::env::var(name).ok())
            .and_then(|value| parse_port(&value));
        let preferred_port = env_port
            .or_else(|| read_last_port(&data_dir))
            .unwrap_or(DEFAULT_PORT);
        Ok(Self {
            app_dir,
            data_dir,
            bind_host,
            client_host,
            preferred_port,
        })
    }

    /// Directory that receives launcher and server logs.
    pub fn logs_dir(&self) -> PathBuf {
        self.data_dir.join("logs")
    }
}

/// Canonicalized directory that contains the running executable.
pub fn app_dir() -> Result<PathBuf, String> {
    let exe = std::env::current_exe().map_err(|e| format!("cannot locate executable: {e}"))?;
    let exe = exe.canonicalize().unwrap_or(exe);
    exe.parent()
        .map(strip_verbatim_prefix)
        .ok_or_else(|| format!("executable has no parent directory: {}", exe.display()))
}

/// Remove the `\\?\` prefix that `canonicalize` adds on Windows so paths stay
/// usable by tools such as `wsl.exe` that do not understand verbatim paths.
pub fn strip_verbatim_prefix(path: &Path) -> PathBuf {
    let text = path.to_string_lossy();
    if let Some(rest) = text.strip_prefix(r"\\?\UNC\") {
        PathBuf::from(format!(r"\\{rest}"))
    } else if let Some(rest) = text.strip_prefix(r"\\?\") {
        PathBuf::from(rest)
    } else {
        path.to_path_buf()
    }
}

/// First non-empty (after trimming) value among the given environment variables.
pub fn env_first(names: &[&str]) -> Option<String> {
    env_first_with(names, |name| std::env::var(name).ok())
}

/// Testable variant of [`env_first`] with an injectable lookup.
pub fn env_first_with(names: &[&str], lookup: impl Fn(&str) -> Option<String>) -> Option<String> {
    names
        .iter()
        .filter_map(|name| lookup(name))
        .map(|value| value.trim().to_string())
        .find(|value| !value.is_empty())
}

/// First non-empty (after trimming) OS string value among the given environment variables.
/// Preserves non-UTF-8 values instead of dropping them.
pub fn env_first_os_with(
    names: &[&str],
    lookup: impl Fn(&str) -> Option<OsString>,
) -> Option<OsString> {
    for name in names {
        let Some(raw) = lookup(name) else {
            continue;
        };
        if let Some(text) = raw.to_str() {
            let trimmed = text.trim();
            if !trimmed.is_empty() {
                return Some(OsString::from(trimmed));
            }
        } else if !raw.is_empty() {
            return Some(raw);
        }
    }
    None
}

/// Expand a leading `~` (or `~/...` / `~\...`) against `home`, and make relative
/// paths absolute against `cwd`.
pub fn expand_home_and_abs_with(
    path: &Path,
    home: Option<&Path>,
    cwd: Option<&Path>,
) -> PathBuf {
    let expanded = if let Some(home) = home {
        if path == Path::new("~") {
            home.to_path_buf()
        } else if let Some(raw) = path.to_str() {
            if let Some(rest) = raw.strip_prefix("~/").or_else(|| raw.strip_prefix("~\\")) {
                home.join(rest)
            } else {
                path.to_path_buf()
            }
        } else {
            path.to_path_buf()
        }
    } else {
        path.to_path_buf()
    };
    if expanded.is_absolute() {
        expanded
    } else if let Some(cwd) = cwd {
        cwd.join(expanded)
    } else {
        expanded
    }
}

/// Normalize a data directory path from the environment: expand `~` and make absolute.
#[cfg(any(unix, test))]
pub fn ensure_data_dir_path(path: &Path) -> PathBuf {
    let home = env_first_os_with(&["HOME", "USERPROFILE"], |name| std::env::var_os(name))
        .map(PathBuf::from);
    let cwd = std::env::current_dir().ok();
    expand_home_and_abs_with(path, home.as_deref(), cwd.as_deref())
}

/// Resolve the per-user data directory, preserving non-UTF-8 `HOME`, expanding `~`
/// and making relative paths absolute once.
pub fn resolve_data_dir() -> PathBuf {
    let cwd = std::env::current_dir().ok();
    resolve_data_dir_os_with(|name| std::env::var_os(name), cwd.as_deref(), cfg!(windows))
}

/// Testable OS-string variant of [`resolve_data_dir`].
pub fn resolve_data_dir_os_with(
    lookup: impl Fn(&str) -> Option<OsString>,
    cwd: Option<&Path>,
    windows: bool,
) -> PathBuf {
    let home_vars: &[&str] = if windows {
        &["USERPROFILE", "HOME"]
    } else {
        &["HOME", "USERPROFILE"]
    };
    let home = env_first_os_with(home_vars, &lookup).map(PathBuf::from);
    if let Some(dir) = env_first_os_with(DATA_DIR_ENV, &lookup) {
        return expand_home_and_abs_with(Path::new(&dir), home.as_deref(), cwd);
    }
    if windows {
        if let Some(local) = env_first_os_with(&["LOCALAPPDATA"], &lookup) {
            return PathBuf::from(local).join("OpenSciDesk");
        }
        if let Some(profile) = env_first_os_with(&["USERPROFILE"], &lookup) {
            return PathBuf::from(profile)
                .join("AppData")
                .join("Local")
                .join("OpenSciDesk");
        }
        return std::env::temp_dir().join("OpenSciDesk");
    }
    match env_first_os_with(&["HOME"], &lookup) {
        Some(home) => PathBuf::from(home).join(".openscidesk"),
        None => std::env::temp_dir().join(".openscidesk"),
    }
}

/// Testable variant of [`resolve_data_dir`].
#[cfg(test)]
pub fn resolve_data_dir_with(lookup: impl Fn(&str) -> Option<String>, windows: bool) -> PathBuf {
    resolve_data_dir_os_with(|name| lookup(name).map(OsString::from), None, windows)
}

/// Map a bind host to the host a local client should connect to.
pub fn client_host_for(bind_host: &str) -> String {
    match bind_host.trim() {
        "0.0.0.0" | "" => "127.0.0.1".to_string(),
        "::" | "[::]" => "::1".to_string(),
        other => other.trim_start_matches('[').trim_end_matches(']').to_string(),
    }
}

/// Resolve `(bind_host, client_host)` from the environment.
pub fn resolve_hosts() -> (String, String) {
    resolve_hosts_with(|name| std::env::var(name).ok())
}

/// Testable variant of [`resolve_hosts`].
pub fn resolve_hosts_with(lookup: impl Fn(&str) -> Option<String>) -> (String, String) {
    let bind = env_first_with(HOST_ENV, lookup).unwrap_or_else(|| DEFAULT_HOST.to_string());
    let client = client_host_for(&bind);
    (bind, client)
}

/// Parse a TCP port in `1..=65535`.
pub fn parse_port(text: &str) -> Option<u16> {
    match text.trim().parse::<u32>() {
        Ok(port) if (1..=65535).contains(&port) => Some(port as u16),
        _ => None,
    }
}

/// Testable variant of preferred-port resolution from the environment.
#[cfg(test)]
pub fn resolve_preferred_port_with(lookup: impl Fn(&str) -> Option<String>) -> u16 {
    env_first_with(PORT_ENV, lookup)
        .and_then(|value| parse_port(&value))
        .unwrap_or(DEFAULT_PORT)
}

/// Last successfully used server port persisted in `<data_dir>/runtime.json`.
pub fn read_last_port(data_dir: &Path) -> Option<u16> {
    let text = std::fs::read_to_string(data_dir.join("runtime.json")).ok()?;
    let value: serde_json::Value = serde_json::from_str(&text).ok()?;
    let port = value.get("port")?.as_u64()?;
    u16::try_from(port).ok().filter(|p| *p != 0)
}

/// Persist the last good server port so the WebView origin stays stable.
pub fn save_last_port(data_dir: &Path, port: u16) {
    if port == 0 {
        return;
    }
    let path = data_dir.join("runtime.json");
    let body = serde_json::json!({"port": port});
    let Ok(mut text) = serde_json::to_string_pretty(&body) else {
        return;
    };
    text.push('\n');
    let _ = write_file_atomic(&path, text.as_bytes());
}

/// Version of the packaged app (from `VERSION` when present, else the crate).
pub fn app_version(app_dir: &Path) -> String {
    for candidate in [
        app_dir.join("VERSION"),
        app_dir.parent().map(|p| p.join("Resources").join("VERSION")).unwrap_or_default(),
    ] {
        if let Ok(text) = std::fs::read_to_string(candidate) {
            let text = text.trim();
            if !text.is_empty() {
                return text.to_string();
            }
        }
    }
    env!("CARGO_PKG_VERSION").to_string()
}

/// Merge an existing `NO_PROXY` value with the loopback hosts the launcher
/// always needs to bypass.
pub fn merge_no_proxy(existing: Option<&str>) -> String {
    let mut entries: Vec<String> = vec!["127.0.0.1".into(), "localhost".into(), "::1".into()];
    for entry in existing.unwrap_or("").split(',') {
        let entry = entry.trim();
        if !entry.is_empty() && !entries.iter().any(|e| e.eq_ignore_ascii_case(entry)) {
            entries.push(entry.to_string());
        }
    }
    entries.join(",")
}

#[cfg(any(target_os = "linux", target_os = "macos", test))]
fn is_truthy_env(value: &str) -> bool {
    matches!(
        value.trim().to_ascii_lowercase().as_str(),
        "1" | "true" | "yes" | "on"
    )
}

/// Build `http://<host>:<port>/?token=<token>` directly from `access-token`
/// without spawning Python. Returns `None` when team mode is active or the
/// token file is missing/unusable so callers fall back to `openscidesk url`.
#[cfg(any(target_os = "linux", target_os = "macos", test))]
pub fn build_direct_launch_url(data_dir: &Path, client_host: &str, port: u16) -> Option<String> {
    build_direct_launch_url_with(data_dir, client_host, port, |name| std::env::var(name).ok())
}

#[cfg(any(target_os = "linux", target_os = "macos", test))]
pub fn build_direct_launch_url_with(
    data_dir: &Path,
    client_host: &str,
    port: u16,
    lookup: impl Fn(&str) -> Option<String>,
) -> Option<String> {
    if lookup("OPENAI4S_TEAM_MODE")
        .as_deref()
        .is_some_and(is_truthy_env)
    {
        return None;
    }
    if let Ok(text) = std::fs::read_to_string(data_dir.join("daemon.json")) {
        if let Ok(value) = serde_json::from_str::<serde_json::Value>(&text) {
            if value.get("team_mode").and_then(serde_json::Value::as_bool) == Some(true) {
                return None;
            }
        }
    }
    let token = std::fs::read_to_string(data_dir.join("access-token")).ok()?;
    let token = token.trim();
    if token.is_empty() || token.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return None;
    }
    Some(format!(
        "http://{}:{port}/?token={token}",
        crate::url_policy::url_host(client_host)
    ))
}

/// Wait until `port` on `bind_host` (wildcard normalized to loopback) can be bound.
pub fn wait_port_free_on(bind_host: &str, port: u16, timeout: Duration) -> bool {
    if port == 0 {
        return false;
    }
    let host = client_host_for(bind_host);
    let deadline = Instant::now() + timeout;
    let mut sleep = Duration::from_millis(5);
    loop {
        if TcpListener::bind((host.as_str(), port)).is_ok() {
            return true;
        }
        let now = Instant::now();
        if now >= deadline {
            return false;
        }
        std::thread::sleep(sleep.min(deadline.saturating_duration_since(now)));
        sleep = (sleep * 2).min(Duration::from_millis(40));
    }
}

/// Wait until IPv4 loopback `port` can be bound again after stopping a stale server.
#[cfg(test)]
pub fn wait_port_free(port: u16, timeout: Duration) -> bool {
    wait_port_free_on("127.0.0.1", port, timeout)
}

/// Return `preferred` if it is free on `bind_host`, otherwise an OS-assigned
/// free port on that interface (or `preferred` if even that fails).
pub fn allocate_port(bind_host: &str, preferred: u16) -> u16 {
    let host = client_host_for(bind_host);
    if preferred != 0 && TcpListener::bind((host.as_str(), preferred)).is_ok() {
        return preferred;
    }
    TcpListener::bind((host.as_str(), 0))
        .and_then(|listener| listener.local_addr())
        .map(|addr| addr.port())
        .unwrap_or(preferred)
}

/// Return `preferred` if it is free on the IPv4 loopback, otherwise an
/// OS-assigned free port (or `preferred` if even that fails).
#[cfg(test)]
pub fn allocate_loopback_port(preferred: u16) -> u16 {
    allocate_port("127.0.0.1", preferred)
}

/// True when an HTTP status line reports `200`.
pub fn is_http_ok_status_line(line: &str) -> bool {
    let line = line.trim();
    let mut parts = line.split_whitespace();
    matches!(
        (parts.next(), parts.next()),
        (Some(version), Some("200")) if version.starts_with("HTTP/1.")
    )
}

/// True when the launcher should export `OPENSCIDESK_SLIM_RUNTIME=1`, i.e. the
/// user has not set the variable explicitly.
pub fn should_set_slim_runtime() -> bool {
    std::env::var_os(SLIM_RUNTIME_ENV).is_none()
}

/// Value to forward for `OPENSCIDESK_SLIM_RUNTIME`: the user's explicit value
/// when present, otherwise `"1"`.
pub fn slim_runtime_value() -> String {
    if should_set_slim_runtime() {
        "1".to_string()
    } else {
        std::env::var(SLIM_RUNTIME_ENV).unwrap_or_else(|_| "1".to_string())
    }
}

/// True when a graphical session is available on Linux.
#[cfg(target_os = "linux")]
pub fn has_graphical_display() -> bool {
    env_first(&["DISPLAY", "WAYLAND_DISPLAY"]).is_some()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;
    use std::thread;

    fn lookup(pairs: &[(&str, &str)]) -> impl Fn(&str) -> Option<String> {
        let map: HashMap<String, String> = pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect();
        move |name| map.get(name).cloned()
    }

    #[test]
    fn env_first_skips_blank_values_and_respects_order() {
        let env = lookup(&[("A", "  "), ("B", " value "), ("C", "other")]);
        assert_eq!(env_first_with(&["A", "B", "C"], &env), Some("value".into()));
        assert_eq!(env_first_with(&["C", "B"], &env), Some("other".into()));
        assert_eq!(env_first_with(&["Z"], &env), None);
    }

    #[test]
    fn data_dir_prefers_openscidesk_then_legacy_env() {
        let env = lookup(&[("OPENSCIDESK_DATA_DIR", "/a"), ("OPENAI4S_DATA_DIR", "/b")]);
        assert_eq!(resolve_data_dir_with(&env, false), PathBuf::from("/a"));
        let env = lookup(&[("OPENAI4S_DATA_DIR", "/b"), ("HOME", "/home/u")]);
        assert_eq!(resolve_data_dir_with(&env, false), PathBuf::from("/b"));
    }

    #[test]
    fn data_dir_platform_fallbacks() {
        let env = lookup(&[("HOME", "/home/u")]);
        assert_eq!(
            resolve_data_dir_with(&env, false),
            PathBuf::from("/home/u/.openscidesk")
        );
        let env = lookup(&[("LOCALAPPDATA", "C:\\Users\\u\\AppData\\Local")]);
        assert_eq!(
            resolve_data_dir_with(&env, true),
            PathBuf::from("C:\\Users\\u\\AppData\\Local").join("OpenSciDesk")
        );
    }

    #[test]
    fn data_dir_expands_tilde_and_makes_relative_absolute() {
        let cwd = Path::new("/work/project");
        let got = resolve_data_dir_os_with(
            |k| match k {
                "OPENSCIDESK_DATA_DIR" => Some(OsString::from("./data")),
                "HOME" => Some(OsString::from("/home/u")),
                _ => None,
            },
            Some(cwd),
            false,
        );
        assert_eq!(got, PathBuf::from("/work/project/./data"));

        let tilde = resolve_data_dir_os_with(
            |k| match k {
                "OPENSCIDESK_DATA_DIR" => Some(OsString::from("~/custom-osd")),
                "HOME" => Some(OsString::from("/home/u")),
                _ => None,
            },
            Some(cwd),
            false,
        );
        assert_eq!(tilde, PathBuf::from("/home/u/custom-osd"));

        let bare_tilde = resolve_data_dir_os_with(
            |k| match k {
                "OPENSCIDESK_DATA_DIR" => Some(OsString::from("~")),
                "HOME" => Some(OsString::from("/home/u")),
                _ => None,
            },
            Some(cwd),
            false,
        );
        assert_eq!(bare_tilde, PathBuf::from("/home/u"));
    }

    #[cfg(unix)]
    #[test]
    fn data_dir_preserves_non_utf8_home() {
        use std::os::unix::ffi::OsStringExt;
        let raw_home = OsString::from_vec(b"/home/u-\xff".to_vec());
        let expected = PathBuf::from(&raw_home).join(".openscidesk");
        let got = resolve_data_dir_os_with(
            |k| (k == "HOME").then(|| raw_home.clone()),
            None,
            false,
        );
        assert_eq!(got, expected);
    }

    #[test]
    fn hosts_map_wildcards_to_loopback_clients() {
        assert_eq!(
            resolve_hosts_with(lookup(&[])),
            ("127.0.0.1".to_string(), "127.0.0.1".to_string())
        );
        assert_eq!(
            resolve_hosts_with(lookup(&[("OPENAI4S_HOST", "0.0.0.0")])),
            ("0.0.0.0".to_string(), "127.0.0.1".to_string())
        );
        assert_eq!(
            resolve_hosts_with(lookup(&[("OPENSCIDESK_HOST", "::"), ("OPENAI4S_HOST", "x")])),
            ("::".to_string(), "::1".to_string())
        );
        assert_eq!(client_host_for("localhost"), "localhost");
        assert_eq!(client_host_for("[::1]"), "::1");
    }

    #[test]
    fn port_parsing_bounds() {
        assert_eq!(parse_port("8761"), Some(8761));
        assert_eq!(parse_port(" 65535 "), Some(65535));
        assert_eq!(parse_port("0"), None);
        assert_eq!(parse_port("65536"), None);
        assert_eq!(parse_port("abc"), None);
        assert_eq!(resolve_preferred_port_with(lookup(&[])), DEFAULT_PORT);
        assert_eq!(
            resolve_preferred_port_with(lookup(&[("OPENSCIDESK_PORT", "bad"), ("OPENAI4S_PORT", "9000")])),
            DEFAULT_PORT,
            "first non-empty value wins even when invalid"
        );
        assert_eq!(
            resolve_preferred_port_with(lookup(&[("OPENAI4S_PORT", "9000")])),
            9000
        );
    }

    #[test]
    fn allocate_port_falls_back_when_taken() {
        let held = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let taken = held.local_addr().unwrap().port();
        let got = allocate_loopback_port(taken);
        assert_ne!(got, taken);
        assert_ne!(got, 0);
        drop(held);
    }

    #[test]
    fn status_line_detection() {
        assert!(is_http_ok_status_line("HTTP/1.1 200 OK"));
        assert!(is_http_ok_status_line("HTTP/1.0 200"));
        assert!(!is_http_ok_status_line("HTTP/1.1 503 Service Unavailable"));
        assert!(!is_http_ok_status_line("HTTP/1.1 2000 Weird"));
        assert!(!is_http_ok_status_line(""));
    }

    #[test]
    fn atomic_write_and_lock_unpoisoned() {
        let tmp = crate::manifest::test_support::TempDir::new("atomic");
        let path = tmp.path().join("nested").join("state.json");
        write_file_atomic(&path, b"{\"ok\":true}\n").unwrap();
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "{\"ok\":true}\n");
        let entries: Vec<_> = std::fs::read_dir(path.parent().unwrap())
            .unwrap()
            .filter_map(Result::ok)
            .collect();
        assert_eq!(entries.len(), 1);

        let mutex = std::sync::Arc::new(Mutex::new(1u32));
        let m2 = mutex.clone();
        let _ = thread::spawn(move || {
            let mut g = m2.lock().unwrap();
            *g = 42;
            panic!("poison test");
        })
        .join();
        assert_eq!(*lock_unpoisoned(&mutex), 42);
    }

    #[test]
    fn allocate_port_respects_taken_ports() {
        let held = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let taken = held.local_addr().unwrap().port();
        let got = allocate_port("0.0.0.0", taken);
        assert_ne!(got, taken);
        assert_ne!(got, 0);
        drop(held);
    }

    #[test]
    fn last_good_port_roundtrip() {
        let tmp = std::env::temp_dir().join(format!("openscidesk-port-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);
        std::fs::create_dir_all(&tmp).unwrap();
        assert_eq!(read_last_port(&tmp), None);
        save_last_port(&tmp, 8761);
        assert_eq!(read_last_port(&tmp), Some(8761));
        std::fs::write(tmp.join("runtime.json"), "not json").unwrap();
        assert_eq!(read_last_port(&tmp), None);
        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn verbatim_prefix_is_removed() {
        assert_eq!(
            strip_verbatim_prefix(Path::new(r"\\?\C:\Apps\OpenSciDesk")),
            PathBuf::from(r"C:\Apps\OpenSciDesk")
        );
        assert_eq!(
            strip_verbatim_prefix(Path::new(r"\\?\UNC\server\share")),
            PathBuf::from(r"\\server\share")
        );
        assert_eq!(strip_verbatim_prefix(Path::new("/opt/x")), PathBuf::from("/opt/x"));
    }

    #[test]
    fn direct_launch_url_reads_token_and_respects_team_mode() {
        let tmp = crate::manifest::test_support::TempDir::new("direct-url");
        let dir = tmp.path();
        assert_eq!(build_direct_launch_url_with(dir, "127.0.0.1", 8760, |_| None), None);

        std::fs::write(dir.join("access-token"), "tok_abc123\n").unwrap();
        assert_eq!(
            build_direct_launch_url_with(dir, "127.0.0.1", 8760, |_| None).as_deref(),
            Some("http://127.0.0.1:8760/?token=tok_abc123")
        );
        assert_eq!(
            build_direct_launch_url_with(dir, "::1", 9001, |_| None).as_deref(),
            Some("http://[::1]:9001/?token=tok_abc123")
        );
        assert_eq!(
            build_direct_launch_url_with(dir, "127.0.0.1", 8760, |k| {
                (k == "OPENAI4S_TEAM_MODE").then(|| "1".to_string())
            }),
            None
        );

        std::fs::write(dir.join("daemon.json"), r#"{"team_mode": false}"#).unwrap();
        assert_eq!(
            build_direct_launch_url_with(dir, "127.0.0.1", 8760, |_| None).as_deref(),
            Some("http://127.0.0.1:8760/?token=tok_abc123")
        );
        std::fs::write(dir.join("daemon.json"), r#"{"team_mode": true}"#).unwrap();
        assert_eq!(build_direct_launch_url_with(dir, "127.0.0.1", 8760, |_| None), None);

        std::fs::remove_file(dir.join("daemon.json")).unwrap();
        std::fs::write(dir.join("access-token"), "bad token\n").unwrap();
        assert_eq!(build_direct_launch_url_with(dir, "127.0.0.1", 8760, |_| None), None);
    }

    #[test]
    fn wait_port_free_succeeds_after_listener_drops() {
        let held = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = held.local_addr().unwrap().port();
        assert!(!wait_port_free(port, Duration::from_millis(80)));
        let releaser = thread::spawn(move || {
            thread::sleep(Duration::from_millis(60));
            drop(held);
        });
        assert!(wait_port_free(port, Duration::from_secs(1)));
        releaser.join().unwrap();
    }

    #[test]
    fn merge_no_proxy_deduplicates_loopback_hosts() {
        assert_eq!(
            merge_no_proxy(Some("LOCALHOST, .corp.local , 127.0.0.1, ::1, internal")),
            "127.0.0.1,localhost,::1,.corp.local,internal"
        );
        assert_eq!(merge_no_proxy(None), "127.0.0.1,localhost,::1");
    }
}
