//! Server identity probing and startup polling helpers.
//!
//! The launcher only reuses a server when `/v2/health` answers JSON with
//! `status == "ok"` and any identity fields the server reports match this
//! launcher's expectations.

use serde_json::Value;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// Connect timeout for loopback health probes.
pub const CONNECT_TIMEOUT: Duration = Duration::from_millis(200);
/// Connect timeout for background health watchdog probes (more tolerant of wake/CPU spikes).
#[cfg(any(target_os = "windows", target_os = "macos", test))]
pub const WATCHDOG_CONNECT_TIMEOUT: Duration = Duration::from_millis(500);
/// Read/write timeout for loopback health probes.
pub const READ_TIMEOUT: Duration = Duration::from_secs(2);
/// Name reported by the OpenSciDesk server in `/v2/health`.
pub const APP_ID: &str = "openscidesk";

/// Identity fields reported by a server's `/v2/health` endpoint.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct HealthIdentity {
    pub app: Option<String>,
    pub version: Option<String>,
    pub nonce: Option<String>,
    pub boot_id: Option<String>,
}

impl HealthIdentity {
    /// Expected identity for a server launched by this shell.
    pub fn expected(version: impl Into<String>, nonce: Option<&str>) -> Self {
        Self {
            app: Some(APP_ID.to_string()),
            version: Some(version.into()),
            nonce: nonce.map(str::to_string),
            boot_id: None,
        }
    }

    /// Attach an expected `boot_id` observed at startup.
    #[cfg_attr(target_os = "linux", allow(dead_code))]
    pub fn with_boot_id(mut self, boot_id: Option<String>) -> Self {
        self.boot_id = boot_id;
        self
    }
}

/// Result of probing a loopback port's `/v2/health` endpoint.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HealthProbeResult {
    Healthy(HealthIdentity),
    VersionMismatch(HealthIdentity),
    Foreign,
    TimedOut,
    Unreachable,
}

/// Result of probing `/v2/ready`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReadyState {
    Ready,
    Recovering,
    Unreachable,
}

/// Parse a `/v2/health` JSON body. Returns `None` for non-JSON bodies, missing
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
        boot_id: field("boot_id")?,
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

fn header_body_start(bytes: &[u8], header_end: usize) -> usize {
    if bytes[header_end..].starts_with(b"\r\n\r\n") {
        header_end + 4
    } else {
        header_end + 2
    }
}

fn trim_ascii_bytes(mut bytes: &[u8]) -> &[u8] {
    while let Some((first, rest)) = bytes.split_first() {
        if first.is_ascii_whitespace() {
            bytes = rest;
        } else {
            break;
        }
    }
    while let Some((last, rest)) = bytes.split_last() {
        if last.is_ascii_whitespace() {
            bytes = rest;
        } else {
            break;
        }
    }
    bytes
}

fn parse_header_value<'a>(headers: &'a [u8], name: &[u8]) -> Option<&'a [u8]> {
    let mut lines = headers.split(|&b| b == b'\n');
    let _status = lines.next()?;
    for line in lines {
        let line = line.strip_suffix(b"\r").unwrap_or(line);
        let Some(colon) = line.iter().position(|&b| b == b':') else {
            continue;
        };
        let key = trim_ascii_bytes(&line[..colon]);
        if key.eq_ignore_ascii_case(name) {
            return Some(trim_ascii_bytes(&line[colon + 1..]));
        }
    }
    None
}

fn parse_content_length(headers: &[u8]) -> Result<Option<usize>, ()> {
    let mut found: Option<usize> = None;
    let mut lines = headers.split(|&b| b == b'\n');
    let _status = lines.next();
    for line in lines {
        let line = line.strip_suffix(b"\r").unwrap_or(line);
        let Some(colon) = line.iter().position(|&b| b == b':') else {
            continue;
        };
        if !trim_ascii_bytes(&line[..colon]).eq_ignore_ascii_case(b"content-length") {
            continue;
        }
        let raw = trim_ascii_bytes(&line[colon + 1..]);
        if raw.is_empty() || !raw.iter().all(u8::is_ascii_digit) {
            return Err(());
        }
        let parsed = std::str::from_utf8(raw)
            .ok()
            .and_then(|s| s.parse::<usize>().ok())
            .ok_or(())?;
        if let Some(prev) = found {
            if prev != parsed {
                return Err(());
            }
        }
        found = Some(parsed);
    }
    Ok(found)
}

fn is_chunked_encoding(headers: &[u8]) -> bool {
    parse_header_value(headers, b"transfer-encoding").is_some_and(|val| {
        val.split(|&b| b == b',')
            .any(|part| trim_ascii_bytes(part).eq_ignore_ascii_case(b"chunked"))
    })
}

fn decode_chunked(body: &[u8]) -> Option<Vec<u8>> {
    let mut out = Vec::new();
    let mut pos = 0usize;
    loop {
        let rest = &body[pos..];
        let line_end = rest.iter().position(|&b| b == b'\n')?;
        let line = rest[..line_end].strip_suffix(b"\r").unwrap_or(&rest[..line_end]);
        let size_hex = line.split(|&b| b == b';').next().unwrap_or(line);
        let size_str = std::str::from_utf8(trim_ascii_bytes(size_hex)).ok()?;
        let size = usize::from_str_radix(size_str, 16).ok()?;
        pos += line_end + 1;
        if size == 0 {
            return Some(out);
        }
        let end = pos.checked_add(size)?;
        if end > body.len() {
            return None;
        }
        out.extend_from_slice(&body[pos..end]);
        pos = end;
        if body[pos..].starts_with(b"\r\n") {
            pos += 2;
        } else if body[pos..].starts_with(b"\n") {
            pos += 1;
        } else {
            return None;
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct HttpResponse {
    pub status: u16,
    pub body: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum HttpFetchError {
    Refused,
    TimedOut,
    BadResponse,
}

fn parse_http_status_code(line: &str) -> Option<u16> {
    let mut parts = line.split_whitespace();
    let version = parts.next()?;
    let code = parts.next()?;
    if !version.starts_with("HTTP/1.") {
        return None;
    }
    code.parse::<u16>().ok()
}

fn read_http_response_with_deadline(
    stream: &mut TcpStream,
    total_timeout: Duration,
) -> Result<HttpResponse, HttpFetchError> {
    let deadline = Instant::now() + total_timeout;
    let mut received = Vec::with_capacity(2048);
    let mut buf = [0u8; 2048];
    let mut header_end: Option<usize> = None;
    let mut body_start = 0usize;
    let mut expected_body_len: Option<usize> = None;
    let mut chunked = false;
    let mut scan_from = 0usize;
    loop {
        if received.len() >= 128 * 1024 {
            break;
        }
        let Some(remaining) = deadline.checked_duration_since(Instant::now()) else {
            return Err(HttpFetchError::TimedOut);
        };
        if remaining.is_zero() {
            return Err(HttpFetchError::TimedOut);
        }
        let _ = stream.set_read_timeout(Some(remaining));
        match stream.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => received.extend_from_slice(&buf[..n]),
            Err(err) if err.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(err)
                if matches!(
                    err.kind(),
                    std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
                ) =>
            {
                return Err(HttpFetchError::TimedOut);
            }
            Err(_) => break,
        }
        if header_end.is_none() {
            if let Some(rel) = find_header_end(&received[scan_from..]) {
                let end = scan_from + rel;
                let start = header_body_start(&received, end);
                header_end = Some(end);
                body_start = start;
                let hdrs = &received[..end];
                expected_body_len =
                    parse_content_length(hdrs).map_err(|()| HttpFetchError::BadResponse)?;
                chunked = expected_body_len.is_none() && is_chunked_encoding(hdrs);
            } else {
                scan_from = received.len().saturating_sub(3);
            }
        }
        if header_end.is_some() {
            if let Some(length) = expected_body_len {
                if received.len() >= body_start.saturating_add(length) {
                    break;
                }
            } else if chunked && decode_chunked(&received[body_start..]).is_some() {
                break;
            }
        }
    }
    let end = header_end.ok_or(HttpFetchError::BadResponse)?;
    let status_line_end = received[..end]
        .iter()
        .position(|&b| b == b'\n')
        .unwrap_or(end);
    let status_line = std::str::from_utf8(&received[..status_line_end])
        .map_err(|_| HttpFetchError::BadResponse)?;
    let status = parse_http_status_code(status_line).ok_or(HttpFetchError::BadResponse)?;
    let raw_body = &received[body_start..];
    let body = if chunked {
        let decoded = decode_chunked(raw_body).ok_or(HttpFetchError::BadResponse)?;
        String::from_utf8_lossy(&decoded).into_owned()
    } else {
        let body_end = match expected_body_len {
            Some(length) => length.min(raw_body.len()),
            None => raw_body.len(),
        };
        String::from_utf8_lossy(&raw_body[..body_end]).into_owned()
    };
    Ok(HttpResponse { status, body })
}

#[cfg(test)]
fn read_http_body_with_deadline(stream: &mut TcpStream, total_timeout: Duration) -> Option<String> {
    read_http_response_with_deadline(stream, total_timeout)
        .ok()
        .filter(|resp| resp.status == 200)
        .map(|resp| resp.body)
}

fn find_header_end(bytes: &[u8]) -> Option<usize> {
    let crlf = bytes.windows(4).position(|w| w == b"\r\n\r\n");
    let lf = bytes.windows(2).position(|w| w == b"\n\n");
    match (crlf, lf) {
        (Some(a), Some(b)) => Some(a.min(b)),
        (a, b) => a.or(b),
    }
}

pub(crate) fn send_http_request(
    host: &str,
    port: u16,
    request: &str,
    connect_timeout: Duration,
    read_timeout: Duration,
) -> Result<HttpResponse, HttpFetchError> {
    let host = host.trim().trim_start_matches('[').trim_end_matches(']');
    let Ok(addrs) = (host, port).to_socket_addrs() else {
        return Err(HttpFetchError::Refused);
    };
    let mut addrs: Vec<SocketAddr> = addrs.collect();
    if addrs.is_empty() {
        return Err(HttpFetchError::Refused);
    }
    // Prefer IPv4 when host is a name like "localhost" so we don't stall on [::1]
    // against an IPv4-only server.
    if !host.contains(':') {
        addrs.sort_by_key(|a| !a.is_ipv4());
    }
    let mut last_err = HttpFetchError::Refused;
    for addr in addrs {
        let mut stream = match TcpStream::connect_timeout(&addr, connect_timeout) {
            Ok(s) => s,
            Err(err) => {
                if err.kind() != std::io::ErrorKind::ConnectionRefused {
                    last_err = HttpFetchError::TimedOut;
                }
                continue;
            }
        };
        let _ = stream.set_nodelay(true);
        let _ = stream.set_read_timeout(Some(read_timeout));
        let _ = stream.set_write_timeout(Some(read_timeout));
        if stream.write_all(request.as_bytes()).is_err() {
            last_err = HttpFetchError::BadResponse;
            continue;
        }
        match read_http_response_with_deadline(&mut stream, read_timeout) {
            Ok(resp) => return Ok(resp),
            Err(err) => last_err = err,
        }
    }
    Err(last_err)
}

fn fetch_health_body_detailed(
    host: &str,
    port: u16,
    connect_timeout: Duration,
) -> Result<String, HttpFetchError> {
    let clean_host = host.trim().trim_start_matches('[').trim_end_matches(']');
    let request = format!(
        "GET /v2/health HTTP/1.1\r\nHost: {}:{}\r\nConnection: close\r\n\r\n",
        crate::url_policy::url_host(clean_host),
        port
    );
    let resp = send_http_request(clean_host, port, &request, connect_timeout, READ_TIMEOUT)?;
    if resp.status == 200 {
        Ok(resp.body)
    } else {
        Err(HttpFetchError::BadResponse)
    }
}

/// Probe `/v2/ready` with an explicit connect timeout.
///
/// Returns `Ready` on `200` with `ready: true`, `Recovering` on `503` (or `200`)
/// with `ready: false`, and `Unreachable` otherwise.
pub fn probe_ready_with_timeout(host: &str, port: u16, connect_timeout: Duration) -> ReadyState {
    let clean_host = host.trim().trim_start_matches('[').trim_end_matches(']');
    let request = format!(
        "GET /v2/ready HTTP/1.1\r\nHost: {}:{}\r\nConnection: close\r\n\r\n",
        crate::url_policy::url_host(clean_host),
        port
    );
    let Ok(resp) = send_http_request(clean_host, port, &request, connect_timeout, READ_TIMEOUT)
    else {
        return ReadyState::Unreachable;
    };
    let Ok(val) = serde_json::from_str::<Value>(resp.body.trim()) else {
        return ReadyState::Unreachable;
    };
    let ready_flag = val.get("ready").and_then(Value::as_bool);
    match (resp.status, ready_flag) {
        (200, Some(true)) => ReadyState::Ready,
        (200 | 503, Some(false)) => ReadyState::Recovering,
        _ => ReadyState::Unreachable,
    }
}

/// Probe `/v2/ready` using the default connect timeout.
pub fn probe_ready(host: &str, port: u16) -> ReadyState {
    probe_ready_with_timeout(host, port, CONNECT_TIMEOUT)
}

/// Outcome of a single watchdog probe distinguishing a dead/refused port from
/// a live server that is busy or timing out.
#[cfg(any(target_os = "windows", target_os = "macos", test))]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WatchdogProbeOutcome {
    Healthy,
    Refused,
    TimedOut,
}

/// Probe `/v2/health` for the watchdog, distinguishing `Healthy`, `Refused`
/// (dead or replaced by another server), and `TimedOut` (alive/busy/unreachable
/// without explicit refusal).
#[cfg(any(target_os = "windows", target_os = "macos", test))]
pub fn probe_watchdog_with_timeout(
    host: &str,
    port: u16,
    expected: &HealthIdentity,
    connect_timeout: Duration,
) -> WatchdogProbeOutcome {
    let body = match fetch_health_body_detailed(host, port, connect_timeout) {
        Ok(body) => body,
        Err(HttpFetchError::Refused | HttpFetchError::BadResponse) => {
            return WatchdogProbeOutcome::Refused;
        }
        Err(HttpFetchError::TimedOut) => return WatchdogProbeOutcome::TimedOut,
    };
    let Some(identity) = parse_health_identity(&body) else {
        return WatchdogProbeOutcome::Refused;
    };
    if let Some(want) = &expected.app {
        match &identity.app {
            Some(actual) if actual.eq_ignore_ascii_case(want) => {}
            _ => return WatchdogProbeOutcome::Refused,
        }
    }
    if let Some(want) = &expected.version {
        match &identity.version {
            Some(actual) if actual == want => {}
            _ => return WatchdogProbeOutcome::Refused,
        }
    }
    if let Some(want) = &expected.nonce {
        match &identity.nonce {
            Some(actual) if actual == want => {}
            _ => return WatchdogProbeOutcome::Refused,
        }
    }
    if let Some(want) = &expected.boot_id {
        match &identity.boot_id {
            Some(actual) if actual == want => {}
            _ => return WatchdogProbeOutcome::Refused,
        }
    }
    WatchdogProbeOutcome::Healthy
}

/// Probe `/v2/health` with an explicit connect timeout and classify the response against `expected`.
pub fn classify_identity_with_timeout(
    host: &str,
    port: u16,
    expected: &HealthIdentity,
    connect_timeout: Duration,
) -> HealthProbeResult {
    let body = match fetch_health_body_detailed(host, port, connect_timeout) {
        Ok(body) => body,
        Err(HttpFetchError::TimedOut) => return HealthProbeResult::TimedOut,
        Err(HttpFetchError::Refused | HttpFetchError::BadResponse) => {
            return HealthProbeResult::Unreachable;
        }
    };
    let Some(identity) = parse_health_identity(&body) else {
        return HealthProbeResult::Foreign;
    };
    if let Some(want) = &expected.app {
        match &identity.app {
            Some(actual) if actual.eq_ignore_ascii_case(want) => {}
            _ => return HealthProbeResult::Foreign,
        }
    }
    if let Some(want) = &expected.version {
        match &identity.version {
            Some(actual) if actual == want => {}
            _ => return HealthProbeResult::VersionMismatch(identity),
        }
    }
    if let Some(want) = &expected.nonce {
        match &identity.nonce {
            Some(actual) if actual == want => {}
            _ => return HealthProbeResult::VersionMismatch(identity),
        }
    }
    if let Some(want) = &expected.boot_id {
        match &identity.boot_id {
            Some(actual) if actual == want => {}
            _ => return HealthProbeResult::VersionMismatch(identity),
        }
    }
    HealthProbeResult::Healthy(identity)
}

/// Probe `/v2/health` and classify the response against `expected`.
pub fn classify_identity(host: &str, port: u16, expected: &HealthIdentity) -> HealthProbeResult {
    classify_identity_with_timeout(host, port, expected, CONNECT_TIMEOUT)
}

/// True when `/health` reports a matching OpenSciDesk identity within `connect_timeout`.
#[cfg(test)]
pub fn probe_identity_with_timeout(
    host: &str,
    port: u16,
    expected: &HealthIdentity,
    connect_timeout: Duration,
) -> bool {
    matches!(
        classify_identity_with_timeout(host, port, expected, connect_timeout),
        HealthProbeResult::Healthy(_)
    )
}

/// True when `/v2/health` reports a matching OpenSciDesk identity.
#[cfg_attr(target_os = "macos", allow(dead_code))]
pub fn probe_identity(host: &str, port: u16, expected: &HealthIdentity) -> bool {
    matches!(
        classify_identity(host, port, expected),
        HealthProbeResult::Healthy(_)
    )
}

/// Verdict returned by [`WatchdogTracker::observe`] / [`WatchdogTracker::observe_probe`].
#[cfg(any(target_os = "windows", target_os = "macos", test))]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WatchdogVerdict {
    Ok,
    TransientFailure(u32),
    /// Server appears alive but `/health` kept timing out; do not auto-kill.
    Slow,
    /// Server answered again after a `Slow` notification.
    Recovered,
    /// Child exited or connection refused repeatedly; safe to auto-restart.
    Lost,
}

/// Consecutive-failure tracker that resets across system sleep/wake or clock jumps
/// and never auto-restarts a live server that is merely timing out.
#[cfg(any(target_os = "windows", target_os = "macos", test))]
#[derive(Debug, Clone)]
pub struct WatchdogTracker {
    threshold: u32,
    consecutive_failures: u32,
    consecutive_timeouts: u32,
    slow_reported: bool,
    last_monotonic: Instant,
    last_wall: SystemTime,
}

#[cfg(any(target_os = "windows", target_os = "macos", test))]
impl WatchdogTracker {
    #[cfg(any(target_os = "windows", target_os = "macos"))]
    pub fn new(threshold: u32) -> Self {
        Self::with_times(threshold, Instant::now(), SystemTime::now())
    }

    pub fn with_times(threshold: u32, now_mono: Instant, now_wall: SystemTime) -> Self {
        Self {
            threshold: threshold.max(1),
            consecutive_failures: 0,
            consecutive_timeouts: 0,
            slow_reported: false,
            last_monotonic: now_mono,
            last_wall: now_wall,
        }
    }

    pub fn observe_probe(
        &mut self,
        outcome: WatchdogProbeOutcome,
        child_alive: Option<bool>,
        now_mono: Instant,
        now_wall: SystemTime,
    ) -> WatchdogVerdict {
        let mono_delta = now_mono.saturating_duration_since(self.last_monotonic);
        let sleep_tolerance = Duration::from_secs(15);
        let slept_or_jumped = if mono_delta > Duration::from_secs(20) {
            true
        } else {
            match now_wall.duration_since(self.last_wall) {
                Ok(wall_delta) => wall_delta > mono_delta.saturating_add(sleep_tolerance),
                Err(err) => err.duration() > sleep_tolerance,
            }
        };
        self.last_monotonic = now_mono;
        self.last_wall = now_wall;

        if slept_or_jumped {
            self.consecutive_failures = 0;
            self.consecutive_timeouts = 0;
            return if outcome == WatchdogProbeOutcome::Healthy {
                let was_slow = self.slow_reported;
                self.slow_reported = false;
                if was_slow {
                    WatchdogVerdict::Recovered
                } else {
                    WatchdogVerdict::Ok
                }
            } else {
                WatchdogVerdict::TransientFailure(0)
            };
        }
        if child_alive == Some(false) {
            return WatchdogVerdict::Lost;
        }
        match outcome {
            WatchdogProbeOutcome::Healthy => {
                self.consecutive_failures = 0;
                self.consecutive_timeouts = 0;
                let was_slow = self.slow_reported;
                self.slow_reported = false;
                if was_slow {
                    WatchdogVerdict::Recovered
                } else {
                    WatchdogVerdict::Ok
                }
            }
            WatchdogProbeOutcome::Refused => {
                self.consecutive_timeouts = 0;
                self.consecutive_failures = self.consecutive_failures.saturating_add(1);
                if self.consecutive_failures >= self.threshold {
                    WatchdogVerdict::Lost
                } else {
                    WatchdogVerdict::TransientFailure(self.consecutive_failures)
                }
            }
            WatchdogProbeOutcome::TimedOut => {
                self.consecutive_failures = 0;
                self.consecutive_timeouts = self.consecutive_timeouts.saturating_add(1);
                if self.consecutive_timeouts >= self.threshold && !self.slow_reported {
                    self.slow_reported = true;
                    WatchdogVerdict::Slow
                } else {
                    WatchdogVerdict::TransientFailure(0)
                }
            }
        }
    }

    #[cfg(test)]
    pub fn observe(&mut self, healthy: bool, now_mono: Instant, now_wall: SystemTime) -> WatchdogVerdict {
        let outcome = if healthy {
            WatchdogProbeOutcome::Healthy
        } else {
            WatchdogProbeOutcome::Refused
        };
        self.observe_probe(outcome, None, now_mono, now_wall)
    }
}

/// Rolling-window budget for automatic backend restarts after `ServerLost`.
#[cfg(any(target_os = "windows", target_os = "macos", test))]
#[derive(Debug, Clone)]
pub struct RecoveryTracker {
    window: Duration,
    last_attempt: Option<Instant>,
}

#[cfg(any(target_os = "windows", target_os = "macos", test))]
impl Default for RecoveryTracker {
    fn default() -> Self {
        Self::new(Duration::from_secs(120))
    }
}

#[cfg(any(target_os = "windows", target_os = "macos", test))]
impl RecoveryTracker {
    pub fn new(window: Duration) -> Self {
        Self {
            window,
            last_attempt: None,
        }
    }

    pub fn try_claim_auto_restart(&mut self, now: Instant) -> bool {
        if let Some(last) = self.last_attempt {
            if now.saturating_duration_since(last) < self.window {
                return false;
            }
        }
        self.last_attempt = Some(now);
        true
    }

    pub fn reset(&mut self) {
        self.last_attempt = None;
    }
}

/// Polling cadence: ultra-fast first 500 ms, fast through 2 s, gentler after.
pub fn poll_interval(elapsed: Duration) -> Duration {
    if elapsed < Duration::from_millis(500) {
        Duration::from_millis(15)
    } else if elapsed < Duration::from_secs(2) {
        Duration::from_millis(50)
    } else {
        Duration::from_millis(200)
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
            parse_health_identity(r#"{"status":"ok","app":"openscidesk","version":"0.5.0","nonce":"n-1","boot_id":"b-7"}"#),
            Some(HealthIdentity {
                app: Some("openscidesk".into()),
                version: Some("0.5.0".into()),
                nonce: Some("n-1".into()),
                boot_id: Some("b-7".into()),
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
        assert_eq!(poll_interval(Duration::from_millis(100)), Duration::from_millis(15));
        assert_eq!(poll_interval(Duration::from_millis(500)), Duration::from_millis(50));
        assert_eq!(poll_interval(Duration::from_millis(1999)), Duration::from_millis(50));
        assert_eq!(poll_interval(Duration::from_millis(2000)), Duration::from_millis(200));
        assert_eq!(poll_interval(Duration::from_secs(30)), Duration::from_millis(200));
    }

    #[test]
    fn rejects_missing_identity_fields_and_decodes_chunked_body() {
        let missing_app = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{\"status\":\"ok\"}";
        assert_eq!(
            classify_identity("127.0.0.1", serve_once(missing_app), &expected()),
            HealthProbeResult::Foreign
        );
        let missing_ver =
            "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{\"status\":\"ok\",\"app\":\"openscidesk\"}";
        assert!(matches!(
            classify_identity("127.0.0.1", serve_once(missing_ver), &expected()),
            HealthProbeResult::VersionMismatch(_)
        ));
        let missing_nonce = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{\"status\":\"ok\",\"app\":\"openscidesk\",\"version\":\"0.5.0\"}";
        assert!(matches!(
            classify_identity("127.0.0.1", serve_once(missing_nonce), &expected()),
            HealthProbeResult::VersionMismatch(_)
        ));
        assert!(probe_identity(
            "127.0.0.1",
            serve_once(missing_nonce),
            &HealthIdentity::expected("0.5.0", None)
        ));
        let chunked = "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n25\r\n{\"status\":\"ok\",\"app\":\"openscidesk\",\"v\r\n1e\r\nersion\":\"0.5.0\",\"nonce\":\"n-1\"}\r\n0\r\n\r\n";
        assert!(probe_identity("127.0.0.1", serve_once(chunked), &expected()));

        // Earliest header terminator wins (LF-only header before CRLFCRLF in body).
        let lf_header = "HTTP/1.1 200 OK\nContent-Type: application/json\n\n{\"status\":\"ok\",\"app\":\"openscidesk\",\"version\":\"0.5.0\",\"nonce\":\"n-1\",\"note\":\"a\\r\\n\\r\\nb\"}";
        assert_eq!(find_header_end(b"HTTP/1.1 200 OK\nX: 1\n\na\r\n\r\nb"), Some(20));
        assert!(probe_identity("127.0.0.1", serve_once(lf_header), &expected()));

        // Conflicting duplicate Content-Length headers are rejected as Foreign.
        let dup_cl = "HTTP/1.1 200 OK\r\nContent-Length: 71\r\nContent-Length: 10\r\n\r\n{\"status\":\"ok\",\"app\":\"openscidesk\",\"version\":\"0.5.0\",\"nonce\":\"n-1\"}";
        assert_eq!(
            classify_identity("127.0.0.1", serve_once(dup_cl), &expected()),
            HealthProbeResult::Unreachable
        );
        assert_eq!(
            parse_content_length(b"HTTP/1.1 200 OK\r\nContent-Length: +5"),
            Err(())
        );
    }

    #[test]
    fn slow_loris_health_response_aborts_at_cumulative_deadline() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut req = [0u8; 256];
                let _ = stream.read(&mut req);
                let _ = stream.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n");
                let _ = stream.flush();
                for _ in 0..8 {
                    thread::sleep(Duration::from_millis(50));
                    if stream.write_all(b"x").is_err() {
                        break;
                    }
                    let _ = stream.flush();
                }
            }
        });
        let mut client = TcpStream::connect(("127.0.0.1", port)).unwrap();
        client.write_all(b"GET /v2/health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n").unwrap();
        let start = Instant::now();
        assert_eq!(read_http_body_with_deadline(&mut client, Duration::from_millis(180)), None);
        assert!(start.elapsed() < Duration::from_millis(350), "took {:?}", start.elapsed());
        server.join().unwrap();
    }

    #[test]
    fn split_packet_health_body_preserves_full_content_length() {
        let body = r#"{"status":"ok","app":"openscidesk","version":"0.5.0","nonce":"n-1"}"#;
        let headers = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n",
            body.len()
        );
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buf = [0u8; 512];
                let _ = stream.read(&mut buf);
                let _ = stream.write_all(headers.as_bytes());
                let _ = stream.flush();
                thread::sleep(Duration::from_millis(20));
                let mid = body.len() / 2;
                let _ = stream.write_all(&body.as_bytes()[..mid]);
                let _ = stream.flush();
                thread::sleep(Duration::from_millis(20));
                let _ = stream.write_all(&body.as_bytes()[mid..]);
                let _ = stream.flush();
                // Keep socket open briefly so read_http_body must rely on Content-Length.
                thread::sleep(Duration::from_millis(150));
            }
        });
        assert!(probe_identity_with_timeout(
            "127.0.0.1",
            port,
            &expected(),
            WATCHDOG_CONNECT_TIMEOUT,
        ));
        handle.join().unwrap();
    }

    #[test]
    fn watchdog_tracker_handles_failures_and_sleep_jumps() {
        let t0 = Instant::now();
        let w0 = UNIX_EPOCH + Duration::from_secs(1_700_000_000);
        let mut tracker = WatchdogTracker::with_times(3, t0, w0);

        assert_eq!(
            tracker.observe(false, t0 + Duration::from_secs(5), w0 + Duration::from_secs(5)),
            WatchdogVerdict::TransientFailure(1)
        );
        assert_eq!(
            tracker.observe(false, t0 + Duration::from_secs(10), w0 + Duration::from_secs(10)),
            WatchdogVerdict::TransientFailure(2)
        );
        // Wall-clock jump (sleep/hibernate) resets streak instead of declaring server lost.
        assert_eq!(
            tracker.observe(false, t0 + Duration::from_secs(15), w0 + Duration::from_secs(300)),
            WatchdogVerdict::TransientFailure(0)
        );
        assert_eq!(
            tracker.observe(false, t0 + Duration::from_secs(20), w0 + Duration::from_secs(305)),
            WatchdogVerdict::TransientFailure(1)
        );
        assert_eq!(
            tracker.observe(false, t0 + Duration::from_secs(25), w0 + Duration::from_secs(310)),
            WatchdogVerdict::TransientFailure(2)
        );
        // Monotonic jump > 20s also resets streak.
        assert_eq!(
            tracker.observe(false, t0 + Duration::from_secs(60), w0 + Duration::from_secs(345)),
            WatchdogVerdict::TransientFailure(0)
        );
        assert_eq!(
            tracker.observe(true, t0 + Duration::from_secs(65), w0 + Duration::from_secs(350)),
            WatchdogVerdict::Ok
        );
        assert_eq!(
            tracker.observe(false, t0 + Duration::from_secs(70), w0 + Duration::from_secs(355)),
            WatchdogVerdict::TransientFailure(1)
        );
        assert_eq!(
            tracker.observe(false, t0 + Duration::from_secs(75), w0 + Duration::from_secs(360)),
            WatchdogVerdict::TransientFailure(2)
        );
        assert_eq!(
            tracker.observe(false, t0 + Duration::from_secs(80), w0 + Duration::from_secs(365)),
            WatchdogVerdict::Lost
        );
    }

    #[test]
    fn watchdog_tracker_distinguishes_timeout_slow_from_dead_child_or_refused() {
        let t0 = Instant::now();
        let w0 = UNIX_EPOCH + Duration::from_secs(1_700_000_000);
        let mut tracker = WatchdogTracker::with_times(3, t0, w0);

        // Live child timing out 3x emits Slow (not Lost), then stays quiet until recovered.
        assert_eq!(
            tracker.observe_probe(
                WatchdogProbeOutcome::TimedOut,
                Some(true),
                t0 + Duration::from_secs(5),
                w0 + Duration::from_secs(5)
            ),
            WatchdogVerdict::TransientFailure(0)
        );
        assert_eq!(
            tracker.observe_probe(
                WatchdogProbeOutcome::TimedOut,
                Some(true),
                t0 + Duration::from_secs(10),
                w0 + Duration::from_secs(10)
            ),
            WatchdogVerdict::TransientFailure(0)
        );
        assert_eq!(
            tracker.observe_probe(
                WatchdogProbeOutcome::TimedOut,
                Some(true),
                t0 + Duration::from_secs(15),
                w0 + Duration::from_secs(15)
            ),
            WatchdogVerdict::Slow
        );
        assert_eq!(
            tracker.observe_probe(
                WatchdogProbeOutcome::TimedOut,
                Some(true),
                t0 + Duration::from_secs(20),
                w0 + Duration::from_secs(20)
            ),
            WatchdogVerdict::TransientFailure(0)
        );
        assert_eq!(
            tracker.observe_probe(
                WatchdogProbeOutcome::Healthy,
                Some(true),
                t0 + Duration::from_secs(25),
                w0 + Duration::from_secs(25)
            ),
            WatchdogVerdict::Recovered
        );
        // Exited child triggers Lost immediately without waiting for threshold.
        assert_eq!(
            tracker.observe_probe(
                WatchdogProbeOutcome::TimedOut,
                Some(false),
                t0 + Duration::from_secs(30),
                w0 + Duration::from_secs(30)
            ),
            WatchdogVerdict::Lost
        );
    }

    #[test]
    fn probe_watchdog_classifies_refused_port() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let closed_port = listener.local_addr().unwrap().port();
        drop(listener);
        assert_eq!(
            probe_watchdog_with_timeout("127.0.0.1", closed_port, &expected(), CONNECT_TIMEOUT),
            WatchdogProbeOutcome::Refused
        );
    }

    #[test]
    fn recovery_tracker_enforces_rolling_window_and_resets() {
        let t0 = Instant::now();
        let mut tracker = RecoveryTracker::new(Duration::from_secs(120));
        assert!(tracker.try_claim_auto_restart(t0));
        assert!(!tracker.try_claim_auto_restart(t0 + Duration::from_secs(30)));
        assert!(!tracker.try_claim_auto_restart(t0 + Duration::from_secs(119)));
        assert!(tracker.try_claim_auto_restart(t0 + Duration::from_secs(120)));
        assert!(!tracker.try_claim_auto_restart(t0 + Duration::from_secs(130)));
        tracker.reset();
        assert!(tracker.try_claim_auto_restart(t0 + Duration::from_secs(131)));
    }

    #[test]
    fn probes_v2_health_path_and_v2_ready_states() {
        // Verify /v2/health request path is sent.
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        let h = thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut req = [0u8; 512];
            let n = stream.read(&mut req).unwrap();
            let req_text = String::from_utf8_lossy(&req[..n]);
            assert!(req_text.starts_with("GET /v2/health HTTP/1.1\r\n"), "got: {req_text}");
            let body = r#"{"status":"ok","app":"openscidesk","version":"1.0.0","boot_id":"b-42"}"#;
            let _ = write!(
                stream,
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{body}",
                body.len()
            );
        });
        let exp = HealthIdentity::expected("1.0.0", None).with_boot_id(Some("b-42".into()));
        assert!(probe_identity("127.0.0.1", port, &exp));
        h.join().unwrap();

        // /v2/ready: 200 ready:true -> Ready
        let ready_ok = "HTTP/1.1 200 OK\r\nContent-Length: 14\r\n\r\n{\"ready\":true}";
        assert_eq!(probe_ready("127.0.0.1", serve_once(ready_ok)), ReadyState::Ready);

        // /v2/ready: 503 ready:false -> Recovering
        let recovering = "HTTP/1.1 503 Service Unavailable\r\nContent-Length: 15\r\n\r\n{\"ready\":false}";
        assert_eq!(
            probe_ready("127.0.0.1", serve_once(recovering)),
            ReadyState::Recovering
        );

        // /v2/ready: 503 non-JSON -> Unreachable
        let bad_503 = "HTTP/1.1 503 Service Unavailable\r\nContent-Length: 5\r\n\r\nerror";
        assert_eq!(
            probe_ready("127.0.0.1", serve_once(bad_503)),
            ReadyState::Unreachable
        );

        // Closed port -> Unreachable
        let closed = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let closed_port = closed.local_addr().unwrap().port();
        drop(closed);
        assert_eq!(probe_ready("127.0.0.1", closed_port), ReadyState::Unreachable);
    }
}
