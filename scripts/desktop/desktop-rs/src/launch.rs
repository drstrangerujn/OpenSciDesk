//! V1 launch handoff, `server.json` state, token-file consumption, launch-token
//! minting, local redirect files, startup exit classification, and lock
//! arbitration.

#[cfg(any(unix, test))]
use crate::health::{HealthProbeResult, HttpFetchError};
use crate::health;
use crate::logging;
use crate::url_policy;
use serde_json::Value;
use std::fmt;
use std::fs::{File, OpenOptions};
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
#[cfg(any(unix, test))]
use std::time::Instant;
use std::time::{Duration, SystemTime};

#[cfg(any(unix, test))]
const MAX_TOKEN_FILE_BYTES: u64 = 8192;
const MAX_EXIT_LOG_SLICE_BYTES: u64 = 256 * 1024;
#[cfg(any(unix, test))]
const MINT_CONNECT_TIMEOUT: Duration = Duration::from_secs(2);
#[cfg(any(unix, test))]
const MINT_READ_TIMEOUT: Duration = Duration::from_secs(5);

/// Holds a launch URL such as `http://127.0.0.1:8760/#token=...`.
///
/// `Debug` prints only the token-free origin (`base()`) so tokens never leak
/// into logs, panics, or `ShellEffect` debug dumps.
#[derive(Clone, PartialEq, Eq)]
pub struct LaunchUrl {
    base: String,
    full: String,
}

impl fmt::Debug for LaunchUrl {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_tuple("LaunchUrl").field(&self.base).finish()
    }
}

impl LaunchUrl {
    /// Validate that `raw` is an `http` URL targeting the exact `host` and
    /// `port`, with no embedded control characters or whitespace.
    pub fn parse(raw: &str, host: &str, port: u16) -> Result<Self, String> {
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            return Err("empty launch URL".to_string());
        }
        if trimmed
            .chars()
            .any(|c| c.is_control() || c.is_whitespace())
        {
            return Err("launch URL contains control or whitespace characters".to_string());
        }
        let parts = url_policy::split_http_url(trimmed)
            .ok_or_else(|| "malformed launch URL".to_string())?;
        if parts.scheme != "http" {
            return Err(format!(
                "unexpected launch URL scheme '{}'; expected http",
                parts.scheme
            ));
        }
        let expected_host = host
            .trim()
            .trim_start_matches('[')
            .trim_end_matches(']');
        if expected_host.is_empty() || !parts.host.eq_ignore_ascii_case(expected_host) {
            return Err(format!(
                "launch URL host '{}' does not match expected '{expected_host}'",
                parts.host
            ));
        }
        if parts.port != port {
            return Err(format!(
                "launch URL port {} does not match expected {port}",
                parts.port
            ));
        }
        let base = format!(
            "http://{}:{}/",
            url_policy::url_host(&parts.host),
            parts.port
        );
        Ok(Self {
            base,
            full: trimmed.to_string(),
        })
    }

    /// Safe token-free origin URL (`http://<host>:<port>/`) for logging and UI state.
    pub fn base(&self) -> &str {
        &self.base
    }

    /// Full launch URL including the one-time token. Use only for
    /// `WebView::load_url`, `write_redirect`, or an interactive TTY.
    pub fn expose(&self) -> &str {
        &self.full
    }
}

/// Metadata written by the v1 server to `<v1_dir>/run/server.json`.
#[cfg(any(unix, test))]
#[derive(Clone, PartialEq, Eq)]
pub struct ServerState {
    pub pid: u32,
    pub port: u16,
    pub boot_id: String,
    pub version: String,
    bearer: String,
}

#[cfg(any(unix, test))]
impl fmt::Debug for ServerState {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ServerState")
            .field("pid", &self.pid)
            .field("port", &self.port)
            .field("boot_id", &self.boot_id)
            .field("version", &self.version)
            .field("bearer", &"***")
            .finish()
    }
}

#[cfg(any(unix, test))]
impl ServerState {
    #[cfg(test)]
    pub fn new_for_test(
        pid: u32,
        port: u16,
        boot_id: impl Into<String>,
        version: impl Into<String>,
        bearer: impl Into<String>,
    ) -> Self {
        Self {
            pid,
            port,
            boot_id: boot_id.into(),
            version: version.into(),
            bearer: bearer.into(),
        }
    }
}

/// Read `<v1_dir>/run/server.json`, returning `None` if missing or malformed.
#[cfg(any(unix, test))]
pub fn read_server_state(v1_dir: &Path) -> Option<ServerState> {
    let path = v1_dir.join("run").join("server.json");
    let text = std::fs::read_to_string(path).ok()?;
    let value: Value = serde_json::from_str(text.trim()).ok()?;
    let obj = value.as_object()?;
    let pid_u64 = obj.get("pid")?.as_u64()?;
    let pid = u32::try_from(pid_u64).ok().filter(|&p| p > 0)?;
    let port_u64 = obj.get("port")?.as_u64()?;
    let port = u16::try_from(port_u64).ok().filter(|&p| p > 0)?;
    let boot_id = obj.get("boot_id")?.as_str()?.trim();
    let version = obj.get("version")?.as_str()?.trim();
    let bearer = obj.get("bearer")?.as_str()?.trim();
    if boot_id.is_empty() || version.is_empty() || bearer.is_empty() {
        return None;
    }
    Some(ServerState {
        pid,
        port,
        boot_id: boot_id.to_string(),
        version: version.to_string(),
        bearer: bearer.to_string(),
    })
}

/// Wait up to `wait` for a 0600 token file at `path`, verify ownership and mode
/// (with `O_NOFOLLOW` on Unix), read the trimmed URL, and unlink the file
/// immediately (including on validation or read errors).
#[cfg(any(unix, test))]
pub fn take_token_file(path: &Path, wait: Duration) -> Result<String, String> {
    let deadline = Instant::now() + wait;
    let mut sleep = Duration::from_millis(10);
    loop {
        match open_token_file_nofollow(path) {
            Ok(mut file) => {
                let result = read_and_validate_token_file(&mut file, path);
                match result {
                    Ok(trimmed) if trimmed.is_empty() && Instant::now() < deadline => {
                        drop(file);
                        let rem = deadline.saturating_duration_since(Instant::now());
                        std::thread::sleep(sleep.min(rem));
                        sleep = (sleep * 2).min(Duration::from_millis(50));
                        continue;
                    }
                    Ok(trimmed) => {
                        let _ = std::fs::remove_file(path);
                        if trimmed.is_empty() {
                            return Err("token file was empty".to_string());
                        }
                        return Ok(trimmed);
                    }
                    Err(err) => {
                        let _ = std::fs::remove_file(path);
                        return Err(err);
                    }
                }
            }
            Err(err) if err.kind() == io::ErrorKind::NotFound => {
                let now = Instant::now();
                if now >= deadline {
                    return Err(format!(
                        "timed out waiting for token file {}",
                        path.display()
                    ));
                }
                std::thread::sleep(sleep.min(deadline.saturating_duration_since(now)));
                sleep = (sleep * 2).min(Duration::from_millis(50));
            }
            Err(err) => {
                #[cfg(unix)]
                if err.raw_os_error() == Some(libc::ELOOP) {
                    return Err(format!(
                        "refusing symlink token file {}",
                        path.display()
                    ));
                }
                return Err(format!(
                    "cannot open token file {}: {err}",
                    path.display()
                ));
            }
        }
    }
}

#[cfg(any(unix, test))]
fn open_token_file_nofollow(path: &Path) -> io::Result<File> {
    let mut opts = OpenOptions::new();
    opts.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.custom_flags(libc::O_NOFOLLOW);
    }
    opts.open(path)
}

#[cfg(any(unix, test))]
fn read_and_validate_token_file(file: &mut File, path: &Path) -> Result<String, String> {
    let meta = file
        .metadata()
        .map_err(|e| format!("cannot stat token file {}: {e}", path.display()))?;
    if !meta.file_type().is_file() {
        return Err(format!(
            "refusing non-regular token file {}",
            path.display()
        ));
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let my_uid = unsafe { libc::geteuid() };
        if meta.uid() != my_uid {
            return Err(format!(
                "refusing token file {} owned by uid {} (expected {my_uid})",
                path.display(),
                meta.uid()
            ));
        }
        if (meta.mode() & 0o077) != 0 {
            return Err(format!(
                "refusing token file {} with overly permissive mode {:o}",
                path.display(),
                meta.mode() & 0o777
            ));
        }
    }
    let mut raw = String::new();
    file.take(MAX_TOKEN_FILE_BYTES)
        .read_to_string(&mut raw)
        .map_err(|e| format!("cannot read token file {}: {e}", path.display()))?;
    Ok(raw.trim().to_string())
}

/// Mint a one-time launch URL from a running v1 server using the bearer token
/// in `st` via plain stdlib HTTP/1.1 `POST /v2/auth/launch-token`.
#[cfg(any(unix, test))]
pub fn mint(host: &str, st: &ServerState) -> Result<LaunchUrl, String> {
    let clean_host = host
        .trim()
        .trim_start_matches('[')
        .trim_end_matches(']');
    let host_header = format!("{}:{}", url_policy::url_host(clean_host), st.port);
    let request = format!(
        "POST /v2/auth/launch-token HTTP/1.1\r\n\
         Host: {host_header}\r\n\
         Authorization: Bearer {}\r\n\
         X-OSD: 1\r\n\
         Content-Length: 0\r\n\
         Connection: close\r\n\r\n",
        st.bearer
    );
    let resp = health::send_http_request(
        clean_host,
        st.port,
        &request,
        MINT_CONNECT_TIMEOUT,
        MINT_READ_TIMEOUT,
    )
    .map_err(|err| match err {
        HttpFetchError::Refused => format!("could not connect to {host_header} to mint launch URL"),
        HttpFetchError::TimedOut => format!("timed out minting launch URL from {host_header}"),
        HttpFetchError::BadResponse => format!("invalid HTTP response minting launch URL from {host_header}"),
    })?;
    if resp.status != 200 {
        return Err(format!(
            "launch-token request to {host_header} failed with HTTP {}",
            resp.status
        ));
    }
    let value: Value = serde_json::from_str(resp.body.trim())
        .map_err(|_| format!("invalid JSON from launch-token endpoint on {host_header}"))?;
    let raw_url = value
        .get("url")
        .and_then(Value::as_str)
        .ok_or_else(|| format!("missing 'url' in launch-token response from {host_header}"))?;
    LaunchUrl::parse(raw_url, clean_host, st.port)
}

fn escape_js_url(url: &str) -> String {
    serde_json::to_string(url)
        .unwrap_or_else(|_| "\"\"".to_string())
        .replace('<', "\\u003c")
        .replace('>', "\\u003e")
        .replace('/', "\\/")
        .replace('\u{2028}', "\\u2028")
        .replace('\u{2029}', "\\u2029")
}

/// Write a `0600` local redirect HTML file `<run_dir>/redirect-<nonce>.html`
/// that navigates via `location.replace(...)` without placing the token in
/// browser argv. Cleans up redirect files older than 60 s.
pub fn write_redirect(run_dir: &Path, url: &LaunchUrl) -> io::Result<PathBuf> {
    std::fs::create_dir_all(run_dir)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(run_dir, std::fs::Permissions::from_mode(0o700));
    }
    cleanup_old_redirects(run_dir, Duration::from_secs(60));
    let nonce = health::generate_nonce();
    let path = run_dir.join(format!("redirect-{nonce}.html"));
    let escaped = escape_js_url(url.expose());
    let html = format!(
        "<!doctype html>\n\
         <html lang=\"en\"><head><meta charset=\"utf-8\">\n\
         <meta name=\"referrer\" content=\"no-referrer\">\n\
         <title>Opening OpenSciDesk…</title>\n\
         </head><body><p>Opening OpenSciDesk…</p>\n\
         <script>window.location.replace({escaped});</script>\n\
         </body></html>\n"
    );
    let mut opts = OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    let mut file = opts.open(&path)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = file.set_permissions(std::fs::Permissions::from_mode(0o600));
    }
    if let Err(err) = file.write_all(html.as_bytes()).and_then(|()| file.flush()) {
        let _ = std::fs::remove_file(&path);
        return Err(err);
    }
    Ok(path)
}

/// Remove `redirect-*.html` files in `run_dir` whose modification time is at
/// least `max_age` old.
pub fn cleanup_old_redirects(run_dir: &Path, max_age: Duration) {
    let Ok(entries) = std::fs::read_dir(run_dir) else {
        return;
    };
    let now = SystemTime::now();
    for entry in entries.flatten() {
        let path = entry.path();
        let Some(name) = path.file_name().and_then(|n| n.to_str()) else {
            continue;
        };
        if !name.starts_with("redirect-") || !name.ends_with(".html") {
            continue;
        }
        let Ok(meta) = std::fs::symlink_metadata(&path) else {
            continue;
        };
        if !meta.file_type().is_file() {
            continue;
        }
        let expired = if max_age.is_zero() {
            true
        } else {
            meta.modified()
                .ok()
                .and_then(|m| now.duration_since(m).ok())
                .is_some_and(|age| age >= max_age)
        };
        if expired {
            let _ = std::fs::remove_file(&path);
        }
    }
}

/// Classification of a server process that exited during startup.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StartupExit {
    LockHeld,
    PortTaken,
    Crashed(String),
}

fn is_data_dir_locked_marker(line: &str) -> bool {
    let Some(idx) = line.find("OSD_STARTUP_ERROR") else {
        return false;
    };
    let rest = line[idx + "OSD_STARTUP_ERROR".len()..].trim();
    let Ok(val) = serde_json::from_str::<Value>(rest) else {
        return false;
    };
    val.get("code").and_then(Value::as_str) == Some("data_dir_locked")
}

/// Inspect only bytes written to `log` starting at offset `from` and classify
/// an early server exit.
pub fn classify_exit(code: Option<i32>, log: &Path, from: u64, port_free: bool) -> StartupExit {
    let new_text = read_log_from_offset(log, from);
    if new_text.lines().any(is_data_dir_locked_marker) {
        return StartupExit::LockHeld;
    }
    if !port_free {
        return StartupExit::PortTaken;
    }
    let lines: Vec<String> = new_text
        .lines()
        .map(logging::redact_line)
        .filter(|l| !l.trim().is_empty())
        .collect();
    let start = lines.len().saturating_sub(20);
    let tail = lines[start..].join("\n");
    if tail.is_empty() {
        let exit_desc = match code {
            Some(c) => format!("exit code {c}"),
            None => "terminated by signal".to_string(),
        };
        StartupExit::Crashed(format!("server exited during startup ({exit_desc})"))
    } else {
        StartupExit::Crashed(tail)
    }
}

fn read_log_from_offset(log: &Path, from: u64) -> String {
    let Ok(mut file) = File::open(log) else {
        return String::new();
    };
    let len = file.metadata().map(|m| m.len()).unwrap_or(0);
    if len <= from {
        return String::new();
    }
    let start = if len.saturating_sub(from) > MAX_EXIT_LOG_SLICE_BYTES {
        len.saturating_sub(MAX_EXIT_LOG_SLICE_BYTES)
    } else {
        from
    };
    if file.seek(SeekFrom::Start(start)).is_err() {
        return String::new();
    }
    let mut buf = Vec::new();
    let _ = file.take(MAX_EXIT_LOG_SLICE_BYTES).read_to_end(&mut buf);
    String::from_utf8_lossy(&buf).into_owned()
}

/// Decision for handling an existing data-dir lock holder.
///
/// Never kills a busy (`WaitBusy`) or foreign (`Foreign`) lock holder.
#[cfg(any(unix, test))]
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum LockVerdict {
    Reuse(u16),
    WaitBusy(u16),
    Replace { pid: u32, port: u16 },
    Foreign(String),
}

/// Judge what to do when `DataDirLock` is held or an existing `server.json`
/// was found.
#[cfg(any(unix, test))]
pub fn judge_lock(
    state: Option<&ServerState>,
    pid_alive: bool,
    probe: &HealthProbeResult,
) -> LockVerdict {
    let Some(st) = state else {
        return LockVerdict::Foreign(
            "Another program is using this OpenSciDesk data folder.".to_string(),
        );
    };
    if !pid_alive {
        return LockVerdict::Foreign(
            "Another program is holding the lock on this OpenSciDesk data folder.".to_string(),
        );
    }
    match probe {
        HealthProbeResult::Healthy(ident) => {
            if let Some(actual_boot_id) = ident.boot_id.as_deref() {
                if !st.boot_id.is_empty() && actual_boot_id != st.boot_id {
                    return LockVerdict::Foreign(
                        "Another OpenSciDesk instance answered on the recorded port.".to_string(),
                    );
                }
            }
            LockVerdict::Reuse(st.port)
        }
        HealthProbeResult::VersionMismatch(_) => LockVerdict::Replace {
            pid: st.pid,
            port: st.port,
        },
        HealthProbeResult::TimedOut => LockVerdict::WaitBusy(st.port),
        HealthProbeResult::Foreign | HealthProbeResult::Unreachable => LockVerdict::Foreign(
            "Another program is using this OpenSciDesk data folder.".to_string(),
        ),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::health::HealthIdentity;
    use crate::manifest::test_support::TempDir;
    use std::net::TcpListener;

    #[test]
    fn launch_url_parses_validates_and_hides_token_in_debug() {
        let url = LaunchUrl::parse(
            "http://127.0.0.1:8760/#token=super_secret_tok_999\n",
            "127.0.0.1",
            8760,
        )
        .unwrap();
        assert_eq!(url.base(), "http://127.0.0.1:8760/");
        assert_eq!(url.expose(), "http://127.0.0.1:8760/#token=super_secret_tok_999");
        let dbg = format!("{url:?}");
        assert!(dbg.contains("http://127.0.0.1:8760/"));
        assert!(!dbg.contains("super_secret_tok_999"));
        assert!(!dbg.contains("token"));

        // IPv6 host normalization.
        let v6 = LaunchUrl::parse("http://[::1]:9000/#token=abc", "::1", 9000).unwrap();
        assert_eq!(v6.base(), "http://[::1]:9000/");

        // Reject wrong host, port, scheme, control chars.
        assert!(LaunchUrl::parse("http://127.0.0.1:8761/#token=x", "127.0.0.1", 8760).is_err());
        assert!(LaunchUrl::parse("http://localhost:8760/#token=x", "127.0.0.1", 8760).is_err());
        assert!(LaunchUrl::parse("https://127.0.0.1:8760/#token=x", "127.0.0.1", 8760).is_err());
        assert!(LaunchUrl::parse("http://127.0.0.1:8760/#token=a\nb", "127.0.0.1", 8760).is_err());
        assert!(LaunchUrl::parse("http://127.0.0.1:8760/#token=a b", "127.0.0.1", 8760).is_err());
    }

    #[test]
    fn server_state_reads_json_and_hides_bearer_in_debug() {
        let tmp = TempDir::new("srv-state");
        let run = tmp.path().join("run");
        std::fs::create_dir_all(&run).unwrap();
        std::fs::write(
            run.join("server.json"),
            r#"{"pid":4242,"port":8765,"boot_id":"b-1","version":"1.0.0","bearer":"top-secret-bearer"}"#,
        )
        .unwrap();
        let st = read_server_state(tmp.path()).unwrap();
        assert_eq!(st.pid, 4242);
        assert_eq!(st.port, 8765);
        assert_eq!(st.boot_id, "b-1");
        assert_eq!(st.version, "1.0.0");
        let dbg = format!("{st:?}");
        assert!(!dbg.contains("top-secret-bearer"));
        assert!(dbg.contains("***"));

        // Invalid / zero port rejected.
        std::fs::write(
            run.join("server.json"),
            r#"{"pid":4242,"port":0,"boot_id":"b-1","version":"1.0.0","bearer":"x"}"#,
        )
        .unwrap();
        assert!(read_server_state(tmp.path()).is_none());
    }

    #[cfg(unix)]
    #[test]
    fn take_token_file_reads_unlinks_and_refuses_symlinks_and_0644() {
        use std::os::unix::fs::{symlink, PermissionsExt};

        let tmp = TempDir::new("tok-file");

        // Happy path: 0600 file read and unlinked immediately.
        let ok_path = tmp.path().join("launch-ok.url");
        std::fs::write(&ok_path, "http://127.0.0.1:8760/#token=t1\n").unwrap();
        std::fs::set_permissions(&ok_path, std::fs::Permissions::from_mode(0o600)).unwrap();
        let got = take_token_file(&ok_path, Duration::from_millis(200)).unwrap();
        assert_eq!(got, "http://127.0.0.1:8760/#token=t1");
        assert!(!ok_path.exists(), "token file must be unlinked after read");

        // Refuses 0644 and cleans up.
        let loose_path = tmp.path().join("launch-loose.url");
        std::fs::write(&loose_path, "http://127.0.0.1:8760/#token=t2\n").unwrap();
        std::fs::set_permissions(&loose_path, std::fs::Permissions::from_mode(0o644)).unwrap();
        let err = take_token_file(&loose_path, Duration::from_millis(100)).unwrap_err();
        assert!(err.contains("permissive mode"), "got: {err}");
        assert!(!loose_path.exists(), "permissive token file must be unlinked");

        // Refuses symlink via O_NOFOLLOW without touching target.
        let target = tmp.path().join("secret-target");
        std::fs::write(&target, "http://127.0.0.1:8760/#token=victim\n").unwrap();
        std::fs::set_permissions(&target, std::fs::Permissions::from_mode(0o600)).unwrap();
        let link = tmp.path().join("launch-link.url");
        symlink(&target, &link).unwrap();
        let err = take_token_file(&link, Duration::from_millis(100)).unwrap_err();
        assert!(err.contains("symlink"), "got: {err}");
        assert!(target.exists(), "symlink target must never be unlinked");
    }

    #[test]
    fn mint_sends_bearer_and_csrf_header_and_validates_response() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut req_buf = [0u8; 2048];
            let n = stream.read(&mut req_buf).unwrap();
            let req = String::from_utf8_lossy(&req_buf[..n]).to_string();
            assert!(req.starts_with("POST /v2/auth/launch-token HTTP/1.1\r\n"));
            assert!(req.contains("Authorization: Bearer my-bearer-42\r\n"));
            assert!(req.contains("X-OSD: 1\r\n"));
            let body = format!(
                r#"{{"token":"minted1","url":"http://127.0.0.1:{port}/#token=minted1"}}"#
            );
            let _ = write!(
                stream,
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
                body.len()
            );
        });
        let st = ServerState::new_for_test(10, port, "b1", "1.0.0", "my-bearer-42");
        let url = mint("127.0.0.1", &st).unwrap();
        assert_eq!(url.base(), format!("http://127.0.0.1:{port}/"));
        assert_eq!(url.expose(), format!("http://127.0.0.1:{port}/#token=minted1"));
        handle.join().unwrap();
    }

    #[test]
    fn write_redirect_escapes_script_breakout_and_sets_0600_and_cleans_up() {
        let tmp = TempDir::new("redirect");
        let run_dir = tmp.path().join("run");
        let url = LaunchUrl::parse(
            "http://127.0.0.1:8760/#token=a\"</script><script>alert(1)</script>",
            "127.0.0.1",
            8760,
        )
        .unwrap();
        let path = write_redirect(&run_dir, &url).unwrap();
        assert!(path.is_file());
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(&path).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, 0o600);
        }
        let html = std::fs::read_to_string(&path).unwrap();
        assert!(html.contains("window.location.replace("));
        assert!(!html.contains("</script><script>"));
        assert!(html.contains("\\u003c\\/script\\u003e"));

        // cleanup_old_redirects with zero max_age removes the redirect file.
        cleanup_old_redirects(&run_dir, Duration::ZERO);
        assert!(!path.exists());
    }

    #[test]
    fn classify_exit_respects_log_offset_and_detects_lock_and_port() {
        let tmp = TempDir::new("exit-cls");
        let log = tmp.path().join("app.out");
        let old_part = "OSD_STARTUP_ERROR {\"code\":\"data_dir_locked\"}\n";
        std::fs::write(&log, old_part).unwrap();
        let offset = old_part.len() as u64;

        // Marker before `from` must NOT trigger LockHeld.
        let mut f = OpenOptions::new().append(true).open(&log).unwrap();
        writeln!(f, "RuntimeError: boom token=secret999").unwrap();
        drop(f);
        match classify_exit(Some(1), &log, offset, true) {
            StartupExit::Crashed(tail) => {
                assert!(tail.contains("RuntimeError: boom"));
                assert!(tail.contains("token=***"));
                assert!(!tail.contains("secret999"));
            }
            other => panic!("expected Crashed, got {other:?}"),
        }

        // Port taken when no new lock marker and port is busy.
        assert_eq!(
            classify_exit(Some(1), &log, offset, false),
            StartupExit::PortTaken
        );

        // New lock marker after offset triggers LockHeld.
        let new_offset = std::fs::metadata(&log).unwrap().len();
        let mut f = OpenOptions::new().append(true).open(&log).unwrap();
        writeln!(f, "OSD_STARTUP_ERROR {{\"code\":\"data_dir_locked\"}}").unwrap();
        drop(f);
        assert_eq!(
            classify_exit(Some(1), &log, new_offset, false),
            StartupExit::LockHeld
        );
    }

    #[test]
    fn judge_lock_covers_all_verdicts_and_never_kills_busy_or_foreign() {
        let st = ServerState::new_for_test(42, 8760, "boot-1", "1.0.0", "b");
        let ok_ident = HealthIdentity {
            app: Some("openscidesk".into()),
            version: Some("1.0.0".into()),
            nonce: None,
            boot_id: Some("boot-1".into()),
        };
        assert_eq!(
            judge_lock(Some(&st), true, &HealthProbeResult::Healthy(ok_ident)),
            LockVerdict::Reuse(8760)
        );
        // Mismatched boot_id treated as Foreign, not Reuse.
        let other_boot = HealthIdentity {
            app: Some("openscidesk".into()),
            version: Some("1.0.0".into()),
            nonce: None,
            boot_id: Some("boot-other".into()),
        };
        assert!(matches!(
            judge_lock(Some(&st), true, &HealthProbeResult::Healthy(other_boot)),
            LockVerdict::Foreign(_)
        ));
        assert_eq!(
            judge_lock(
                Some(&st),
                true,
                &HealthProbeResult::VersionMismatch(HealthIdentity::default())
            ),
            LockVerdict::Replace {
                pid: 42,
                port: 8760
            }
        );
        assert_eq!(
            judge_lock(Some(&st), true, &HealthProbeResult::TimedOut),
            LockVerdict::WaitBusy(8760)
        );
        assert!(matches!(
            judge_lock(Some(&st), true, &HealthProbeResult::Foreign),
            LockVerdict::Foreign(_)
        ));
        assert!(matches!(
            judge_lock(Some(&st), true, &HealthProbeResult::Unreachable),
            LockVerdict::Foreign(_)
        ));
        assert!(matches!(
            judge_lock(Some(&st), false, &HealthProbeResult::TimedOut),
            LockVerdict::Foreign(_)
        ));
        assert!(matches!(
            judge_lock(None, true, &HealthProbeResult::TimedOut),
            LockVerdict::Foreign(_)
        ));
    }
}
