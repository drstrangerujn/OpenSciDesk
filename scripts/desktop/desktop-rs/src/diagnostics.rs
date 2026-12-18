//! Redacted diagnostics bundle written to `logs/diagnostics.txt`.

use crate::logging;
use std::path::{Path, PathBuf};

/// Inputs for a diagnostics report.
pub struct DiagnosticsInfo<'a> {
    pub logs_dir: &'a Path,
    pub shell_version: &'a str,
    pub server_version: Option<&'a str>,
    pub webview_version: Option<&'a str>,
    pub wsl_kind: Option<&'a str>,
    pub port: Option<u16>,
}

fn tail_lines(path: &Path, max_lines: usize) -> Vec<String> {
    let Ok(bytes) = std::fs::read(path) else {
        return Vec::new();
    };
    let slice = if bytes.len() > 64 * 1024 {
        &bytes[bytes.len() - 64 * 1024..]
    } else {
        &bytes[..]
    };
    let text = String::from_utf8_lossy(slice);
    let mut lines: Vec<String> = text
        .lines()
        .rev()
        .take(max_lines)
        .map(logging::redact_line)
        .collect();
    lines.reverse();
    lines
}

/// Write `logs_dir/diagnostics.txt` with versions, environment and the last
/// 40 lines of each known log with URLs/secrets redacted.
pub fn write_diagnostics(info: &DiagnosticsInfo<'_>) -> Result<PathBuf, String> {
    std::fs::create_dir_all(info.logs_dir)
        .map_err(|e| format!("cannot create {}: {e}", info.logs_dir.display()))?;
    let mut out = String::new();
    out.push_str("OpenSciDesk diagnostics\n");
    out.push_str(&format!("generated: {}\n", logging::now_utc()));
    out.push_str(&format!("shell_version: {}\n", info.shell_version));
    out.push_str(&format!(
        "server_version: {}\n",
        info.server_version.unwrap_or("unknown")
    ));
    out.push_str(&format!(
        "webview_version: {}\n",
        info.webview_version.unwrap_or("unknown")
    ));
    out.push_str(&format!("os: {} {}\n", std::env::consts::OS, std::env::consts::ARCH));
    out.push_str(&format!(
        "wsl_probe_kind: {}\n",
        info.wsl_kind.unwrap_or("n/a")
    ));
    out.push_str(&format!(
        "port: {}\n",
        info.port.map(|p| p.to_string()).unwrap_or_else(|| "unknown".into())
    ));
    for name in logging::LOG_FILES {
        out.push_str(&format!("\n--- last 40 lines of {name} ---\n"));
        for line in tail_lines(&info.logs_dir.join(name), 40) {
            out.push_str(&line);
            out.push('\n');
        }
    }
    let path = info.logs_dir.join("diagnostics.txt");
    std::fs::write(&path, out).map_err(|e| format!("cannot write {}: {e}", path.display()))?;
    Ok(path)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::manifest::test_support::TempDir;

    #[test]
    fn diagnostics_redacts_logs() {
        let tmp = TempDir::new("diag");
        let logs = tmp.path().join("logs");
        std::fs::create_dir_all(&logs).unwrap();
        std::fs::write(
            logs.join("desktop.log"),
            "open http://u:p@127.0.0.1:8760/?token=secret\n",
        )
        .unwrap();
        let path = write_diagnostics(&DiagnosticsInfo {
            logs_dir: &logs,
            shell_version: "0.4.0",
            server_version: Some("0.4.0"),
            webview_version: None,
            wsl_kind: None,
            port: Some(8760),
        })
        .unwrap();
        let text = std::fs::read_to_string(path).unwrap();
        assert!(text.contains("shell_version: 0.4.0"));
        assert!(text.contains("http://127.0.0.1:8760/"));
        assert!(!text.contains("token=secret"));
        assert!(!text.contains("u:p@"));
    }
}
