//! Is a running server the one that belongs to this user's data directory?
//!
//! `/health` names the app and its version only. On a shared computer another
//! user's server answers it just the same, so a healthy answer on the
//! preferred port is no reason to open that server. Its data directory says
//! which process is ours: the server writes `openai4s.pid` and `daemon.json`
//! there. The launcher reads them directly where it can; across the WSL
//! border `openscidesk status` reads them.

/// Port of the live server recorded in a data directory.
///
/// `pid_file` and `daemon_json` are the contents of the two files.
/// `daemon.json` is a best-effort sidecar: without a record of this process
/// its server is assumed on the `preferred` port.
#[cfg(any(unix, test))]
pub fn recorded_port(
    pid_file: Option<&str>,
    daemon_json: Option<&str>,
    preferred: u16,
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
        .or(Some(preferred))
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

/// Read the exit code and the output of `openscidesk status`.
#[cfg(any(target_os = "windows", test))]
pub fn parse_status(code: Option<i32>, output: &str) -> DaemonStatus {
    match code {
        Some(0) => output
            .lines()
            .find(|line| line.trim_start().starts_with("daemon: running"))
            .and_then(crate::url_policy::extract_http_url)
            .and_then(|url| crate::url_policy::split_http_url(&url))
            .map_or(DaemonStatus::NotRunning, |parts| DaemonStatus::Running(parts.port)),
        Some(2) if output.contains("alive but /health unreachable") => DaemonStatus::Unresponsive,
        _ => DaemonStatus::NotRunning,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const ALIVE: fn(i32) -> bool = |_| true;

    #[test]
    fn a_live_record_names_the_port() {
        let port = |json| recorded_port(Some("42\n"), json, 8760, |pid| pid == 42);
        assert_eq!(port(Some(r#"{"pid": 42, "port": 9001}"#)), Some(9001));
        // The sidecar is missing, broken, of an earlier process or nonsense.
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
            assert_eq!(port(json), Some(8760), "{json:?}");
        }
    }

    #[test]
    fn no_live_process_means_no_server() {
        let json = Some(r#"{"pid": 42, "port": 9001}"#);
        assert_eq!(recorded_port(Some("42"), json, 8760, |_| false), None);
        assert_eq!(recorded_port(None, json, 8760, ALIVE), None);
        // kill(0, 0) and kill(-1, 0) address whole groups and would succeed.
        for pid in ["", "abc", "0", "-1", "-42", "99999999999"] {
            assert_eq!(recorded_port(Some(pid), json, 8760, ALIVE), None, "{pid:?}");
        }
    }

    #[test]
    fn status_names_the_port_of_our_server() {
        // Printed by `openai4s status` (openai4s/cli/main.py, cmd_status).
        let running = "daemon: running (pid 42) at http://127.0.0.1:9001/\n  \
                       open     : run `openai4s url` for the sign-in URL\n  \
                       model    : gpt-5\n  data_dir : /home/me/.openscidesk\n";
        assert_eq!(parse_status(Some(0), running), DaemonStatus::Running(9001));
        assert_eq!(
            parse_status(Some(0), "daemon: running (pid 42) at http://[::1]:9001/\n"),
            DaemonStatus::Running(9001)
        );
        let warned = format!("wsl: proxy http://10.0.0.1:3128/ was not mirrored\n{running}");
        assert_eq!(parse_status(Some(0), &warned), DaemonStatus::Running(9001));
        assert_eq!(
            parse_status(Some(2), "daemon: pid 42 alive but /health unreachable\n"),
            DaemonStatus::Unresponsive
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
