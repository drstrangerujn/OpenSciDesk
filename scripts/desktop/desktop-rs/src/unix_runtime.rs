//! Shared Unix Python runtime helper used by both the Linux supervisor and the
//! macOS WKWebView shell.

use crate::config::{self, Config};
use crate::health::{self, HealthIdentity, HealthProbeResult};
use crate::logging::{self, Logger};
use crate::ownership;
use crate::process_util::{run_with_timeout, spawn_managed, CmdOutput, ManagedChild};
use crate::url_policy;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Duration;

const CLI_TIMEOUT: Duration = Duration::from_secs(35);

/// Result of checking whether a same-version server is already listening.
pub enum ReuseOutcome {
    Reused(String),
    NotRunning,
    StopFailed(String),
}

/// Port of the live server that owns `data_dir`, or `None` when there is none.
/// A process of another user cannot be signalled, so a stale pid that was
/// reused does not pass either.
fn own_server_port(data_dir: &Path, preferred: u16) -> Option<u16> {
    let read = |name: &str| std::fs::read_to_string(data_dir.join(name)).ok();
    ownership::recorded_port(
        read("openai4s.pid").as_deref(),
        read("daemon.json").as_deref(),
        preferred,
        |pid| unsafe { libc::kill(pid, 0) } == 0,
    )
}

/// Bundled Python runtime rooted at `python` and `src`.
pub struct PythonRuntime {
    pub python: PathBuf,
    pub src: PathBuf,
    pub config: Config,
    pub enforce_sandbox: bool,
}

impl PythonRuntime {
    pub fn validate(&self) -> Result<(), String> {
        if !self.python.is_file() || !self.src.is_dir() {
            return Err(format!(
                "The bundled runtime is missing:\n{}\n{}",
                self.python.display(),
                self.src.display()
            ));
        }
        Ok(())
    }

    pub fn app_out(&self) -> PathBuf {
        self.config.logs_dir().join("app.out")
    }

    pub fn command(&self, port: u16, nonce: Option<&str>) -> Command {
        let mut cmd = Command::new(&self.python);
        let bin_dir = self.python.parent().map(Path::to_path_buf).unwrap_or_default();
        let existing = std::env::var_os("PATH")
            .unwrap_or_else(|| "/usr/bin:/bin:/usr/sbin:/sbin".into());
        let mut paths = vec![bin_dir];
        paths.extend(std::env::split_paths(&existing));
        let path = std::env::join_paths(paths).unwrap_or(existing);
        let data = config::ensure_data_dir_path(&self.config.data_dir);
        let no_proxy = config::merge_no_proxy(
            config::env_first(&["NO_PROXY", "no_proxy"]).as_deref(),
        );
        cmd.env_remove("PYTHONHOME")
            .env("PATH", path)
            .env("PYTHONPATH", &self.src)
            .env("OPENAI4S_DATA_DIR", &data)
            .env("OPENSCIDESK_DATA_DIR", &data)
            .env("OPENAI4S_HOST", &self.config.bind_host)
            .env("OPENAI4S_PORT", port.to_string())
            .env(config::SLIM_RUNTIME_ENV, config::slim_runtime_value())
            .env("NO_PROXY", &no_proxy)
            .env("no_proxy", &no_proxy)
            .env("PYTHONUSERBASE", data.join("pysite"))
            .env("PYTHONPYCACHEPREFIX", data.join("pycache"))
            .env("MPLBACKEND", "Agg")
            .current_dir(&data);
        if self.enforce_sandbox {
            cmd.env("OPENAI4S_KERNEL_SANDBOX", "enforce");
        }
        if let Some(nonce) = nonce {
            cmd.env("OPENSCIDESK_LAUNCH_NONCE", nonce);
        }
        cmd
    }

    pub fn cli_with_timeout(&self, port: u16, sub: &str, timeout: Duration) -> Option<CmdOutput> {
        let mut cmd = self.command(port, None);
        cmd.args(["-P", "-m", "openscidesk", sub]);
        run_with_timeout(&mut cmd, timeout).ok()
    }

    pub fn cli(&self, port: u16, sub: &str) -> Option<CmdOutput> {
        self.cli_with_timeout(port, sub, CLI_TIMEOUT)
    }

    pub fn resolve_url(&self, port: u16) -> String {
        if let Some(url) = config::build_direct_launch_url(
            &self.config.data_dir,
            &self.config.client_host,
            port,
        ) {
            return url;
        }
        self.cli(port, "url")
            .filter(CmdOutput::success)
            .and_then(|out| url_policy::extract_http_url(&out.stdout_lossy()))
            .unwrap_or_else(|| {
                format!(
                    "http://{}:{port}/",
                    url_policy::url_host(&self.config.client_host)
                )
            })
    }

    /// Reuse an already-healthy server of the same `version`, or stop our own
    /// unhealthy/outdated instance and verify it stopped before spawning.
    /// Never calls `stop` on another user's server.
    pub fn try_reuse_or_stop_stale(&self, version: &str, logger: &Logger) -> ReuseOutcome {
        let preferred = self.config.preferred_port;
        let reuse_expected = HealthIdentity::expected(version.to_string(), None);
        let own_port = own_server_port(&self.config.data_dir, preferred);
        if let Some(port) = own_port {
            if health::probe_identity(&self.config.client_host, port, &reuse_expected) {
                config::save_last_port(&self.config.data_dir, port);
                let url = self.resolve_url(port);
                logger.log(&format!(
                    "reusing running server at {}",
                    logging::redact_url(&url)
                ));
                return ReuseOutcome::Reused(url);
            }
            logger.log(&format!(
                "stopping unhealthy or outdated OpenSciDesk server on port {port}"
            ));
            let stop_out = self.cli(port, "stop");
            match stop_out {
                Some(ref out) if out.success() => {
                    let _ = config::wait_port_free_on(
                        &self.config.bind_host,
                        port,
                        Duration::from_secs(2),
                    );
                    return ReuseOutcome::NotRunning;
                }
                other => {
                    let detail = describe_stop_failure(port, other.as_ref());
                    logger.log(&detail);
                    return ReuseOutcome::StopFailed(detail);
                }
            }
        }
        match health::classify_identity(&self.config.client_host, preferred, &reuse_expected) {
            HealthProbeResult::Healthy(_) | HealthProbeResult::VersionMismatch(_) => {
                logger.log("the preferred port belongs to another OpenSciDesk; starting our own");
                ReuseOutcome::NotRunning
            }
            HealthProbeResult::Foreign | HealthProbeResult::Unreachable => ReuseOutcome::NotRunning,
        }
    }

    pub fn spawn_serve(&self, port: u16, nonce: &str) -> Result<(ManagedChild, PathBuf), String> {
        let app_out = self.app_out();
        let _ = logging::rotate_if_larger(&app_out, logging::MAX_LOG_BYTES);
        let log = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&app_out)
            .map_err(|e| format!("cannot open {}: {e}", app_out.display()))?;
        let log_err = log.try_clone().map_err(|e| e.to_string())?;
        let port_text = port.to_string();
        let mut cmd = self.command(port, Some(nonce));
        cmd.env("OPENSCIDESK_LIFELINE", "stdin")
            .args(["-u", "-P", "-m", "openscidesk", "serve", "--no-browser"])
            .args(["--host", &self.config.bind_host, "--port", &port_text])
            .stdout(Stdio::from(log))
            .stderr(Stdio::from(log_err));
        let child =
            spawn_managed(&mut cmd).map_err(|e| format!("cannot start the server: {e}"))?;
        Ok((child, app_out))
    }
}

fn describe_stop_failure(port: u16, out: Option<&CmdOutput>) -> String {
    match out {
        None => format!(
            "Could not stop the existing OpenSciDesk server on port {port} (failed to launch stop command)."
        ),
        Some(out) if out.timed_out => format!(
            "Timed out after {}s stopping the existing OpenSciDesk server on port {port}.",
            CLI_TIMEOUT.as_secs()
        ),
        Some(out) => {
            let err = String::from_utf8_lossy(&out.stderr);
            let stdout = String::from_utf8_lossy(&out.stdout);
            let detail = if !err.trim().is_empty() {
                err.trim()
            } else {
                stdout.trim()
            };
            let detail = logging::redact_line(detail);
            if detail.is_empty() {
                format!(
                    "Could not stop the existing OpenSciDesk server on port {port} (exit {:?}).",
                    out.code
                )
            } else {
                format!(
                    "Could not stop the existing OpenSciDesk server on port {port} (exit {:?}): {detail}",
                    out.code
                )
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::manifest::test_support::TempDir;
    use std::io::{Read, Write};
    use std::net::TcpListener;

    /// A server of the same version that answers `/health` on a free port.
    fn healthy_server() -> u16 {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        std::thread::spawn(move || {
            for mut stream in listener.incoming().flatten() {
                let mut request = [0u8; 1024];
                let _ = stream.read(&mut request);
                let body = r#"{"status":"ok","app":"openscidesk","version":"9.9.9"}"#;
                let _ = write!(
                    stream,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{body}",
                    body.len()
                );
            }
        });
        port
    }

    fn try_reuse(dir: &Path, port: u16) -> ReuseOutcome {
        std::fs::write(dir.join("access-token"), "my-own-token").unwrap();
        let runtime = PythonRuntime {
            python: dir.join("python3"),
            src: dir.join("src"),
            config: Config {
                app_dir: dir.to_path_buf(),
                data_dir: dir.to_path_buf(),
                bind_host: "127.0.0.1".into(),
                client_host: "127.0.0.1".into(),
                preferred_port: port,
            },
            enforce_sandbox: false,
        };
        runtime.try_reuse_or_stop_stale("9.9.9", &Logger::new(&dir.join("logs"), "t.log"))
    }

    fn record(dir: &Path, pid: u32, port: u16) {
        std::fs::write(dir.join("openai4s.pid"), format!("{pid}\n")).unwrap();
        let state = serde_json::json!({"pid": pid, "port": port});
        std::fs::write(dir.join("daemon.json"), state.to_string()).unwrap();
    }

    #[test]
    fn reuses_the_server_of_this_data_dir() {
        let tmp = TempDir::new("reuse-own");
        let port = healthy_server();
        record(tmp.path(), std::process::id(), port);
        let ReuseOutcome::Reused(url) = try_reuse(tmp.path(), port) else {
            panic!("our own server must be reused");
        };
        assert_eq!(url, format!("http://127.0.0.1:{port}/?token=my-own-token"));
        std::fs::remove_file(tmp.path().join("daemon.json")).unwrap();
        assert!(matches!(try_reuse(tmp.path(), port), ReuseOutcome::Reused(_)));
    }

    #[test]
    fn never_opens_the_server_of_another_user() {
        let port = healthy_server();
        // First launch of this user: nothing recorded yet.
        let tmp = TempDir::new("reuse-foreign");
        assert!(matches!(try_reuse(tmp.path(), port), ReuseOutcome::NotRunning));
        assert_eq!(config::read_last_port(tmp.path()), None);
        // Our own server runs on another port: that one is opened.
        let own = healthy_server();
        record(tmp.path(), std::process::id(), own);
        let ReuseOutcome::Reused(url) = try_reuse(tmp.path(), port) else {
            panic!("our own server must be found on its recorded port");
        };
        assert_eq!(url, format!("http://127.0.0.1:{own}/?token=my-own-token"));
        // Our record is from a server that is gone.
        let mut gone = Command::new("true").spawn().unwrap();
        let pid = gone.id();
        gone.wait().unwrap();
        record(tmp.path(), pid, port);
        assert!(matches!(try_reuse(tmp.path(), port), ReuseOutcome::NotRunning));
    }

    #[cfg(unix)]
    #[test]
    fn stops_unhealthy_own_server_and_reports_stop_failure() {
        use std::os::unix::fs::PermissionsExt;

        fn write_fake_python(path: &Path, body: &str) {
            std::fs::write(path, format!("#!/bin/sh\n{body}\n")).unwrap();
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o755)).unwrap();
        }

        // Start a version-mismatched server owned by us on a non-preferred port.
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let own = listener.local_addr().unwrap().port();
        std::thread::spawn(move || {
            for mut stream in listener.incoming().flatten() {
                let mut req = [0u8; 1024];
                let _ = stream.read(&mut req);
                let body = r#"{"status":"ok","app":"openscidesk","version":"0.1.0"}"#;
                let _ = write!(
                    stream,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{body}",
                    body.len()
                );
            }
        });

        let tmp = TempDir::new("stop-own");
        let py = tmp.path().join("fake-py");
        let marker = tmp.path().join("stopped-port");
        write_fake_python(
            &py,
            &format!("echo \"$OPENAI4S_PORT\" > '{}' && exit 0", marker.display()),
        );
        record(tmp.path(), std::process::id(), own);
        let runtime = PythonRuntime {
            python: py.clone(),
            src: tmp.path().to_path_buf(),
            config: Config {
                app_dir: tmp.path().to_path_buf(),
                data_dir: tmp.path().to_path_buf(),
                bind_host: "127.0.0.1".into(),
                client_host: "127.0.0.1".into(),
                preferred_port: 1, // different from own_port
            },
            enforce_sandbox: false,
        };
        let logger = Logger::new(&tmp.path().join("logs"), "t.log");
        assert!(matches!(
            runtime.try_reuse_or_stop_stale("9.9.9", &logger),
            ReuseOutcome::NotRunning
        ));
        assert_eq!(std::fs::read_to_string(&marker).unwrap().trim(), own.to_string());

        // When stop fails, surface ReuseOutcome::StopFailed with details.
        write_fake_python(&py, "echo 'cannot stop: busy' >&2; exit 2");
        let ReuseOutcome::StopFailed(msg) = runtime.try_reuse_or_stop_stale("9.9.9", &logger)
        else {
            panic!("stop failure must be reported");
        };
        assert!(msg.contains(&own.to_string()));
        assert!(msg.contains("cannot stop: busy"));
    }

    #[cfg(unix)]
    #[test]
    fn command_removes_pythonhome_and_spawn_sets_lifeline() {
        use std::os::unix::fs::PermissionsExt;
        let tmp = TempDir::new("py-env");
        let py = tmp.path().join("fake-py");
        let marker = tmp.path().join("env.txt");
        std::fs::write(
            &py,
            format!(
                "#!/bin/sh\necho \"LIFELINE=$OPENSCIDESK_LIFELINE\" > '{}'\necho \"PYHOME=${{PYTHONHOME-UNSET}}\" >> '{}'\necho \"DATADIR=$OPENSCIDESK_DATA_DIR\" >> '{}'\n",
                marker.display(),
                marker.display(),
                marker.display()
            ),
        )
        .unwrap();
        std::fs::set_permissions(&py, std::fs::Permissions::from_mode(0o755)).unwrap();

        let runtime = PythonRuntime {
            python: py,
            src: tmp.path().to_path_buf(),
            config: Config {
                app_dir: tmp.path().to_path_buf(),
                data_dir: tmp.path().to_path_buf(),
                bind_host: "127.0.0.1".into(),
                client_host: "127.0.0.1".into(),
                preferred_port: 8760,
            },
            enforce_sandbox: false,
        };
        let cmd = runtime.command(8760, None);
        assert!(cmd
            .get_envs()
            .any(|(k, v)| k == "PYTHONHOME" && v.is_none()));
        assert!(CLI_TIMEOUT >= Duration::from_secs(35));

        std::fs::create_dir_all(runtime.config.logs_dir()).unwrap();
        let (mut child, _) = runtime.spawn_serve(8760, "test-nonce").unwrap();
        let status = child.wait_timeout(Duration::from_secs(2)).unwrap();
        assert!(status.success());
        let recorded = std::fs::read_to_string(&marker).unwrap();
        assert!(recorded.contains("LIFELINE=stdin"), "got: {recorded}");
        assert!(recorded.contains("PYHOME=UNSET"), "got: {recorded}");
        assert!(
            recorded.contains(&format!("DATADIR={}", tmp.path().display())),
            "got: {recorded}"
        );
    }
}
