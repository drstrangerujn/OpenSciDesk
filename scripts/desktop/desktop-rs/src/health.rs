//! Server identity probing and startup polling helpers.
//!
//! The launcher only reuses a server when `/health` answers JSON with
//! `status == "ok"` and any identity fields the server reports match this
//! launcher's expectations.

use serde_json::Value;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// Connect timeout for loopback health probes.
pub const CONNECT_TIMEOUT: Duration = Duration::from_millis(200);
/// Read/write timeout for loopback health probes.
pub const READ_TIMEOUT: Duration = Duration::from_secs(2);
/// Name reported by the OpenSciDesk server in `/health`.
pub const APP_ID: &str = "openscidesk";

/// Identity fields reported by a server's `/health` endpoint.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct HealthIdentity {
    pub app: Option<String>,
    pub version: Option<String>,
    pub nonce: Option<String>,
}

impl HealthIdentity {
    /// Expected identity for a server launched by this shell.
    pub fn expected(version: impl Into<String>, nonce: Option<&str>) -> Self {
        Self {
            app: Some(APP_ID.to_string()),
            version: Some(version.into()),
            nonce: nonce.map(str::to_string),
        }
    }

}

/// Result of probing a loopback port.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HealthProbeResult {
    Healthy(HealthIdentity),
    VersionMismatch(HealthIdentity),
    Foreign,
    Unreachable,
}

/// Parse a `/health` JSON body. Returns `None` for non-JSON bodies, missing
/// `status`, non-`ok` status or malformed identity fields.
pub fn parse_health_identity(body: &str) -> Option<HealthIdentity> {
    let value: Value = serde_json::from_str(body.trim()).ok()?;
    let object = value.as_object()?;
    if object.get("status").and_then(Value::as_str) != Some("ok") {
        return None;
    }
    let field = |name: &str| -> Option<Option<String>> {
        match object.get(name) {
            None | Some(Value::Null) => Some(None),
            Some(Value::String(text)) => Some(Some(text.clone())),
            Some(_) => None,
        }
    };
    Some(HealthIdentity {
        app: field("app")?,
        version: field("version")?,
        nonce: field("nonce")?,
    })
}

/// Generate a fresh launch nonce for `OPENSCIDESK_LAUNCH_NONCE`.
pub fn generate_nonce() -> String {
    static COUNTER: AtomicU64 = AtomicU64::new(0);
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos() as u64)
        .unwrap_or(0);
    let pid = std::process::id() as u64;
    let seq = COUNTER.fetch_add(1, Ordering::Relaxed);
    let mut x = nanos ^ (pid << 32) ^ (seq.wrapping_mul(0x9E37_79B9_7F4A_7C15));
    x ^= x >> 33;
    x = x.wrapping_mul(0xff51_afd7_ed55_8ccd);
    x ^= x >> 33;
    x = x.wrapping_mul(0xc4ce_b9fe_1a85_ec53);
    x ^= x >> 33;
    format!("{x:016x}{:08x}", pid as u32)
}

fn read_http_body(stream: &mut TcpStream) -> Option<String> {
    let mut received = Vec::new();
    let mut buf = [0u8; 4096];
    loop {
        if received.len() >= 128 * 1024 {
            break;
        }
        match stream.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => received.extend_from_slice(&buf[..n]),
            Err(_) => break,
        }
        if let Some(header_end) = find_header_end(&received) {
            if let Some(length) = content_length(&received[..header_end]) {
                if received.len() >= header_end + length {
                    break;
                }
            }
        }
    }
    let text = String::from_utf8_lossy(&received);
    let status_line = text.lines().next().unwrap_or("");
    if !crate::config::is_http_ok_status_line(status_line) {
        return None;
    }
    let header_end = find_header_end(&received)?;
    let body_start = if received[header_end..].starts_with(b"\r\n\r\n") {
        header_end + 4
    } else {
        header_end + 2
    };
    Some(String::from_utf8_lossy(&received[body_start..]).into_owned())
}

fn find_header_end(bytes: &[u8]) -> Option<usize> {
    bytes
        .windows(4)
        .position(|w| w == b"\r\n\r\n")
        .or_else(|| bytes.windows(2).position(|w| w == b"\n\n"))
}

fn content_length(headers: &[u8]) -> Option<usize> {
    let text = String::from_utf8_lossy(headers);
    for line in text.lines().skip(1) {
        let Some((name, value)) = line.split_once(':') else {
            continue;
        };
        if name.trim().eq_ignore_ascii_case("content-length") {
            return value.trim().parse::<usize>().ok();
        }
    }
    None
}

fn fetch_health_body(host: &str, port: u16) -> Option<String> {
    let host = host.trim().trim_start_matches('[').trim_end_matches(']');
    let addrs: Vec<SocketAddr> = (host, port).to_socket_addrs().ok()?.collect();
    for addr in addrs {
        let Ok(mut stream) = TcpStream::connect_timeout(&addr, CONNECT_TIMEOUT) else {
            continue;
        };
        let _ = stream.set_read_timeout(Some(READ_TIMEOUT));
        let _ = stream.set_write_timeout(Some(READ_TIMEOUT));
        let request = format!(
            "GET /health HTTP/1.1\r\nHost: {}:{}\r\nConnection: close\r\n\r\n",
            crate::url_policy::url_host(host),
            port
        );
        if stream.write_all(request.as_bytes()).is_err() {
            continue;
        }
        if let Some(body) = read_http_body(&mut stream) {
            return Some(body);
        }
    }
    None
}

/// Probe `/health` and classify the response against `expected`.
pub fn classify_identity(host: &str, port: u16, expected: &HealthIdentity) -> HealthProbeResult {
    let Some(body) = fetch_health_body(host, port) else {
        return HealthProbeResult::Unreachable;
    };
    let Some(identity) = parse_health_identity(&body) else {
        return HealthProbeResult::Foreign;
    };
    if let (Some(actual), Some(want)) = (&identity.app, &expected.app) {
        if !actual.eq_ignore_ascii_case(want) {
            return HealthProbeResult::Foreign;
        }
    }
    if let (Some(actual), Some(want)) = (&identity.version, &expected.version) {
        if actual != want {
            return HealthProbeResult::VersionMismatch(identity);
        }
    }
    if let (Some(actual), Some(want)) = (&identity.nonce, &expected.nonce) {
        if actual != want {
            return HealthProbeResult::VersionMismatch(identity);
        }
    }
    HealthProbeResult::Healthy(identity)
}

/// True when `/health` reports a matching OpenSciDesk identity.
pub fn probe_identity(host: &str, port: u16, expected: &HealthIdentity) -> bool {
    matches!(
        classify_identity(host, port, expected),
        HealthProbeResult::Healthy(_)
    )
}

/// Polling cadence: fast for the first two seconds, then a gentler cadence.
pub fn poll_interval(elapsed: Duration) -> Duration {
    if elapsed < Duration::from_secs(2) {
        Duration::from_millis(50)
    } else {
        Duration::from_millis(250)
    }
}

/// Deadline that extends while the child is alive and its log is growing.
#[derive(Debug, Clone)]
pub struct ProgressDeadline {
    base: Duration,
    deadline: Instant,
    hard_deadline: Instant,
    last_log_size: u64,
}

impl ProgressDeadline {
    pub fn new(base: Duration, hard: Duration) -> Self {
        let now = Instant::now();
        Self {
            base,
            deadline: now + base,
            hard_deadline: now + hard,
            last_log_size: 0,
        }
    }

    /// Returns true when the deadline has passed. Call periodically with the
    /// current log size; growth extends the deadline up to the hard cap.
    pub fn expired(&mut self, now: Instant, log_size: u64) -> bool {
        if log_size > self.last_log_size {
            self.last_log_size = log_size;
            let candidate = now + self.base;
            if candidate > self.deadline && candidate <= self.hard_deadline {
                self.deadline = candidate;
            }
        }
        now >= self.deadline
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;
    use std::thread;

    fn expected() -> HealthIdentity {
        HealthIdentity::expected("0.5.0", Some("n-1"))
    }

    fn serve_once(response: &'static str) -> u16 {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buf = [0u8; 512];
                let _ = stream.read(&mut buf);
                let _ = stream.write_all(response.as_bytes());
            }
        });
        port
    }

    #[test]
    fn health_identity_parses_and_rejects_foreign_or_version_mismatch() {
        assert_eq!(
            parse_health_identity(r#"{"status":"ok","model":"x"}"#),
            Some(HealthIdentity::default())
        );
        assert_eq!(
            parse_health_identity(r#"{"status":"ok","app":"openscidesk","version":"0.5.0","nonce":"n-1"}"#),
            Some(HealthIdentity {
                app: Some("openscidesk".into()),
                version: Some("0.5.0".into()),
                nonce: Some("n-1".into()),
            })
        );
        assert!(parse_health_identity("<html>200 OK</html>").is_none());
        assert!(parse_health_identity(r#"{"status":"error"}"#).is_none());
        assert!(parse_health_identity(r#"{"status":"ok","version":5}"#).is_none());

        let good = "HTTP/1.1 200 OK\r\nContent-Length: 71\r\n\r\n{\"status\":\"ok\",\"app\":\"openscidesk\",\"version\":\"0.5.0\",\"nonce\":\"n-1\"}";
        assert!(probe_identity("127.0.0.1", serve_once(good), &expected()));

        let old = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{\"status\":\"ok\",\"app\":\"openscidesk\",\"version\":\"0.4.0\"}";
        assert!(!probe_identity("127.0.0.1", serve_once(old), &expected()));
        assert!(matches!(
            classify_identity("127.0.0.1", serve_once(old), &expected()),
            HealthProbeResult::VersionMismatch(_)
        ));

        let wrong_app = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{\"status\":\"ok\",\"app\":\"other\",\"version\":\"0.5.0\"}";
        assert!(!probe_identity("127.0.0.1", serve_once(wrong_app), &expected()));

        let wrong_nonce = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{\"status\":\"ok\",\"app\":\"openscidesk\",\"version\":\"0.5.0\",\"nonce\":\"other\"}";
        assert!(!probe_identity("127.0.0.1", serve_once(wrong_nonce), &expected()));

        let html = "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n\r\n<html>hello</html>";
        assert!(!probe_identity("127.0.0.1", serve_once(html), &expected()));
    }

    #[test]
    fn progress_deadline_extends_on_log_growth() {
        let base = Duration::from_secs(1);
        let mut deadline = ProgressDeadline::new(base, Duration::from_secs(4));
        let now = Instant::now();
        assert!(!deadline.expired(now, 0));
        assert!(!deadline.expired(now + Duration::from_millis(900), 10));
        // Growth near the deadline pushes it out.
        assert!(!deadline.expired(now + Duration::from_millis(900), 20));
        assert!(!deadline.expired(now + Duration::from_millis(1500), 20));
        // Hard cap still applies without growth.
        assert!(deadline.expired(now + Duration::from_secs(6), 20));
    }

    #[test]
    fn poll_cadence_is_adaptive() {
        assert_eq!(poll_interval(Duration::from_millis(500)), Duration::from_millis(50));
        assert_eq!(poll_interval(Duration::from_millis(1999)), Duration::from_millis(50));
        assert_eq!(poll_interval(Duration::from_millis(2000)), Duration::from_millis(250));
        assert_eq!(poll_interval(Duration::from_secs(30)), Duration::from_millis(250));
    }
}
