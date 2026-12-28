//! Shared Unix Python runtime helper used by both the Linux supervisor and the
//! macOS WKWebView shell.

use crate::config::{self, Config};
use crate::health::{self, HealthIdentity, HealthProbeResult};
use crate::logging::{self, Logger};
use crate::process_util::{run_with_timeout, spawn_managed, CmdOutput, ManagedChild};
use crate::url_policy;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Duration;

const CLI_TIMEOUT: Duration = Duration::from_secs(20);

/// Result of checking whether a same-version server is already listening.
pub enum ReuseOutcome {
    Reused(String),
    NotRunning,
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
        let data = &self.config.data_dir;
        let no_proxy = config::merge_no_proxy(
            config::env_first(&["NO_PROXY", "no_proxy"]).as_deref(),
        );
        cmd.env("PATH", path)
            .env("PYTHONPATH", &self.src)
            .env("OPENAI4S_DATA_DIR", data)
            .env("OPENSCIDESK_DATA_DIR", data)
            .env("OPENAI4S_HOST", &self.config.bind_host)
            .env("OPENAI4S_PORT", port.to_string())
            .env(config::SLIM_RUNTIME_ENV, config::slim_runtime_value())
            .env("NO_PROXY", &no_proxy)
            .env("no_proxy", &no_proxy)
            .env("PYTHONUSERBASE", data.join("pysite"))
            .env("PYTHONPYCACHEPREFIX", data.join("pycache"))
            .env("MPLBACKEND", "Agg")
            .current_dir(data);
        if self.enforce_sandbox {
            cmd.env("OPENAI4S_KERNEL_SANDBOX", "enforce");
        }
        if let Some(nonce) = nonce {
            cmd.env("OPENSCIDESK_LAUNCH_NONCE", nonce);
        }
        cmd
    }

    pub fn cli(&self, port: u16, sub: &str) -> Option<CmdOutput> {
        let mut cmd = self.command(port, None);
        cmd.args(["-P", "-m", "openscidesk", sub]);
        run_with_timeout(&mut cmd, CLI_TIMEOUT).ok()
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

    /// Reuse an already-healthy server of the same `version`, or stop a stale
    /// mismatched instance and wait briefly for its port to release.
    pub fn try_reuse_or_stop_stale(&self, version: &str, logger: &Logger) -> ReuseOutcome {
        let preferred = self.config.preferred_port;
        let reuse_expected = HealthIdentity::expected(version.to_string(), None);
        match health::classify_identity(&self.config.client_host, preferred, &reuse_expected) {
            HealthProbeResult::Healthy(_) => {
                config::save_last_port(&self.config.data_dir, preferred);
                let url = self.resolve_url(preferred);
                logger.log(&format!(
                    "reusing running server at {}",
                    logging::redact_url(&url)
                ));
                ReuseOutcome::Reused(url)
            }
            HealthProbeResult::VersionMismatch(_) => {
                logger.log("stopping stale server with mismatched version");
                let _ = self.cli(preferred, "stop");
                let _ = config::wait_port_free_on(
                    &self.config.bind_host,
                    preferred,
                    Duration::from_secs(2),
                );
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
        cmd.args(["-u", "-P", "-m", "openscidesk", "serve", "--no-browser"])
            .args(["--host", &self.config.bind_host, "--port", &port_text])
            .stdout(Stdio::from(log))
            .stderr(Stdio::from(log_err));
        let child =
            spawn_managed(&mut cmd).map_err(|e| format!("cannot start the server: {e}"))?;
        Ok((child, app_out))
    }
}
