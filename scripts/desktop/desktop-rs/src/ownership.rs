//! Is a running server the one that belongs to this user's data directory?
//!
//! `/v2/health` names the app, version, and boot_id only. On a shared computer
//! another user's server answers it just the same, so a healthy answer on the
//! preferred port is no reason to open that server. Its data directory says
//! which process is ours: v1 writes `v1/run/server.json` (and legacy v0.6 wrote
//! `openai4s.pid` and `daemon.json`). The launcher reads them directly where it
//! can; across the WSL border `openscidesk status` reads them.

/// Port of the live legacy server recorded in a data directory.
///
/// `pid_file` and `daemon_json` are the contents of the two files.
/// Returns `None` unless `daemon.json` exists and matches the live PID so a
/// reused OS PID is never mistaken for our server.
#[cfg(any(unix, test))]
pub fn recorded_port(
    pid_file: Option<&str>,
    daemon_json: Option<&str>,
    is_alive: impl Fn(i32) -> bool,
) -> Option<u16> {
    let pid = pid_file?.trim().parse::<i32>().ok()?;
    if pid <= 0 || !is_alive(pid) {
        return None;
    }
    daemon_json
        .and_then(|text| serde_json::from_str::<serde_json::Value>(text).ok())
        .filter(|value| value.get("pid").and_then(serde_json::Value::as_i64) == Some(pid.into()))
        .and_then(|value| value.get("port").and_then(serde_json::Value::as_u64))
        .and_then(|port| u16::try_from(port).ok())
        .filter(|port| *port != 0)
}

/// What `openscidesk status` says about the server of its data directory.
#[cfg(any(target_os = "windows", test))]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DaemonStatus {
    /// Alive and answering on this port.
    Running(u16),
    /// The process is alive, but it did not answer in time.
    Unresponsive,
    /// There is none, or the command itself failed.
    NotRunning,
}

/// Read the exit code and the output of `openscidesk status` (supports both
/// `status --json` and legacy text output).
#[cfg(any(target_os = "windows", test))]
pub fn parse_status(code: Option<i32>, output: &str) -> DaemonStatus {
    let trimmed = output.trim();
    if let Ok(value) = serde_json::from_str::<serde_json::Value>(trimmed) {
        if let Some(obj) = value.as_object() {
            let running = obj
                .get("running")
                .and_then(serde_json::Value::as_bool)
                .unwrap_or(code == Some(0));
            if !running {
                return DaemonStatus::NotRunning;
            }
            let reachable = obj
                .get("healthy")
                .or_else(|| obj.get("reachable"))
                .and_then(serde_json::Value::as_bool);
            if reachable == Some(false) || code == Some(2) {
                return DaemonStatus::Unresponsive;
            }
            if code == Some(0) {
                if let Some(port) = obj
                    .get("port")
                    .and_then(serde_json::Value::as_u64)
                    .and_then(|p| u16::try_from(p).ok())
                    .filter(|p| *p != 0)
                {
                    return DaemonStatus::Running(port);
                }
            }
            return DaemonStatus::NotRunning;
        }
    }
    match code {
        Some(0) => output
            .lines()
            .find(|line| line.trim_start().starts_with("daemon: running"))
            .and_then(crate::url_policy::extract_http_url)
            .and_then(|url| crate::url_policy::split_http_url(&url))
            .map_or(DaemonStatus::NotRunning, |parts| DaemonStatus::Running(parts.port)),
        Some(2)
            if output.contains("alive but /health unreachable")
                || output.contains("alive but /v2/health unreachable") =>
        {
            DaemonStatus::Unresponsive
        }
        _ => DaemonStatus::NotRunning,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const ALIVE: fn(i32) -> bool = |_| true;

    #[test]
    fn a_live_record_names_the_port() {
        let port = |json| recorded_port(Some("42\n"), json, |pid| pid == 42);
        assert_eq!(port(Some(r#"{"pid": 42, "port": 9001}"#)), Some(9001));
        // Missing, broken, or mismatched sidecar must return None (PID-reuse guard).
        for json in [
            None,
            Some(""),
            Some("{"),
            Some(r#"{"pid": 41, "port": 9001}"#),
            Some(r#"{"pid": 42}"#),
            Some(r#"{"pid": 42, "port": 0}"#),
            Some(r#"{"pid": 42, "port": 70000}"#),
            Some(r#"{"pid": 42, "port": "9001"}"#),
        ] {
            assert_eq!(port(json), None, "{json:?}");
        }
    }

    #[test]
    fn no_live_process_means_no_server() {
        let json = Some(r#"{"pid": 42, "port": 9001}"#);
        assert_eq!(recorded_port(Some("42"), json, |_| false), None);
        assert_eq!(recorded_port(None, json, ALIVE), None);
        // kill(0, 0) and kill(-1, 0) address whole groups and would succeed.
        for pid in ["", "abc", "0", "-1", "-42", "99999999999"] {
            assert_eq!(recorded_port(Some(pid), json, ALIVE), None, "{pid:?}");
        }
    }

    #[test]
    fn status_names_the_port_of_our_server() {
        // Printed by `openscidesk status`.
        let running = "daemon: running (pid 42) at http://127.0.0.1:9001/\n  \
                       open     : run `openscidesk url` for the sign-in URL\n  \
                       model    : gpt-5\n  data_dir : /home/me/.openscidesk\n";
        assert_eq!(parse_status(Some(0), running), DaemonStatus::Running(9001));
        assert_eq!(
            parse_status(Some(0), "daemon: running (pid 42) at http://[::1]:9001/\n"),
            DaemonStatus::Running(9001)
        );
        let warned = format!("wsl: proxy http://10.0.0.1:3128/ was not mirrored\n{running}");
        assert_eq!(parse_status(Some(0), &warned), DaemonStatus::Running(9001));
        assert_eq!(
            parse_status(Some(2), "daemon: pid 42 alive but /v2/health unreachable\n"),
            DaemonStatus::Unresponsive
        );
        assert_eq!(
            parse_status(Some(2), "daemon: pid 42 alive but /health unreachable\n"),
            DaemonStatus::Unresponsive
        );
        // JSON contract (`openscidesk status --json`).
        assert_eq!(
            parse_status(Some(0), r#"{"running":true,"pid":42,"port":9001,"healthy":true}"#),
            DaemonStatus::Running(9001)
        );
        assert_eq!(
            parse_status(Some(2), r#"{"running":true,"pid":42,"port":9001,"healthy":false}"#),
            DaemonStatus::Unresponsive
        );
        assert_eq!(
            parse_status(Some(1), r#"{"running":false}"#),
            DaemonStatus::NotRunning
        );
    }

    #[test]
    fn anything_else_is_not_our_server() {
        for (code, output) in [
            (Some(1), "daemon: not running\n"),
            (Some(0), ""),
            (Some(0), "hello http://127.0.0.1:8760/\n"),
            (Some(0), "daemon: running (pid 42) at \n"),
            (Some(2), "bootstrap: unknown command\n"),
            (Some(127), "daemon: running (pid 42) at http://127.0.0.1:9001/\n"),
            (None, "daemon: running (pid 42) at http://127.0.0.1:9001/\n"),
        ] {
            assert_eq!(parse_status(code, output), DaemonStatus::NotRunning, "{code:?} {output:?}");
        }
    }
}
