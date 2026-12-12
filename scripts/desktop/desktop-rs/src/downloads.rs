//! Helpers for routing WebView downloads into the user's Downloads folder.

use std::path::{Path, PathBuf};

/// `~/Downloads` (or `%USERPROFILE%\Downloads`), falling back to the temp dir.
pub fn downloads_dir() -> PathBuf {
    crate::config::env_first(&["HOME", "USERPROFILE"])
        .map(|home| PathBuf::from(home).join("Downloads"))
        .unwrap_or_else(std::env::temp_dir)
}

fn hex_value(byte: u8) -> Option<u8> {
    match byte {
        b'0'..=b'9' => Some(byte - b'0'),
        b'a'..=b'f' => Some(byte - b'a' + 10),
        b'A'..=b'F' => Some(byte - b'A' + 10),
        _ => None,
    }
}

fn percent_decode(text: &str) -> String {
    let bytes = text.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let (Some(hi), Some(lo)) = (hex_value(bytes[i + 1]), hex_value(bytes[i + 2])) {
                out.push(hi << 4 | lo);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// Make a download name safe for any file system.
pub fn sanitize_file_name(name: &str) -> String {
    let cleaned: String = name
        .chars()
        .map(|c| {
            if c.is_control() || matches!(c, '<' | '>' | ':' | '"' | '/' | '\\' | '|' | '?' | '*') {
                '_'
            } else {
                c
            }
        })
        .collect();
    let cleaned = cleaned.trim().trim_matches('.').trim().to_string();
    if cleaned.is_empty() {
        "download".to_string()
    } else {
        cleaned
    }
}

/// File name suggested by the last path segment of a URL.
pub fn file_name_from_url(url: &str) -> Option<String> {
    let without_fragment = url.split(['?', '#']).next().unwrap_or(url);
    let path = without_fragment
        .split_once("://")
        .map(|(_, rest)| rest.split_once('/').map(|(_, p)| p).unwrap_or(""))
        .unwrap_or(without_fragment);
    path.rsplit('/')
        .find(|segment| !segment.is_empty())
        .map(percent_decode)
        .map(|name| sanitize_file_name(&name))
}

/// `dir/name`, or `dir/stem (n).ext` if that already exists.
pub fn unique_path(dir: &Path, name: &str) -> PathBuf {
    let name = sanitize_file_name(name);
    let candidate = dir.join(&name);
    if !candidate.exists() {
        return candidate;
    }
    let (stem, ext) = match name.rsplit_once('.') {
        Some((stem, ext)) if !stem.is_empty() => (stem.to_string(), format!(".{ext}")),
        _ => (name.clone(), String::new()),
    };
    (1..10_000)
        .map(|n| dir.join(format!("{stem} ({n}){ext}")))
        .find(|p| !p.exists())
        .unwrap_or(candidate)
}

/// Destination for a download given the URL and the engine's suggested path.
pub fn download_destination(dir: &Path, url: &str, suggested: &Path) -> PathBuf {
    let name = suggested
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .filter(|n| !n.trim().is_empty())
        .or_else(|| file_name_from_url(url))
        .unwrap_or_else(|| "download".to_string());
    unique_path(dir, &name)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::manifest::test_support::TempDir;

    #[test]
    fn sanitizes_names() {
        assert_eq!(sanitize_file_name("../etc/passwd"), "_etc_passwd");
        assert_eq!(sanitize_file_name("  .. "), "download");
        assert_eq!(sanitize_file_name("a:b*c?.csv"), "a_b_c_.csv");
        assert_eq!(sanitize_file_name("结果 表.xlsx"), "结果 表.xlsx");
    }

    #[test]
    fn names_from_urls() {
        assert_eq!(
            file_name_from_url("http://127.0.0.1:8760/files/report%20v2.pdf?x=1#y").as_deref(),
            Some("report v2.pdf")
        );
        assert_eq!(file_name_from_url("http://127.0.0.1:8760/"), None);
        assert_eq!(file_name_from_url("blob:abc").as_deref(), Some("blob_abc"));
        assert_eq!(percent_decode("100%"), "100%");
        assert_eq!(percent_decode("%e4%b8%ad"), "中");
    }

    #[test]
    fn unique_paths_do_not_overwrite() {
        let tmp = TempDir::new("dl");
        let first = unique_path(tmp.path(), "data.csv");
        assert_eq!(first, tmp.path().join("data.csv"));
        std::fs::write(&first, b"x").unwrap();
        assert_eq!(unique_path(tmp.path(), "data.csv"), tmp.path().join("data (1).csv"));
        std::fs::write(tmp.path().join("noext"), b"x").unwrap();
        assert_eq!(unique_path(tmp.path(), "noext"), tmp.path().join("noext (1)"));
        assert_eq!(
            download_destination(tmp.path(), "http://h/x/data.csv", Path::new("")),
            tmp.path().join("data (1).csv")
        );
        assert_eq!(
            download_destination(tmp.path(), "http://h/x/y", Path::new("/tmp/report.pdf")),
            tmp.path().join("report.pdf")
        );
    }
}
