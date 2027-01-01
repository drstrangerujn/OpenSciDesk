//! Shared Unix Python runtime helper used by both the Linux supervisor and the
//! macOS WKWebView shell.

use crate::config::{self, Config};
use crate::health::{self, HealthIdentity, HealthProbeResult};
use crate::launch::{self, LaunchUrl, LockVerdict, ServerState};
use crate::logging::{self, Logger};
use crate::ownership;
use crate::process_util::{run_with_timeout, spawn_managed, CmdOutput, ManagedChild};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Duration;

const CLI_TIMEOUT: Duration = Duration::from_secs(35);
const TOKEN_FILE_WAIT: Duration = Duration::from_secs(5);

/// Result of checking whether a same-version server is already listening.
pub enum ReuseOutcome {
    Reused(LaunchUrl),
    Busy(u16),
    NotRunning,
    StopFailed(String),
}

/// Handle and metadata for a freshly spawned v1 server.
pub struct SpawnedServe {
    pub child: ManagedChild,
    pub log_path: PathBuf,
    pub log_offset: u64,
    pub token_file: PathBuf,
}

/// True when a Unix process with `pid` is currently alive and signalable by
/// this user.
pub fn pid_alive(pid: u32) -> bool {
    let Ok(pid) = i32::try_from(pid) else {
        return false;
    };
    pid > 0 && unsafe { libc::kill(pid, 0) == 0 }
}

/// Live server state from `<v1_dir>/run/server.json` when its PID is alive.
pub fn own_server_state(v1_dir: &Path) -> Option<ServerState> {
    let state = launch::read_server_state(v1_dir)?;
    pid_alive(state.pid).then_some(state)
}

/// Port of the live v1 server that owns `v1_dir`, or `None` when there is none.
#[cfg_attr(not(test), allow(dead_code))]
pub fn own_server_port(v1_dir: &Path) -> Option<u16> {
    own_server_state(v1_dir).map(|st| st.port)
}

/// Legacy v0.6 server reader (`openai4s.pid` + `daemon.json`), used only
/// before migration. Returns `None` unless `daemon.json` matches the live PID.
#[cfg_attr(target_os = "linux", allow(dead_code))]
pub fn legacy_server(data_dir: &Path) -> Option<u16> {
    let read = |name: &str| std::fs::read_to_string(data_dir.join(name)).ok();
    ownership::recorded_port(
        read("openai4s.pid").as_deref(),
        read("daemon.json").as_deref(),
        |pid| unsafe { libc::kill(pid, 0) } == 0,
    )
}

/// Bundled Python runtime rooted at `python` and `src`.
pub struct PythonRuntime {
    pub python: PathBuf,
    pub src: PathBuf,
    pub config: Config,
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

    pub fn run_dir(&self) -> PathBuf {
        self.config.v1_dir().join("run")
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
        let workspace = config::ensure_data_dir_path(&self.config.workspace_dir);
        let no_proxy = config::merge_no_proxy(
            config::env_first(&["NO_PROXY", "no_proxy"]).as_deref(),
        );
        cmd.env_remove("PYTHONHOME")
            .env("PATH", path)
            .env("PYTHONPATH", &self.src)
            .env("OPENSCIDESK_DATA_DIR", &data)
            .env("OPENSCIDESK_WORKSPACE", &workspace)
            .env("OPENSCIDESK_HOST", &self.config.bind_host)
            .env("OPENSCIDESK_PORT", port.to_string())
            .env(config::SLIM_RUNTIME_ENV, config::slim_runtime_value())
            .env("NO_PROXY", &no_proxy)
            .env("no_proxy", &no_proxy)
            .env("PYTHONUSERBASE", data.join("pysite"))
            .env("PYTHONPYCACHEPREFIX", data.join("pycache"))
            .env("MPLBACKEND", "Agg")
            .current_dir(&data);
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

    /// Consume the fresh `--token-file` written by a newly spawned v1 server,
    /// falling back to minting via `run/server.json` if the file was absent.
    pub fn take_or_mint_launch_url(
        &self,
        token_file: &Path,
        port: u16,
    ) -> Result<LaunchUrl, String> {
        match launch::take_token_file(token_file, TOKEN_FILE_WAIT) {
            Ok(raw) => LaunchUrl::parse(&raw, &self.config.client_host, port),
            Err(file_err) => {
                if let Some(st) = own_server_state(&self.config.v1_dir()) {
                    if st.port == port {
                        if let Ok(url) = launch::mint(&self.config.client_host, &st) {
                            return Ok(url);
                        }
                    }
                }
                Err(file_err)
            }
        }
    }

    /// Mint a fresh one-time launch URL from the running server recorded in
    /// `<v1_dir>/run/server.json`.
    #[cfg_attr(target_os = "linux", allow(dead_code))]
    pub fn mint_from_state(&self) -> Result<LaunchUrl, String> {
        let st = own_server_state(&self.config.v1_dir())
            .ok_or_else(|| "no running OpenSciDesk server state found".to_string())?;
        launch::mint(&self.config.client_host, &st)
    }

    /// Reuse an already-healthy server of the same `version`, or stop our own
    /// outdated instance and verify it stopped before spawning.
    /// Never stops a busy (`TimedOut`) or foreign server.
    pub fn try_reuse_or_stop_stale(&self, version: &str, logger: &Logger) -> ReuseOutcome {
        let preferred = self.config.preferred_port;
        let reuse_expected = HealthIdentity::expected(version.to_string(), None);
        let v1_dir = self.config.v1_dir();
        if let Some(state) = launch::read_server_state(&v1_dir) {
            let alive = pid_alive(state.pid);
            let probe = if alive {
                health::classify_identity(&self.config.client_host, state.port, &reuse_expected)
            } else {
                HealthProbeResult::Unreachable
            };
            match launch::judge_lock(Some(&state), alive, &probe) {
                LockVerdict::Reuse(port) => {
                    config::save_last_port(&self.config.data_dir, port);
                    match launch::mint(&self.config.client_host, &state) {
                        Ok(url) => {
                            logger.log(&format!("reusing running server at {}", url.base()));
                            return ReuseOutcome::Reused(url);
                        }
                        Err(err) => {
                            logger.log(&format!(
                                "failed to mint launch token for running server on port {port}: {err}"
                            ));
                            return ReuseOutcome::StopFailed(err);
                        }
                    }
                }
                LockVerdict::WaitBusy(port) => {
                    logger.log(&format!(
                        "existing OpenSciDesk server on port {port} is busy (timed out); leaving it running"
                    ));
                    return ReuseOutcome::Busy(port);
                }
                LockVerdict::Replace { port, .. } => {
                    logger.log(&format!(
                        "stopping outdated OpenSciDesk server on port {port}"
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
                LockVerdict::Foreign(_) => {
                    logger.log(
                        "recorded server.json is stale or does not match a live OpenSciDesk server; not stopping",
                    );
                    return ReuseOutcome::NotRunning;
                }
            }
        }
        match health::classify_identity(&self.config.client_host, preferred, &reuse_expected) {
            HealthProbeResult::Healthy(_) | HealthProbeResult::VersionMismatch(_) => {
                logger.log("the preferred port belongs to another OpenSciDesk; starting our own");
                ReuseOutcome::NotRunning
            }
            HealthProbeResult::Foreign
            | HealthProbeResult::TimedOut
            | HealthProbeResult::Unreachable => ReuseOutcome::NotRunning,
        }
    }

    pub fn spawn_serve(&self, port: u16, nonce: &str) -> Result<SpawnedServe, String> {
        let v1_dir = self.config.v1_dir();
        let run_dir = self.run_dir();
        std::fs::create_dir_all(&run_dir)
            .map_err(|e| format!("cannot create {}: {e}", run_dir.display()))?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(&run_dir, std::fs::Permissions::from_mode(0o700));
        }
        let _ = std::fs::create_dir_all(&self.config.workspace_dir);

        let app_out = self.app_out();
        let _ = logging::rotate_if_larger(&app_out, logging::MAX_LOG_BYTES);
        let log_offset = std::fs::metadata(&app_out).map(|m| m.len()).unwrap_or(0);
        let log = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&app_out)
            .map_err(|e| format!("cannot open {}: {e}", app_out.display()))?;
        let log_err = log.try_clone().map_err(|e| e.to_string())?;
        let token_file = run_dir.join(format!("launch-{nonce}.url"));
        let port_text = port.to_string();
        let mut cmd = self.command(port, Some(nonce));
        cmd.env("OPENSCIDESK_LIFELINE", "stdin")
            .args([
                "-u",
                "-P",
                "-m",
                "openscidesk.v1_app",
                "--host",
                &self.config.bind_host,
                "--port",
                &port_text,
            ])
            .arg("--data-dir")
            .arg(&v1_dir)
            .arg("--workspace")
            .arg(&self.config.workspace_dir)
            .arg("--token-file")
            .arg(&token_file)
            .stdout(Stdio::from(log))
            .stderr(Stdio::from(log_err));
        let child =
            spawn_managed(&mut cmd).map_err(|e| format!("cannot start the server: {e}"))?;
        Ok(SpawnedServe {
            child,
            log_path: app_out,
            log_offset,
            token_file,
        })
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

    /// A v1 server of version `9.9.9` that answers `/v2/health` and mints on
    /// `POST /v2/auth/launch-token`.
    fn healthy_server() -> u16 {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        std::thread::spawn(move || {
            for mut stream in listener.incoming().flatten() {
                let mut request = [0u8; 2048];
                let n = stream.read(&mut request).unwrap_or(0);
                let text = String::from_utf8_lossy(&request[..n]);
                let body = if text.starts_with("POST /v2/auth/launch-token") {
                    format!(
                        r#"{{"token":"minted-tok","url":"http://127.0.0.1:{port}/#token=minted-tok"}}"#
                    )
                } else {
                    r#"{"status":"ok","app":"openscidesk","version":"9.9.9","boot_id":"b-1"}"#
                        .to_string()
                };
                let _ = write!(
                    stream,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{body}",
                    body.len()
                );
            }
        });
        port
    }

    fn make_runtime(dir: &Path, port: u16) -> PythonRuntime {
        PythonRuntime {
            python: dir.join("python3"),
            src: dir.join("src"),
            config: Config {
                app_dir: dir.to_path_buf(),
                data_dir: dir.to_path_buf(),
                workspace_dir: dir.join("workspace"),
                bind_host: "127.0.0.1".into(),
                client_host: "127.0.0.1".into(),
                preferred_port: port,
            },
        }
    }

    fn try_reuse(dir: &Path, port: u16) -> ReuseOutcome {
        let runtime = make_runtime(dir, port);
        runtime.try_reuse_or_stop_stale("9.9.9", &Logger::new(&dir.join("logs"), "t.log"))
    }

    fn record_v1(dir: &Path, pid: u32, port: u16) {
        let run = dir.join("v1").join("run");
        std::fs::create_dir_all(&run).unwrap();
        let state = serde_json::json!({
            "pid": pid,
            "port": port,
            "boot_id": "b-1",
            "version": "9.9.9",
            "bearer": "test-bearer-xyz"
        });
        std::fs::write(run.join("server.json"), state.to_string()).unwrap();
    }

    #[test]
    fn reuses_the_server_of_this_data_dir() {
        let tmp = TempDir::new("reuse-own");
        let port = healthy_server();
        record_v1(tmp.path(), std::process::id(), port);
        assert_eq!(own_server_port(&tmp.path().join("v1")), Some(port));
        let ReuseOutcome::Reused(url) = try_reuse(tmp.path(), port) else {
            panic!("our own server must be reused");
        };
        assert_eq!(url.base(), format!("http://127.0.0.1:{port}/"));
        assert_eq!(url.expose(), format!("http://127.0.0.1:{port}/#token=minted-tok"));

        // Removing server.json prevents blind reuse on preferred port.
        std::fs::remove_file(tmp.path().join("v1").join("run").join("server.json")).unwrap();
        assert!(matches!(try_reuse(tmp.path(), port), ReuseOutcome::NotRunning));
    }

    #[test]
    fn never_opens_the_server_of_another_user_and_reads_legacy_server() {
        let port = healthy_server();
        let tmp = TempDir::new("reuse-foreign");
        assert!(matches!(try_reuse(tmp.path(), port), ReuseOutcome::NotRunning));
        assert_eq!(config::read_last_port(tmp.path()), None);

        // Our own server runs on another port: that one is opened.
        let own = healthy_server();
        record_v1(tmp.path(), std::process::id(), own);
        let ReuseOutcome::Reused(url) = try_reuse(tmp.path(), port) else {
            panic!("our own server must be found on its recorded port");
        };
        assert_eq!(url.base(), format!("http://127.0.0.1:{own}/"));

        // Our record is from a server that is gone.
        let mut gone = Command::new("true").spawn().unwrap();
        let pid = gone.id();
        gone.wait().unwrap();
        record_v1(tmp.path(), pid, port);
        assert!(matches!(try_reuse(tmp.path(), port), ReuseOutcome::NotRunning));

        // Legacy server helper requires matching daemon.json.
        std::fs::write(tmp.path().join("openai4s.pid"), format!("{}\n", std::process::id()))
            .unwrap();
        assert_eq!(legacy_server(tmp.path()), None);
        std::fs::write(
            tmp.path().join("daemon.json"),
            serde_json::json!({"pid": std::process::id(), "port": 8769}).to_string(),
        )
        .unwrap();
        assert_eq!(legacy_server(tmp.path()), Some(8769));
    }

    #[cfg(unix)]
    #[test]
    fn never_kills_timed_out_busy_server() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let busy_port = listener.local_addr().unwrap().port();
        // Accept connections and stall longer than READ_TIMEOUT (2s) so probe times out.
        let _server = std::thread::spawn(move || {
            if let Ok((_stream, _)) = listener.accept() {
                std::thread::sleep(Duration::from_secs(4));
            }
        });
        let tmp = TempDir::new("busy-srv");
        record_v1(tmp.path(), std::process::id(), busy_port);
        match try_reuse(tmp.path(), busy_port) {
            ReuseOutcome::Busy(p) => assert_eq!(p, busy_port),
            ReuseOutcome::Reused(_) => panic!("timed out server must not be Reused"),
            ReuseOutcome::NotRunning => panic!("timed out server must not be NotRunning"),
            ReuseOutcome::StopFailed(e) => panic!("timed out server must never be stopped: {e}"),
        }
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
            &format!(
                "echo \"$OPENSCIDESK_PORT\" > '{}' && exit 0",
                marker.display()
            ),
        );
        record_v1(tmp.path(), std::process::id(), own);
        let runtime = PythonRuntime {
            python: py.clone(),
            src: tmp.path().to_path_buf(),
            config: Config {
                app_dir: tmp.path().to_path_buf(),
                data_dir: tmp.path().to_path_buf(),
                workspace_dir: tmp.path().join("workspace"),
                bind_host: "127.0.0.1".into(),
                client_host: "127.0.0.1".into(),
                preferred_port: 1, // different from own_port
            },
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
    fn command_removes_pythonhome_and_spawn_launches_v1_app() {
        use std::os::unix::fs::PermissionsExt;
        let tmp = TempDir::new("py-env");
        let py = tmp.path().join("fake-py");
        let marker = tmp.path().join("env.txt");
        std::fs::write(
            &py,
            format!(
                "#!/bin/sh\necho \"ARGS=$*\" > '{}'\necho \"LIFELINE=$OPENSCIDESK_LIFELINE\" >> '{}'\necho \"PYHOME=${{PYTHONHOME-UNSET}}\" >> '{}'\necho \"DATADIR=$OPENSCIDESK_DATA_DIR\" >> '{}'\n",
                marker.display(),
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
                workspace_dir: tmp.path().join("workspace"),
                bind_host: "127.0.0.1".into(),
                client_host: "127.0.0.1".into(),
                preferred_port: 8760,
            },
        };
        let cmd = runtime.command(8760, None);
        assert!(cmd
            .get_envs()
            .any(|(k, v)| k == "PYTHONHOME" && v.is_none()));
        assert!(!cmd
            .get_envs()
            .any(|(k, _)| k.to_string_lossy().starts_with("OPENAI4S_")));
        assert!(CLI_TIMEOUT >= Duration::from_secs(35));

        std::fs::create_dir_all(runtime.config.logs_dir()).unwrap();
        let mut spawned = runtime.spawn_serve(8760, "test-nonce").unwrap();
        let status = spawned.child.wait_timeout(Duration::from_secs(2)).unwrap();
        assert!(status.success());
        let recorded = std::fs::read_to_string(&marker).unwrap();
        assert!(recorded.contains("-u -P -m openscidesk.v1_app"), "got: {recorded}");
        assert!(recorded.contains("--data-dir"), "got: {recorded}");
        assert!(recorded.contains("--workspace"), "got: {recorded}");
        assert!(recorded.contains("--token-file"), "got: {recorded}");
        assert!(recorded.contains("LIFELINE=stdin"), "got: {recorded}");
        assert!(recorded.contains("PYHOME=UNSET"), "got: {recorded}");
        assert!(
            recorded.contains(&format!("DATADIR={}", tmp.path().display())),
            "got: {recorded}"
        );
    }
}
