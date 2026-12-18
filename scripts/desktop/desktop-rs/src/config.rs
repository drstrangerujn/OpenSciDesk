//! Launcher configuration shared by every platform: directories, host/port
//! resolution, loopback port allocation and a dependency-free `/health` probe.

#[cfg(test)]
use std::io::{Read, Write};
#[cfg(test)]
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::net::TcpListener;
use std::path::{Path, PathBuf};
#[cfg(test)]
use std::time::Duration;

/// Port used when neither `OPENSCIDESK_PORT` nor `OPENAI4S_PORT` is set.
pub const DEFAULT_PORT: u16 = 8760;
/// Host used when neither `OPENSCIDESK_HOST` nor `OPENAI4S_HOST` is set.
pub const DEFAULT_HOST: &str = "127.0.0.1";
/// Environment variable that toggles the slim Python runtime.
pub const SLIM_RUNTIME_ENV: &str = "OPENSCIDESK_SLIM_RUNTIME";

const DATA_DIR_ENV: &[&str] = &["OPENSCIDESK_DATA_DIR", "OPENAI4S_DATA_DIR"];
const HOST_ENV: &[&str] = &["OPENSCIDESK_HOST", "OPENAI4S_HOST"];
const PORT_ENV: &[&str] = &["OPENSCIDESK_PORT", "OPENAI4S_PORT"];
#[cfg(test)]
const HEALTH_CONNECT_TIMEOUT: Duration = Duration::from_millis(200);
#[cfg(test)]
const HEALTH_READ_TIMEOUT: Duration = Duration::from_secs(2);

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

/// Resolve the per-user data directory.
pub fn resolve_data_dir() -> PathBuf {
    resolve_data_dir_with(|name| std::env::var(name).ok(), cfg!(windows))
}

/// Testable variant of [`resolve_data_dir`].
pub fn resolve_data_dir_with(lookup: impl Fn(&str) -> Option<String>, windows: bool) -> PathBuf {
    if let Some(dir) = env_first_with(DATA_DIR_ENV, &lookup) {
        return PathBuf::from(dir);
    }
    if windows {
        if let Some(local) = env_first_with(&["LOCALAPPDATA"], &lookup) {
            return PathBuf::from(local).join("OpenSciDesk");
        }
        if let Some(profile) = env_first_with(&["USERPROFILE"], &lookup) {
            return PathBuf::from(profile)
                .join("AppData")
                .join("Local")
                .join("OpenSciDesk");
        }
        return std::env::temp_dir().join("OpenSciDesk");
    }
    match env_first_with(&["HOME"], &lookup) {
        Some(home) => PathBuf::from(home).join(".openscidesk"),
        None => std::env::temp_dir().join(".openscidesk"),
    }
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
    let _ = std::fs::create_dir_all(data_dir);
    let path = data_dir.join("runtime.json");
    let body = serde_json::json!({"port": port});
    let Ok(text) = serde_json::to_string_pretty(&body) else {
        return;
    };
    let tmp = data_dir.join("runtime.json.tmp");
    if std::fs::write(&tmp, text + "\n").is_ok() {
        let _ = std::fs::rename(&tmp, &path);
    }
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

/// Return `preferred` if it is free on the IPv4 loopback, otherwise an
/// OS-assigned free port (or `preferred` if even that fails).
pub fn allocate_loopback_port(preferred: u16) -> u16 {
    if preferred != 0 && TcpListener::bind(("127.0.0.1", preferred)).is_ok() {
        return preferred;
    }
    TcpListener::bind(("127.0.0.1", 0))
        .and_then(|listener| listener.local_addr())
        .map(|addr| addr.port())
        .unwrap_or(preferred)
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

/// Pure-stdlib `GET /health` probe that succeeds only on an HTTP 200 answer.
#[cfg(test)]
pub fn probe_http_health(host: &str, port: u16) -> bool {
    let host = host.trim().trim_start_matches('[').trim_end_matches(']');
    let addrs: Vec<SocketAddr> = match (host, port).to_socket_addrs() {
        Ok(addrs) => addrs.collect(),
        Err(_) => return false,
    };
    addrs.iter().any(probe_addr)
}

#[cfg(test)]
fn probe_addr(addr: &SocketAddr) -> bool {
    let Ok(mut stream) = TcpStream::connect_timeout(addr, HEALTH_CONNECT_TIMEOUT) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(HEALTH_READ_TIMEOUT));
    let _ = stream.set_write_timeout(Some(HEALTH_READ_TIMEOUT));
    let request = b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n";
    if stream.write_all(request).is_err() {
        return false;
    }
    let mut buf = [0u8; 256];
    let mut received = Vec::new();
    while !received.contains(&b'\n') && received.len() < 1024 {
        match stream.read(&mut buf) {
            Ok(0) | Err(_) => break,
            Ok(n) => received.extend_from_slice(&buf[..n]),
        }
    }
    let text = String::from_utf8_lossy(&received);
    text.lines().next().is_some_and(is_http_ok_status_line)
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

    fn serve_once(response: &'static str) -> u16 {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buf = [0u8; 512];
                let n = stream.read(&mut buf).unwrap_or(0);
                let request = String::from_utf8_lossy(&buf[..n]).to_string();
                assert!(request.starts_with("GET /health HTTP/1.1\r\n"));
                let _ = stream.write_all(response.as_bytes());
            }
        });
        port
    }

    #[test]
    fn health_probe_accepts_200_and_rejects_others() {
        let ok = serve_once("HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok");
        assert!(probe_http_health("127.0.0.1", ok));
        let bad = serve_once("HTTP/1.1 500 Internal Server Error\r\n\r\n");
        assert!(!probe_http_health("127.0.0.1", bad));
    }

    #[test]
    fn health_probe_fails_on_closed_port() {
        let port = {
            let l = TcpListener::bind(("127.0.0.1", 0)).unwrap();
            l.local_addr().unwrap().port()
        };
        assert!(!probe_http_health("127.0.0.1", port));
    }

    #[test]
    fn health_probe_fast_fail_on_closed_port() {
        let port = {
            let l = TcpListener::bind(("127.0.0.1", 0)).unwrap();
            l.local_addr().unwrap().port()
        };
        let start = std::time::Instant::now();
        assert!(!probe_http_health("127.0.0.1", port));
        assert!(
            start.elapsed() < Duration::from_millis(300),
            "probe took {:?}",
            start.elapsed()
        );
        let expected = crate::health::HealthIdentity::expected("0.4.0", Some("n"));
        let start = std::time::Instant::now();
        assert!(!crate::health::probe_identity("127.0.0.1", port, &expected));
        assert!(start.elapsed() < Duration::from_millis(300));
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
}
