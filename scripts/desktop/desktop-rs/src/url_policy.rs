//! Navigation policy: decide which URLs stay inside the WebView and which are
//! handed to the system default browser.

use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

/// Parsed pieces of an absolute `http`/`https` URL.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HttpUrlParts {
    pub scheme: String,
    /// Host without IPv6 brackets.
    pub host: String,
    /// Effective port (defaults applied).
    pub port: u16,
    /// Path, query and fragment, starting with `/`, `?` or `#` (may be empty).
    pub rest: String,
}

/// Return the lower-cased scheme of an absolute URL, if any.
pub fn url_scheme(url: &str) -> Option<String> {
    let url = url.trim();
    let colon = url.find(':')?;
    let scheme = &url[..colon];
    let mut chars = scheme.chars();
    let first = chars.next()?;
    if !first.is_ascii_alphabetic()
        || !chars.all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.'))
    {
        return None;
    }
    Some(scheme.to_ascii_lowercase())
}

fn strip_tabs_newlines(url: &str) -> String {
    url.chars()
        .filter(|c| !matches!(c, '\t' | '\n' | '\r'))
        .collect()
}

fn has_disallowed_control(url: &str) -> bool {
    url.chars()
        .any(|c| c.is_control() && !matches!(c, '\t' | '\n' | '\r'))
}

/// Split an absolute `http`/`https` URL. Returns `None` for other schemes or
/// malformed authorities (empty host, invalid port).
pub fn split_http_url(url: &str) -> Option<HttpUrlParts> {
    if has_disallowed_control(url) {
        return None;
    }
    let cleaned = strip_tabs_newlines(url);
    let url = cleaned.trim();
    let scheme = url_scheme(url)?;
    let default_port = match scheme.as_str() {
        "http" => 80,
        "https" => 443,
        _ => return None,
    };
    let after = url[scheme.len() + 1..].strip_prefix("//")?;
    // WHATWG treats backslash as an authority terminator for special schemes.
    let end = after.find(['/', '?', '#', '\\']).unwrap_or(after.len());
    let authority = &after[..end];
    let rest = after[end..].to_string();
    let host_port = authority.rsplit('@').next().unwrap_or(authority);

    let (host, port_text) = if let Some(bracketed) = host_port.strip_prefix('[') {
        let close = bracketed.find(']')?;
        let host = &bracketed[..close];
        let tail = &bracketed[close + 1..];
        let port = match tail {
            "" => None,
            t => Some(t.strip_prefix(':')?),
        };
        (host, port)
    } else {
        match host_port.rsplit_once(':') {
            Some((h, _)) if h.contains(':') => return None,
            Some((h, p)) => (h, Some(p)),
            None => (host_port, None),
        }
    };
    if host.is_empty() {
        return None;
    }
    let port = match port_text {
        None | Some("") => default_port,
        Some(p) => p.parse::<u16>().ok().filter(|p| *p != 0)?,
    };
    Some(HttpUrlParts {
        scheme,
        host: host.to_string(),
        port,
        rest,
    })
}

/// True when `a` and `b` are absolute `http(s)` URLs with the same scheme, host and port.
#[cfg(any(target_os = "windows", target_os = "macos", test))]
pub fn is_same_origin(a: &str, b: &str) -> bool {
    let (Some(a), Some(b)) = (split_http_url(a), split_http_url(b)) else {
        return false;
    };
    a.scheme == b.scheme && a.port == b.port && a.host.eq_ignore_ascii_case(&b.host)
}

/// True when `url` must open outside the WebView.
///
/// `about:`, `data:` and `blob:` URLs stay inside. `http(s)` URLs stay inside
/// only when the host matches one of `allowed_hosts` (case-insensitive) and the
/// effective port equals `app_port`. Everything else is external.
#[cfg(any(target_os = "windows", target_os = "macos", test))]
pub fn is_external_url(url: &str, allowed_hosts: &[&str], app_port: u16) -> bool {
    let cleaned = strip_tabs_newlines(url);
    let url = cleaned.trim();
    let Some(scheme) = url_scheme(url) else {
        // Relative or empty URLs are resolved by the WebView against the page.
        return false;
    };
    match scheme.as_str() {
        "about" | "data" | "blob" => false,
        "http" | "https" => {
            let Some(parts) = split_http_url(url) else {
                return true;
            };
            let host_allowed = allowed_hosts.iter().any(|allowed| {
                let allowed = allowed.trim().trim_start_matches('[').trim_end_matches(']');
                !allowed.is_empty() && allowed.eq_ignore_ascii_case(&parts.host)
            });
            !(host_allowed && parts.port == app_port)
        }
        _ => true,
    }
}

/// Parse `OPENSCIDESK_EXTERNAL_SCHEMES` (comma/semicolon/whitespace separated).
pub fn external_schemes_from_env() -> Vec<String> {
    let Some(spec) = crate::config::env_first(&["OPENSCIDESK_EXTERNAL_SCHEMES"]) else {
        return Vec::new();
    };
    parse_external_schemes(&spec)
}

fn parse_external_schemes(spec: &str) -> Vec<String> {
    spec.split(|c: char| c == ',' || c == ';' || c.is_whitespace())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .filter_map(|s| url_scheme(&format!("{s}:")))
        .collect()
}

/// Strict external-opener allowlist: `https`, `http`, `mailto` and any extra
/// schemes explicitly configured via `OPENSCIDESK_EXTERNAL_SCHEMES`.
pub fn is_safe_to_open_externally_with(url: &str, extra_schemes: &[String]) -> bool {
    if has_disallowed_control(url) {
        return false;
    }
    let cleaned = strip_tabs_newlines(url);
    let url = cleaned.trim();
    // Network shares such as `\\host\share` have no scheme and must not be
    // handed to the OS opener.
    if url.starts_with("\\\\") || url.starts_with("//") {
        return false;
    }
    let Some(scheme) = url_scheme(url) else {
        return false;
    };
    match scheme.as_str() {
        "https" | "http" | "mailto" => true,
        other => extra_schemes.iter().any(|allowed| allowed == other),
    }
}

/// True when an external URL may be handed to the OS opener.
pub fn is_safe_to_open_externally(url: &str) -> bool {
    let extra = external_schemes_from_env();
    is_safe_to_open_externally_with(url, &extra)
}

/// Burst rate limiter for handing URLs to the OS.
#[derive(Debug)]
pub struct OpenRateLimiter {
    max: usize,
    window: Duration,
    opens: Mutex<VecDeque<Instant>>,
}

impl OpenRateLimiter {
    pub fn new(max: usize, window: Duration) -> Self {
        Self {
            max,
            window,
            opens: Mutex::new(VecDeque::new()),
        }
    }

    pub fn allow(&self) -> bool {
        self.allow_at(Instant::now())
    }

    pub fn allow_at(&self, now: Instant) -> bool {
        let mut opens = crate::config::lock_unpoisoned(&self.opens);
        while let Some(front) = opens.front().copied() {
            if now.saturating_duration_since(front) >= self.window {
                opens.pop_front();
            } else {
                break;
            }
        }
        if opens.len() >= self.max {
            return false;
        }
        opens.push_back(now);
        true
    }
}

fn global_rate_limiter() -> &'static OpenRateLimiter {
    static LIMITER: OnceLock<OpenRateLimiter> = OnceLock::new();
    LIMITER.get_or_init(|| OpenRateLimiter::new(3, Duration::from_secs(5)))
}

/// Replace the host of an `http(s)` URL, keeping scheme, port and path.
#[cfg(any(target_os = "windows", test))]
pub fn rewrite_url_host(url: &str, new_host: &str) -> Option<String> {
    let parts = split_http_url(url)?;
    let host = url_host(new_host);
    let rest = if parts.rest.is_empty() { "/".to_string() } else { parts.rest };
    Some(format!("{}://{}:{}{}", parts.scheme, host, parts.port, rest))
}

/// Format a host for use inside a URL authority (bracket IPv6 literals).
pub fn url_host(host: &str) -> String {
    if host.contains(':') && !host.starts_with('[') {
        format!("[{host}]")
    } else {
        host.to_string()
    }
}

/// Extract the first `http(s)://` URL from command output (e.g. the result of
/// `openscidesk url`).
#[cfg(any(target_os = "windows", test))]
pub fn extract_http_url(output: &str) -> Option<String> {
    output
        .split_whitespace()
        .map(|token| {
            token.trim_matches(|c| matches!(c, '"' | '\'' | '<' | '>' | ',' | '(' | ')' | '[' | ']'))
        })
        .find(|token| split_http_url(token).is_some())
        .map(str::to_string)
}

/// True when `url` carries a `token=` parameter (in query or fragment).
pub fn contains_token_param(url: &str) -> bool {
    strip_tabs_newlines(url)
        .to_ascii_lowercase()
        .contains("token=")
}

/// Open a URL in the system default handler without blocking.
///
/// Refuses any URL containing `token=` so launch tokens never leak into
/// external browser argv.
#[cfg_attr(target_os = "linux", allow(dead_code))]
pub fn open_external(url: &str) -> Result<(), String> {
    let redacted = crate::logging::redact_url(url);
    if contains_token_param(url) {
        return Err(format!("refusing to open URL containing token: {redacted}"));
    }
    if !is_safe_to_open_externally(url) {
        return Err(format!("refusing to open unsafe URL: {redacted}"));
    }
    if !global_rate_limiter().allow() {
        return Err(format!("rate limited opening external URL: {redacted}"));
    }
    open::that_detached(url).map_err(|e| format!("cannot open {redacted}: {e}"))
}

/// Validate that `path` is a regular file (not a symlink) strictly inside
/// `run_dir` after canonicalization.
pub fn validate_local_redirect(path: &Path, run_dir: &Path) -> Result<PathBuf, String> {
    let canon_run = std::fs::canonicalize(run_dir)
        .map_err(|e| format!("cannot resolve run directory {}: {e}", run_dir.display()))?;
    let sym_meta = std::fs::symlink_metadata(path)
        .map_err(|e| format!("cannot stat redirect file {}: {e}", path.display()))?;
    if !sym_meta.file_type().is_file() {
        return Err(format!(
            "refusing non-regular or symlink redirect path: {}",
            path.display()
        ));
    }
    let canon_path = std::fs::canonicalize(path)
        .map_err(|e| format!("cannot resolve redirect file {}: {e}", path.display()))?;
    if !canon_path.starts_with(&canon_run)
        || canon_path == canon_run
        || canon_path.parent() != Some(canon_run.as_path())
    {
        return Err(format!(
            "refusing redirect file outside run directory: {}",
            path.display()
        ));
    }
    let meta = std::fs::metadata(&canon_path)
        .map_err(|e| format!("cannot stat redirect file {}: {e}", canon_path.display()))?;
    if !meta.is_file() {
        return Err(format!(
            "refusing non-regular redirect file: {}",
            canon_path.display()
        ));
    }
    Ok(canon_path)
}

/// Open a local redirect HTML file strictly inside `run_dir` using the OS
/// default handler. Keeps the general `file:` ban in [`open_external`] intact.
pub fn open_local_redirect(path: &Path, run_dir: &Path) -> Result<(), String> {
    let canon = validate_local_redirect(path, run_dir)?;
    if !global_rate_limiter().allow() {
        return Err(format!(
            "rate limited opening redirect file: {}",
            canon.display()
        ));
    }
    open::that_detached(&canon)
        .map_err(|e| format!("cannot open redirect {}: {e}", canon.display()))
}

#[cfg(test)]
mod tests {
    use super::*;

    const HOSTS: &[&str] = &["127.0.0.1", "localhost", "::1"];

    #[test]
    fn webview_internal_schemes_stay_inside() {
        assert!(!is_external_url("about:blank", HOSTS, 8760));
        assert!(!is_external_url("data:text/html,<p>x</p>", HOSTS, 8760));
        assert!(!is_external_url("blob:http://127.0.0.1:8760/uuid", HOSTS, 8760));
        assert!(!is_external_url("/relative/path", HOSTS, 8760));
    }

    #[test]
    fn loopback_app_urls_are_internal() {
        assert!(!is_external_url("http://127.0.0.1:8760/", HOSTS, 8760));
        assert!(!is_external_url("http://LOCALHOST:8760/x?y#z", HOSTS, 8760));
        assert!(!is_external_url("http://[::1]:8760/api", HOSTS, 8760));
        assert!(!is_external_url("http://user@127.0.0.1:8760", HOSTS, 8760));
        assert!(!is_external_url("http://127.0.0.1/", HOSTS, 80));
        assert!(!is_external_url("https://localhost/", HOSTS, 443));
    }

    #[test]
    fn other_ports_and_hosts_are_external() {
        assert!(is_external_url("http://127.0.0.1:8761/", HOSTS, 8760));
        assert!(is_external_url("http://127.0.0.1/", HOSTS, 8760));
        assert!(is_external_url("https://example.org/", HOSTS, 8760));
        assert!(is_external_url("https://example.org:8760/", HOSTS, 8760));
        assert!(is_external_url("http://127.0.0.1.evil.com:8760/", HOSTS, 8760));
        assert!(is_external_url("http://evil.com@127.0.0.2:8760/", HOSTS, 8760));
        assert!(is_external_url("http://127.0.0.1:99999/", HOSTS, 8760));
        assert!(is_external_url("http://:8760/", HOSTS, 8760));
    }

    #[test]
    fn configured_hosts_are_honoured() {
        let hosts = ["127.0.0.1", "172.20.1.5"];
        assert!(!is_external_url("http://172.20.1.5:8760/", &hosts, 8760));
        assert!(is_external_url("http://localhost:8760/", &hosts, 8760));
    }

    #[test]
    fn custom_schemes_are_external() {
        assert!(is_external_url("mailto:a@b.c", HOSTS, 8760));
        assert!(is_external_url("zotero://select/items/1", HOSTS, 8760));
        assert!(is_external_url("file:///etc/passwd", HOSTS, 8760));
        assert!(!is_safe_to_open_externally_with("file:///etc/passwd", &[]));
        assert!(!is_safe_to_open_externally_with("JavaScript:alert(1)", &[]));
        assert!(is_safe_to_open_externally_with("https://example.org", &[]));
        assert!(is_safe_to_open_externally_with("mailto:a@b.c", &[]));
    }

    #[test]
    fn external_scheme_allowlist() {
        for refused in [
            "ms-msdt:/id PCWDiagnostic",
            "search-ms:query=secret",
            "smb://server/share",
            r"\\host\share",
            "vscode://file/etc/passwd",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "data:text/html,hi",
        ] {
            assert!(
                !is_safe_to_open_externally_with(refused, &[]),
                "should refuse {refused}"
            );
        }
        for allowed in ["https://example.org/a", "http://example.org", "mailto:a@b.c"] {
            assert!(
                is_safe_to_open_externally_with(allowed, &[]),
                "should allow {allowed}"
            );
        }
        let extra = parse_external_schemes("zotero, doi");
        assert!(is_safe_to_open_externally_with("zotero://select/1", &extra));
        assert!(is_safe_to_open_externally_with("doi:10.1/x", &extra));
        assert!(!is_safe_to_open_externally_with("smb://x", &extra));
    }

    #[test]
    fn open_rate_limiter_caps_bursts() {
        let limiter = OpenRateLimiter::new(3, Duration::from_secs(5));
        let t0 = Instant::now();
        assert!(limiter.allow_at(t0));
        assert!(limiter.allow_at(t0 + Duration::from_millis(100)));
        assert!(limiter.allow_at(t0 + Duration::from_millis(200)));
        assert!(!limiter.allow_at(t0 + Duration::from_millis(300)));
        assert!(!limiter.allow_at(t0 + Duration::from_millis(4999)));
        assert!(limiter.allow_at(t0 + Duration::from_secs(5)));
    }

    #[test]
    fn backslash_authority_is_external() {
        assert!(is_external_url(
            r"http://evil.com\@127.0.0.1:8760/",
            HOSTS,
            8760
        ));
        let parts = split_http_url(r"http://evil.com\@127.0.0.1:8760/").unwrap();
        assert_eq!(parts.host, "evil.com");
    }

    #[test]
    fn tabs_newlines_stripped() {
        assert!(!is_external_url(
            "http://127.0.0.1:\t8760/pa\nth",
            HOSTS,
            8760
        ));
        assert!(is_external_url(
            "ht\tp://evil.com\r/\n@127.0.0.1:8760/",
            HOSTS,
            8760
        ));
        assert!(split_http_url("http://127.0.0.1:8760/\x00evil").is_none());
        assert!(!is_safe_to_open_externally_with("https://example.org/\x1b[31m", &[]));
    }

    #[test]
    fn split_and_rewrite() {
        let parts = split_http_url("https://Example.org").unwrap();
        assert_eq!(parts.host, "Example.org");
        assert_eq!(parts.port, 443);
        assert_eq!(parts.rest, "");
        assert_eq!(
            rewrite_url_host("http://127.0.0.1:8760/app?x=1", "172.20.1.5").unwrap(),
            "http://172.20.1.5:8760/app?x=1"
        );
        assert_eq!(
            rewrite_url_host("http://127.0.0.1:8760", "::1").unwrap(),
            "http://[::1]:8760/"
        );
        assert!(split_http_url("http://a:b:c/").is_none());
        assert!(split_http_url("ftp://host/").is_none());
        assert_eq!(url_host("::1"), "[::1]");
        assert_eq!(
            extract_http_url("OpenSciDesk running at\n  http://127.0.0.1:8760/?token=x\n").as_deref(),
            Some("http://127.0.0.1:8760/?token=x")
        );
        assert_eq!(
            extract_http_url("open (http://127.0.0.1:8760/?token=y) [ready]").as_deref(),
            Some("http://127.0.0.1:8760/?token=y")
        );
        assert_eq!(extract_http_url("not running"), None);
        assert_eq!(url_host("127.0.0.1"), "127.0.0.1");
    }

    #[test]
    fn same_origin_matches_across_redirects_and_queries() {
        assert!(is_same_origin(
            "http://127.0.0.1:8760/",
            "http://127.0.0.1:8760/?token=abc"
        ));
        assert!(is_same_origin(
            "http://LOCALHOST:8760/app/chat",
            "http://localhost:8760/?token=abc"
        ));
        assert!(!is_same_origin(
            "http://127.0.0.1:8761/",
            "http://127.0.0.1:8760/"
        ));
        assert!(!is_same_origin(
            "http://localhost:8760/",
            "http://127.0.0.1:8760/"
        ));
        assert!(!is_same_origin("about:blank", "http://127.0.0.1:8760/"));
    }

    #[test]
    fn open_external_refuses_token_urls() {
        let err = open_external("http://127.0.0.1:8760/#token=secret123").unwrap_err();
        assert!(err.contains("token"));
        assert!(!err.contains("secret123"));
        let err_q = open_external("http://127.0.0.1:8760/?a=1&TOKEN=secret123").unwrap_err();
        assert!(err_q.contains("token"));
        assert!(!err_q.contains("secret123"));
    }

    #[test]
    fn validate_local_redirect_enforces_run_dir_and_blocks_symlinks() {
        let tmp = crate::manifest::test_support::TempDir::new("redirect-policy");
        let run_dir = tmp.path().join("run");
        let outside = tmp.path().join("outside");
        std::fs::create_dir_all(&run_dir).unwrap();
        std::fs::create_dir_all(&outside).unwrap();

        let good = run_dir.join("redirect-1.html");
        std::fs::write(&good, "<html></html>").unwrap();
        assert!(validate_local_redirect(&good, &run_dir).is_ok());

        let bad = outside.join("redirect-2.html");
        std::fs::write(&bad, "<html></html>").unwrap();
        assert!(validate_local_redirect(&bad, &run_dir).is_err());

        // Traversal attempt `run/../outside/redirect-2.html` must be rejected.
        let traversal = run_dir.join("..").join("outside").join("redirect-2.html");
        assert!(validate_local_redirect(&traversal, &run_dir).is_err());

        // Directory inside run_dir must be rejected.
        let sub = run_dir.join("sub");
        std::fs::create_dir_all(&sub).unwrap();
        assert!(validate_local_redirect(&sub, &run_dir).is_err());

        #[cfg(unix)]
        {
            use std::os::unix::fs::symlink;
            let link = run_dir.join("redirect-link.html");
            symlink(&bad, &link).unwrap();
            assert!(validate_local_redirect(&link, &run_dir).is_err());
        }
    }
}
