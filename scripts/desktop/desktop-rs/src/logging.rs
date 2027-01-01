//! Minimal append-only launcher log (no external crates).

use std::fs::{File, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

/// Format seconds since the Unix epoch as `YYYY-MM-DDTHH:MM:SSZ`.
pub fn format_utc(secs: u64) -> String {
    let days = (secs / 86_400) as i64;
    let rem = secs % 86_400;
    // Civil-from-days (Howard Hinnant).
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}Z",
        rem / 3600,
        (rem % 3600) / 60,
        rem % 60
    )
}

/// Current UTC timestamp string.
pub fn now_utc() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    format_utc(secs)
}

/// Maximum log size before startup rotation (5 MiB).
pub const MAX_LOG_BYTES: u64 = 5 * 1024 * 1024;

/// Log files rotated at startup.
pub const LOG_FILES: &[&str] = &["desktop.log", "launcher.log", "app.out", "wsl-serve.log"];

/// Strip query strings, fragments and userinfo from a URL before logging.
pub fn redact_url(url: &str) -> String {
    let trimmed = url.trim();
    if let Some(idx) = trimmed.find("://") {
        let prefix = &trimmed[..idx + 3];
        let rest = &trimmed[idx + 3..];
        let authority_end = rest.find(['/', '?', '#', '\\']).unwrap_or(rest.len());
        let authority = &rest[..authority_end];
        let after = &rest[authority_end..];
        let host = authority.rsplit('@').next().unwrap_or(authority);
        let path_end = after.find(['?', '#']).unwrap_or(after.len());
        let path = &after[..path_end];
        return format!("{prefix}{host}{path}");
    }
    if let Some(idx) = trimmed.find(':') {
        let scheme = &trimmed[..idx];
        if !scheme.is_empty()
            && scheme
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.'))
        {
            let rest = &trimmed[idx + 1..];
            let rest = rest.split(['?', '#']).next().unwrap_or("");
            return format!("{scheme}:{rest}");
        }
    }
    trimmed.split(['?', '#']).next().unwrap_or("").to_string()
}

/// Prefixes of well-known API keys and the least number of characters that
/// follows them. A long one keeps names such as `hf_hub_download` readable.
const SECRET_PREFIXES: &[(&str, usize)] = &[
    ("sk-", 13),
    ("ghp_", 12),
    ("gho_", 12),
    ("ghu_", 12),
    ("ghs_", 12),
    ("ghr_", 12),
    ("github_pat_", 20),
    ("AIza", 30),
    ("hf_", 30),
    ("nvapi-", 20),
    ("AKIA", 16),
    ("xoxb-", 12),
    ("glpat-", 12),
    ("gsk_", 16),
    ("xai-", 16),
    ("eyJ", 16),
];

/// Replace every API key or JWT inside `token`, also one between quotes, after
/// `=` or in an unspaced JSON line.
fn redact_bare_secrets(token: &str) -> String {
    let in_key = |c: char| c.is_ascii_alphanumeric() || c == '_' || c == '-';
    let mut out = String::with_capacity(token.len());
    let mut rest = token;
    while let Some(start) = rest.find(in_key) {
        let after_start = &rest[start..];
        let word_len = after_start.find(|c| !in_key(c)).unwrap_or(after_start.len());
        let word = &after_start[..word_len];
        out.push_str(&rest[..start]);

        // Detect full 3-part base64url JWTs (`eyJ... . ... . ...`) so payload
        // and signature segments are redacted together.
        if word.starts_with("eyJ") && word.len() >= 10 {
            let tail = &after_start[word_len..];
            if let Some(rest_after_dot1) = tail.strip_prefix('.') {
                let seg2_len = rest_after_dot1
                    .find(|c| !in_key(c))
                    .unwrap_or(rest_after_dot1.len());
                let after_seg2 = &rest_after_dot1[seg2_len..];
                if seg2_len > 0 {
                    if let Some(rest_after_dot2) = after_seg2.strip_prefix('.') {
                        let seg3_len = rest_after_dot2
                            .find(|c| !in_key(c))
                            .unwrap_or(rest_after_dot2.len());
                        if seg3_len > 0 {
                            let consumed = word_len + 1 + seg2_len + 1 + seg3_len;
                            out.push_str("***");
                            rest = &after_start[consumed..];
                            continue;
                        }
                    }
                }
            }
        }

        let secret = SECRET_PREFIXES.iter().any(|(prefix, min)| {
            word.strip_prefix(prefix).is_some_and(|key| key.len() >= *min)
        });
        out.push_str(if secret { "***" } else { word });
        rest = &after_start[word_len..];
    }
    out.push_str(rest);
    out
}

fn is_secret_key(key: &str) -> bool {
    let cleaned = key
        .trim_matches(|c: char| !c.is_ascii_alphanumeric() && c != '_' && c != '-')
        .to_ascii_lowercase();
    [
        "token",
        "password",
        "passwd",
        "secret",
        "api_key",
        "api-key",
        "apikey",
        "authorization",
        "cookie",
        "osd_session",
    ]
    .iter()
    .any(|needle| cleaned.contains(needle))
}

fn redact_quoted_kv_secrets(line: &str) -> String {
    let mut out = String::with_capacity(line.len());
    let mut rest = line;
    while let Some(colon) = rest.find(':') {
        let before = &rest[..colon];
        let after_colon = &rest[colon + 1..];
        let trimmed_before = before.trim_end();
        let matched_key = ["\\\"", "\\'", "\"", "'"].into_iter().find_map(|delim| {
            let stripped = trimmed_before.strip_suffix(delim)?;
            let start = stripped.rfind(delim)?;
            is_secret_key(&stripped[start + delim.len()..]).then_some(())
        });
        let ws_len = after_colon.len() - after_colon.trim_start().len();
        let val_part = &after_colon[ws_len..];
        let val_delim = ["\\\"", "\\'", "\"", "'"]
            .into_iter()
            .find(|delim| val_part.starts_with(delim));
        if matched_key.is_some() {
            if let Some(delim) = val_delim {
                let inner = &val_part[delim.len()..];
                let end_quote = find_closing_delim(inner, delim);
                if let Some(end_idx) = end_quote {
                    out.push_str(before);
                    out.push(':');
                    out.push_str(&after_colon[..ws_len]);
                    out.push_str(delim);
                    out.push_str("***");
                    out.push_str(delim);
                    rest = &inner[end_idx + delim.len()..];
                    continue;
                }
            }
        }
        out.push_str(before);
        out.push(':');
        rest = after_colon;
    }
    out.push_str(rest);
    out
}

fn find_closing_delim(inner: &str, delim: &str) -> Option<usize> {
    if delim.len() == 1 {
        let q = delim.chars().next()?;
        let mut escaped = false;
        for (i, ch) in inner.char_indices() {
            if escaped {
                escaped = false;
                continue;
            }
            if ch == '\\' {
                escaped = true;
            } else if ch == q {
                return Some(i);
            }
        }
        None
    } else {
        // Escaped quote delimiter such as `\"` or `\'`.
        let q = delim.as_bytes()[1];
        let bytes = inner.as_bytes();
        let mut i = 0usize;
        while i < bytes.len() {
            if bytes[i] == b'\\' {
                if i + 1 < bytes.len() && bytes[i + 1] == q {
                    return Some(i);
                }
                i += 2;
                continue;
            }
            i += 1;
        }
        None
    }
}

fn is_header_name(key: &str) -> bool {
    !key.is_empty()
        && key
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
}

fn redact_kv_pair(seg: &str) -> String {
    if let Some(eq) = seg.find('=') {
        let key = &seg[..eq];
        let val = &seg[eq + 1..];
        if is_secret_key(key) {
            return format!("{key}=***");
        }
        return format!("{key}={}", redact_bare_secrets(val));
    }
    redact_bare_secrets(seg)
}

fn redact_delimited_params(params: &str) -> String {
    let mut out = String::with_capacity(params.len());
    let mut start = 0usize;
    for (idx, ch) in params.char_indices() {
        if ch == '&' || ch == ';' {
            out.push_str(&redact_kv_pair(&params[start..idx]));
            out.push(ch);
            start = idx + ch.len_utf8();
        }
    }
    out.push_str(&redact_kv_pair(&params[start..]));
    out
}

fn redact_token(token: &str) -> String {
    let lower = token.to_ascii_lowercase();
    if lower.contains("://") || lower.starts_with("mailto:") {
        return redact_url(token);
    }
    // Relative paths with query/fragment parameters (e.g. `/x?a=1&token=S` or `/#token=S`).
    if let Some(split_at) = token.find(['?', '#']) {
        let prefix = &token[..split_at];
        let delim = &token[split_at..split_at + 1];
        let rest = &token[split_at + 1..];
        if rest.contains('=') {
            // Also handle `#...` after `?` cleanly.
            if delim == "?" {
                if let Some(hash) = rest.find('#') {
                    let query = &rest[..hash];
                    let frag = &rest[hash + 1..];
                    return format!(
                        "{prefix}?{}#{}",
                        redact_delimited_params(query),
                        redact_delimited_params(frag)
                    );
                }
            }
            return format!("{prefix}{delim}{}", redact_delimited_params(rest));
        }
    }
    if token.contains('=') {
        return redact_delimited_params(token);
    }
    if let Some(colon) = token.find(':') {
        let key = &token[..colon];
        let val = &token[colon + 1..];
        if !val.is_empty() && is_header_name(key) && is_secret_key(key) {
            return format!("{key}:***");
        }
    }
    redact_bare_secrets(token)
}

fn is_full_line_secret_header(key: &str) -> bool {
    let lower = key.to_ascii_lowercase();
    lower.contains("cookie")
        || lower.contains("authorization")
        || lower.contains("password")
        || lower.contains("passwd")
        || lower.contains("secret")
}

/// Redact URLs, auth/token headers, JSON and Python-repr secret fields, and
/// common secret tokens in a log line.
pub fn redact_line(line: &str) -> String {
    let kv_redacted = redact_quoted_kv_secrets(line);
    let mut out: Vec<String> = Vec::new();
    let mut redact_next = false;
    let mut expect_auth_scheme = false;
    let mut redact_rest_of_line = false;
    for tok in kv_redacted.split_whitespace() {
        if redact_rest_of_line {
            continue;
        }
        if redact_next {
            redact_next = false;
            out.push("***".to_string());
            continue;
        }
        if expect_auth_scheme {
            expect_auth_scheme = false;
            if tok.eq_ignore_ascii_case("bearer") || tok.eq_ignore_ascii_case("basic") {
                out.push(tok.to_string());
                out.push("***".to_string());
                redact_rest_of_line = true;
            } else {
                out.push("***".to_string());
                redact_rest_of_line = true;
            }
            continue;
        }
        if tok.eq_ignore_ascii_case("bearer") || tok.eq_ignore_ascii_case("basic") {
            redact_next = true;
            out.push(tok.to_string());
            continue;
        }
        if let Some(key) = tok.strip_suffix(':') {
            if is_header_name(key) && is_secret_key(key) {
                out.push(tok.to_string());
                if key.eq_ignore_ascii_case("authorization") {
                    expect_auth_scheme = true;
                } else if is_full_line_secret_header(key) {
                    out.push("***".to_string());
                    redact_rest_of_line = true;
                } else {
                    redact_next = true;
                }
                continue;
            }
        }
        if let Some(colon) = tok.find(':') {
            let key = &tok[..colon];
            let val = &tok[colon + 1..];
            if !val.is_empty() && is_header_name(key) && is_full_line_secret_header(key) {
                out.push(format!("{key}:***"));
                redact_rest_of_line = true;
                continue;
            }
        }
        out.push(redact_token(tok));
    }
    out.join(" ")
}

/// [`redact_line`] for each line of a longer text.
#[cfg(any(target_os = "windows", test))]
pub fn redact_lines(text: &str) -> String {
    text.lines().map(redact_line).collect::<Vec<_>>().join("\n")
}

/// Rotate `path` to `<path>.1` when it is larger than `max_bytes`.
pub fn rotate_if_larger(path: &Path, max_bytes: u64) -> bool {
    let Ok(meta) = std::fs::metadata(path) else {
        return false;
    };
    if meta.len() <= max_bytes {
        return false;
    }
    let mut backup = path.as_os_str().to_os_string();
    backup.push(".1");
    let backup = PathBuf::from(backup);
    let _ = std::fs::remove_file(&backup);
    std::fs::rename(path, &backup).is_ok()
}

/// Rotate all known launcher/server logs in `logs_dir` at startup.
pub fn rotate_logs(logs_dir: &Path) {
    for name in LOG_FILES {
        rotate_if_larger(&logs_dir.join(name), MAX_LOG_BYTES);
    }
}

/// Append-only log file writer caching an open append handle; failures are
/// silently ignored so logging can never break startup.
#[derive(Debug, Clone)]
pub struct Logger {
    path: PathBuf,
    file: Arc<Mutex<Option<File>>>,
}

impl Logger {
    pub fn new(logs_dir: &Path, file_name: &str) -> Self {
        let _ = std::fs::create_dir_all(logs_dir);
        let path = logs_dir.join(file_name);
        let _ = rotate_if_larger(&path, MAX_LOG_BYTES);
        Self {
            path,
            file: Arc::new(Mutex::new(None)),
        }
    }

    #[cfg(test)]
    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn log(&self, message: &str) {
        let mut guard = crate::config::lock_unpoisoned(&self.file);
        if guard.is_none() {
            *guard = OpenOptions::new()
                .create(true)
                .append(true)
                .open(&self.path)
                .ok();
        }
        let Some(file) = guard.as_mut() else {
            return;
        };
        let ts = now_utc();
        for line in message.lines() {
            let redacted = redact_line(line);
            if writeln!(file, "[{ts}] {redacted}").is_err() {
                *guard = None;
                return;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::manifest::test_support::TempDir;

    #[test]
    fn formats_known_timestamps() {
        assert_eq!(format_utc(0), "1970-01-01T00:00:00Z");
        assert_eq!(format_utc(951_782_400), "2000-02-29T00:00:00Z");
        assert_eq!(format_utc(1_798_761_599), "2026-12-31T23:59:59Z");
    }

    #[test]
    fn redact_url_strips_query_and_userinfo() {
        assert_eq!(
            redact_url("http://user:pass@127.0.0.1:8760/app?token=secret#frag"),
            "http://127.0.0.1:8760/app"
        );
        assert_eq!(
            redact_url("https://example.org/path?x=1"),
            "https://example.org/path"
        );
        assert_eq!(
            redact_url("http://[::1]:8760/?token=x"),
            "http://[::1]:8760/"
        );
        assert_eq!(redact_url("mailto:a@b.c?subject=x"), "mailto:a@b.c");
        assert_eq!(
            redact_line("open http://u:p@127.0.0.1:8760/?token=x password=abc"),
            "open http://127.0.0.1:8760/ password=***"
        );
        let sample_bearer = format!(
            "Authorization: {} {}.secret",
            "Bearer", "eyJhbGciOiJIUzI1NiJ9"
        );
        assert_eq!(redact_line(&sample_bearer), "Authorization: Bearer ***");
        let sample_basic = format!("{} dXNlcjpwYXNz", "Basic");
        assert_eq!(redact_line(&sample_basic), "Basic ***");
        assert_eq!(
            redact_line(r#"{"api_key": "super-secret-value", "ok": true}"#),
            r#"{"api_key": "***", "ok": true}"#
        );
        let sample_keys = format!(
            "key=ok {}{} {}{}",
            "sk-", "1234567890abcdef1234", "ghp_", "1234567890abcdef"
        );
        assert_eq!(redact_line(&sample_keys), "key=ok *** ***");
    }

    /// Made-up keys, joined here so that no scanner takes them for real ones.
    fn key(prefix: &str, len: usize) -> String {
        format!("{prefix}{}", "a1B2c3D4e5".repeat(10).split_at(len).0)
    }

    #[test]
    fn redacts_the_keys_of_every_known_service() {
        for (prefix, len) in [
            ("sk-", 20),
            ("sk-ant-api03-", 60),
            ("ghp_", 36),
            ("gho_", 36),
            ("ghs_", 36),
            ("github_pat_", 82),
            ("AIza", 35),
            ("hf_", 34),
        ] {
            let key = key(prefix, len);
            for (line, expected) in [
                (format!("using {key}"), "using ***"),
                (format!("using '{key}', retrying"), "using '***', retrying"),
                (format!("KEY={key}"), "KEY=***"),
                (format!(r#"{{"value":"{key}","n":1}}"#), r#"{"value":"***","n":1}"#),
                (format!(r#"{{"headers":["{key}"]}}"#), r#"{"headers":["***"]}"#),
                (format!("x-goog:{key};"), "x-goog:***;"),
            ] {
                assert_eq!(redact_line(&line), expected);
            }
        }
        assert_eq!(redact_line(r#"{"x-api-key": "abc"}"#), r#"{"x-api-key": "***"}"#);
        assert_eq!(redact_line("x-api-key=abc"), "x-api-key=***");
    }

    #[test]
    fn redacts_the_token_in_the_output_of_the_url_command() {
        let output = "ready\nhttp://127.0.0.1:8760/?token=abc123\nrunning-pid=42";
        assert_eq!(
            redact_lines(output),
            "ready\nhttp://127.0.0.1:8760/\nrunning-pid=42"
        );
    }

    #[test]
    fn leaves_ordinary_words_alone() {
        for line in [
            "hf_hub_download_with_resume failed",
            "sk-learn 1.5.0 (risk-assessment-pipeline)",
            "AIzawa et al.",
            "github_pat_ is a prefix",
            "L\u{fc}ftung \u{2014} caf\u{e9}_task-1",
        ] {
            assert_eq!(redact_line(line), line);
        }
    }

    #[test]
    fn rotate_if_larger() {
        let tmp = TempDir::new("rotate");
        let logs = tmp.path().join("logs");
        std::fs::create_dir_all(&logs).unwrap();
        let path = logs.join("desktop.log");
        std::fs::write(&path, b"small").unwrap();
        assert!(!super::rotate_if_larger(&path, 100));
        assert!(path.is_file());
        std::fs::write(&path, vec![b'x'; 200]).unwrap();
        assert!(super::rotate_if_larger(&path, 100));
        assert!(!path.exists());
        let backup = logs.join("desktop.log.1");
        assert_eq!(std::fs::metadata(&backup).unwrap().len(), 200);
        // Second rotation replaces the backup.
        std::fs::write(&path, vec![b'y'; 300]).unwrap();
        assert!(super::rotate_if_larger(&path, 100));
        assert_eq!(std::fs::metadata(&backup).unwrap().len(), 300);
    }

    #[test]
    fn appends_lines_and_redacts_secrets() {
        let tmp = TempDir::new("log");
        let logger = Logger::new(&tmp.path().join("logs"), "desktop.log");
        let nv = key("nvapi-", 28);
        logger.log(&format!("one\nX-OpenAI4S-Token: secret-abc {nv}"));
        let text = std::fs::read_to_string(logger.path()).unwrap();
        assert_eq!(text.lines().count(), 2);
        assert!(text.contains("X-OpenAI4S-Token: ***"));
        assert!(!text.contains("secret-abc"));
        assert!(!text.contains(&nv));
    }

    #[test]
    fn redacts_openai4s_header_python_repr_and_nvapi_keys() {
        assert_eq!(
            redact_line("X-OpenAI4S-Token: supersecret"),
            "X-OpenAI4S-Token: ***"
        );
        assert_eq!(
            redact_line("x-openai4s-token:supersecret"),
            "x-openai4s-token:***"
        );
        assert_eq!(
            redact_line("Authorization: raw-token-value"),
            "Authorization: ***"
        );
        assert_eq!(
            redact_line("{'api_key': 'secret-py-val', 'ok': True}"),
            "{'api_key': '***', 'ok': True}"
        );
        assert_eq!(
            redact_line(r#"{'token': "mixed-quote", "password": 'also-mixed'}"#),
            r#"{'token': "***", "password": '***'}"#
        );
        let nv = key("nvapi-", 30);
        assert_eq!(redact_line(&format!("key={nv}")), "key=***");
        assert_eq!(redact_line(&format!("using {nv}")), "using ***");
    }

    #[test]
    fn fixes_all_o21_redaction_leaks() {
        // 1. Query/param splitting on & and ;
        assert_eq!(redact_line("/x?a=1&token=SECRET_VAL"), "/x?a=1&token=***");
        assert_eq!(
            redact_line("theme=dark;osd_session=SECRET_COOKIE;lang=en"),
            "theme=dark;osd_session=***;lang=en"
        );
        assert_eq!(
            redact_line("/app?x=1#token=FRAG_SECRET"),
            "/app?x=1#token=***"
        );

        // 2. Full-line redaction for Cookie: headers
        assert_eq!(
            redact_line("Cookie: theme=dark; osd_session=SECRET_VAL"),
            "Cookie: ***"
        );
        assert_eq!(
            redact_line("Set-Cookie: osd_session_8760=SECRET_VAL; HttpOnly; SameSite=Strict"),
            "Set-Cookie: ***"
        );

        // 3. Full-line redaction for Authorization: headers regardless of scheme
        assert_eq!(
            redact_line("Authorization: Token SECRET_TOK"),
            "Authorization: ***"
        );
        assert_eq!(
            redact_line(r#"Authorization: Digest username="u", response="SECRET_HASH""#),
            "Authorization: ***"
        );
        assert_eq!(
            redact_line("Authorization: Bearer tok1 extra_part"),
            "Authorization: Bearer ***"
        );

        // 4. osd_session and osd_session_<port> keys
        assert_eq!(redact_line("osd_session=SECRET_SESS"), "osd_session=***");
        assert_eq!(
            redact_line("osd_session_8760=SECRET_SESS"),
            "osd_session_8760=***"
        );

        // 5. JSON escaped quotes
        assert_eq!(
            redact_line(r#"{\"token\": \"SECRET_ESC\", \"ok\": true}"#),
            r#"{\"token\": \"***\", \"ok\": true}"#
        );

        // 6. Full-line redaction for multi-word password/passwd/secret headers
        assert_eq!(redact_line("password: two words secret"), "password: ***");
        assert_eq!(redact_line("passwd: alpha beta gamma"), "passwd: ***");
        assert_eq!(redact_line("secret: very secret phrase"), "secret: ***");

        // 7. New secret prefixes: AKIA, xoxb-, glpat-, gsk_, xai-, eyJ (JWT)
        for (prefix, len) in [
            ("AKIA", 16),
            ("xoxb-", 20),
            ("glpat-", 20),
            ("gsk_", 24),
            ("xai-", 24),
        ] {
            let k = key(prefix, len);
            let out = redact_line(&format!("found {k} here"));
            assert_eq!(out, "found *** here", "failed to redact prefix {prefix}");
        }
        let jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0In0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c";
        let jwt_out = redact_line(&format!("jwt={jwt}"));
        assert_eq!(jwt_out, "jwt=***");
        assert!(!jwt_out.contains("SflKxw"));
    }
}
