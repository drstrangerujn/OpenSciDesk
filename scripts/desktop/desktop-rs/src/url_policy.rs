//! Navigation policy: decide which URLs stay inside the WebView and which are
//! handed to the system default browser.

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

/// Split an absolute `http`/`https` URL. Returns `None` for other schemes or
/// malformed authorities (empty host, invalid port).
pub fn split_http_url(url: &str) -> Option<HttpUrlParts> {
    let url = url.trim();
    let scheme = url_scheme(url)?;
    let default_port = match scheme.as_str() {
        "http" => 80,
        "https" => 443,
        _ => return None,
    };
    let after = url[scheme.len() + 1..].strip_prefix("//")?;
    let end = after.find(['/', '?', '#']).unwrap_or(after.len());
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

/// True when `url` must open outside the WebView.
///
/// `about:`, `data:` and `blob:` URLs stay inside. `http(s)` URLs stay inside
/// only when the host matches one of `allowed_hosts` (case-insensitive) and the
/// effective port equals `app_port`. Everything else is external.
pub fn is_external_url(url: &str, allowed_hosts: &[&str], app_port: u16) -> bool {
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

/// True when an external URL may be handed to the OS opener. Script and local
/// file schemes are never forwarded, to avoid executing content from a page.
pub fn is_safe_to_open_externally(url: &str) -> bool {
    !matches!(
        url_scheme(url).as_deref(),
        None | Some("javascript") | Some("vbscript") | Some("file")
    )
}

/// Replace the host of an `http(s)` URL, keeping scheme, port and path.
pub fn rewrite_url_host(url: &str, new_host: &str) -> Option<String> {
    let parts = split_http_url(url)?;
    let host = if new_host.contains(':') && !new_host.starts_with('[') {
        format!("[{new_host}]")
    } else {
        new_host.to_string()
    };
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
pub fn extract_http_url(output: &str) -> Option<String> {
    output
        .split_whitespace()
        .map(|token| token.trim_matches(|c| matches!(c, '"' | '\'' | '<' | '>' | ',')))
        .find(|token| split_http_url(token).is_some())
        .map(str::to_string)
}

/// Open a URL in the system default handler without blocking.
pub fn open_external(url: &str) -> Result<(), String> {
    if !is_safe_to_open_externally(url) {
        return Err(format!("refusing to open unsafe URL: {url}"));
    }
    open::that_detached(url).map_err(|e| format!("cannot open {url}: {e}"))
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
        assert!(!is_safe_to_open_externally("file:///etc/passwd"));
        assert!(!is_safe_to_open_externally("JavaScript:alert(1)"));
        assert!(is_safe_to_open_externally("https://example.org"));
        assert!(is_safe_to_open_externally("mailto:a@b.c"));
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
        assert_eq!(extract_http_url("not running"), None);
        assert_eq!(url_host("127.0.0.1"), "127.0.0.1");
    }
}
