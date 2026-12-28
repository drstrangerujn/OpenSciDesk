//! Helpers for routing WebView downloads into the user's Downloads folder.

use std::path::{Path, PathBuf};

/// `~/Downloads` (or `%USERPROFILE%\Downloads`), falling back to the temp dir.
#[cfg(target_os = "macos")]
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

const MAX_NAME_BYTES: usize = 255;

fn truncate_to_bytes(text: &str, max_bytes: usize) -> String {
    if text.len() <= max_bytes {
        return text.to_string();
    }
    let mut out = String::new();
    for c in text.chars() {
        if out.len() + c.len_utf8() > max_bytes {
            break;
        }
        out.push(c);
    }
    out
}

/// Truncate a file name to at most 255 bytes while preserving its extension.
pub fn truncate_file_name(name: &str) -> String {
    if name.len() <= MAX_NAME_BYTES {
        return name.to_string();
    }
    let (stem, ext) = match name.rsplit_once('.') {
        Some((stem, ext)) if !stem.is_empty() && !ext.is_empty() => (stem, format!(".{ext}")),
        _ => (name, String::new()),
    };
    let ext = if ext.len() + 1 > MAX_NAME_BYTES {
        String::new()
    } else {
        ext
    };
    let budget = MAX_NAME_BYTES.saturating_sub(ext.len());
    let stem = truncate_to_bytes(stem, budget);
    let stem = if stem.is_empty() {
        truncate_to_bytes("download", budget)
    } else {
        stem
    };
    format!("{stem}{ext}")
}

fn is_windows_reserved_device(name: &str) -> bool {
    let stem = name.split('.').next().unwrap_or(name).trim_end().to_ascii_uppercase();
    matches!(
        stem.as_str(),
        "CON"
            | "PRN"
            | "AUX"
            | "NUL"
            | "COM1"
            | "COM2"
            | "COM3"
            | "COM4"
            | "COM5"
            | "COM6"
            | "COM7"
            | "COM8"
            | "COM9"
            | "LPT1"
            | "LPT2"
            | "LPT3"
            | "LPT4"
            | "LPT5"
            | "LPT6"
            | "LPT7"
            | "LPT8"
            | "LPT9"
    )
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
    let cleaned = if is_windows_reserved_device(&cleaned) {
        format!("_{cleaned}")
    } else {
        cleaned
    };
    let cleaned = truncate_file_name(&cleaned);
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
        .map(|n| {
            let suffix = format!(" ({n})");
            let budget = MAX_NAME_BYTES.saturating_sub(ext.len() + suffix.len());
            let stem = truncate_to_bytes(&stem, budget);
            let stem = if stem.is_empty() {
                truncate_to_bytes("download", budget)
            } else {
                stem
            };
            dir.join(format!("{stem}{suffix}{ext}"))
        })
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
        assert_eq!(sanitize_file_name("CON"), "_CON");
        assert_eq!(sanitize_file_name("nul.txt"), "_nul.txt");
        assert_eq!(sanitize_file_name("com1.csv"), "_com1.csv");
        assert_eq!(
            file_name_from_url("http://127.0.0.1:8760/files/..%2F..%2Fetc%2Fpasswd").as_deref(),
            Some("_.._etc_passwd")
        );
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
    fn download_name_truncates_preserving_extension() {
        let long = format!("{}.csv", "a".repeat(300));
        let name = sanitize_file_name(&long);
        assert!(name.len() <= 255, "len={}", name.len());
        assert!(name.ends_with(".csv"));
        let wide = format!("{}.txt", "中".repeat(120));
        let name = sanitize_file_name(&wide);
        assert!(name.len() <= 255);
        assert!(name.ends_with(".txt"));
        assert!(std::str::from_utf8(name.as_bytes()).is_ok());
        let tmp = TempDir::new("longdl");
        let path = unique_path(tmp.path(), &long);
        let file = path.file_name().unwrap().to_string_lossy();
        assert!(file.len() <= 255);
        assert!(file.ends_with(".csv"));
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
