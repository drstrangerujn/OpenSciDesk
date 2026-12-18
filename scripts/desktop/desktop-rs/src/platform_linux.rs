//! Linux launcher: a zero-GTK process supervisor that starts the bundled
//! Python runtime and opens the default browser when a display is present.

use crate::config::{self, Config};
use crate::health::{self, HealthIdentity, HealthProbeResult, ProgressDeadline};
use crate::logging::{self, Logger};
use crate::process_util::{run_with_timeout, send_sigterm, spawn_managed};
use crate::url_policy;
use std::os::unix::process::ExitStatusExt;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitStatus, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

const HEALTH_DEADLINE: Duration = Duration::from_secs(35);
const HEALTH_HARD_DEADLINE: Duration = Duration::from_secs(300);
const CLI_TIMEOUT: Duration = Duration::from_secs(20);
const SHUTDOWN_GRACE: Duration = Duration::from_secs(10);

/// Parsed command-line options.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Options {
    pub version: bool,
    pub help: bool,
    pub no_browser: bool,
}

pub fn parse_args<I: IntoIterator<Item = String>>(args: I) -> Result<Options, String> {
    let mut opts = Options::default();
    for arg in args {
        match arg.as_str() {
            "--version" | "-V" => opts.version = true,
            "--help" | "-h" => opts.help = true,
            "--no-browser" => opts.no_browser = true,
            other => return Err(format!("unknown argument: {other}")),
        }
    }
    Ok(opts)
}

fn usage() -> &'static str {
    "Usage: OpenSciDesk [--no-browser] [--version] [--help]\n\n\
     Starts the bundled OpenSciDesk server and opens it in the default browser.\n\n\
     Options:\n  \
       --no-browser   Do not open a browser; print the URL instead\n  \
       -V, --version  Print the version and exit\n  \
       -h, --help     Print this help and exit\n\n\
     Environment: OPENSCIDESK_DATA_DIR, OPENSCIDESK_HOST, OPENSCIDESK_PORT,\n\
     OPENSCIDESK_SLIM_RUNTIME (and the legacy OPENAI4S_* equivalents)."
}

fn read_version(app_dir: Option<&Path>) -> String {
    app_dir
        .and_then(|dir| std::fs::read_to_string(dir.join("VERSION")).ok())
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| env!("CARGO_PKG_VERSION").to_string())
}

struct Runtime {
    python: PathBuf,
    src: PathBuf,
    config: Config,
    port: u16,
}

impl Runtime {
    fn command(&self) -> Command {
        let mut cmd = Command::new(&self.python);
        let bin_dir = self.python.parent().map(Path::to_path_buf).unwrap_or_default();
        let path = match std::env::var_os("PATH") {
            Some(existing) => {
                let mut paths = vec![bin_dir];
                paths.extend(std::env::split_paths(&existing));
                std::env::join_paths(paths).unwrap_or(existing)
            }
            None => bin_dir.into_os_string(),
        };
        let data = &self.config.data_dir;
        cmd.env("PATH", path)
            .env("PYTHONPATH", &self.src)
            .env("OPENAI4S_DATA_DIR", data)
            .env("OPENSCIDESK_DATA_DIR", data)
            .env("OPENAI4S_HOST", &self.config.bind_host)
            .env("OPENAI4S_PORT", self.port.to_string())
            .env(config::SLIM_RUNTIME_ENV, config::slim_runtime_value())
            .env("PYTHONUSERBASE", data.join("pysite"))
            .env("PYTHONPYCACHEPREFIX", data.join("pycache"))
            .env("MPLBACKEND", "Agg")
            .current_dir(data);
        cmd
    }

    fn cli(&self, sub: &str) -> Option<crate::process_util::CmdOutput> {
        let mut cmd = self.command();
        cmd.args(["-P", "-m", "openscidesk", sub]);
        run_with_timeout(&mut cmd, CLI_TIMEOUT).ok()
    }

    fn resolve_url(&self) -> String {
        self.cli("url")
            .filter(|out| out.success())
            .and_then(|out| url_policy::extract_http_url(&out.stdout_lossy()))
            .unwrap_or_else(|| {
                format!(
                    "http://{}:{}/",
                    url_policy::url_host(&self.config.client_host),
                    self.port
                )
            })
    }
}

fn present_url(url: &str, no_browser: bool, logger: &Logger) {
    logger.log(&format!(
        "OpenSciDesk is available at {}",
        logging::redact_url(url)
    ));
    eprintln!("OpenSciDesk is available at {url}");
    if no_browser || !config::has_graphical_display() {
        println!("{url}");
        return;
    }
    if let Err(err) = url_policy::open_external(url) {
        eprintln!("Could not open a browser ({err}); open the URL above manually.");
    }
}

fn exit_code_for(status: ExitStatus, shutdown_requested: bool) -> i32 {
    if let Some(code) = status.code() {
        return code;
    }
    match status.signal() {
        Some(sig) if shutdown_requested && (sig == 15 || sig == 2) => 0,
        Some(sig) => 128 + sig,
        None => 1,
    }
}

pub fn run() -> i32 {
    let opts = match parse_args(std::env::args().skip(1)) {
        Ok(opts) => opts,
        Err(err) => {
            eprintln!("{err}\n\n{}", usage());
            return 2;
        }
    };
    let app_dir = config::app_dir();
    if opts.help {
        println!("{}", usage());
        return 0;
    }
    if opts.version {
        println!("OpenSciDesk {}", read_version(app_dir.as_deref().ok()));
        return 0;
    }
    let config = match Config::from_env() {
        Ok(config) => config,
        Err(err) => {
            eprintln!("OpenSciDesk: {err}");
            return 1;
        }
    };
    let python = config.app_dir.join("runtime").join("bin").join("python3");
    let src = config.app_dir.join("src");
    if !python.is_file() || !src.is_dir() {
        eprintln!(
            "OpenSciDesk: bundled runtime not found (expected {} and {}).",
            python.display(),
            src.display()
        );
        return 1;
    }
    if let Err(err) = std::fs::create_dir_all(config.logs_dir()) {
        eprintln!("OpenSciDesk: cannot create {}: {err}", config.logs_dir().display());
        return 1;
    }
    logging::rotate_logs(&config.logs_dir());
    let logger = Logger::new(&config.logs_dir(), "launcher.log");
    let mut runtime = Runtime { python, src, port: config.preferred_port, config };
    let _ = std::fs::create_dir_all(runtime.config.data_dir.join("pycache"));

    let version = config::app_version(&runtime.config.app_dir);
    let nonce = health::generate_nonce();
    let expected = HealthIdentity::expected(version, Some(&nonce));

    // Reuse an instance that is already serving on the remembered port.
    match health::classify_identity(
        &runtime.config.client_host,
        runtime.config.preferred_port,
        &expected,
    ) {
        HealthProbeResult::Healthy(_) => {
            config::save_last_port(&runtime.config.data_dir, runtime.config.preferred_port);
            let url = runtime.resolve_url();
            present_url(&url, opts.no_browser, &logger);
            return 0;
        }
        HealthProbeResult::VersionMismatch(_) => {
            logger.log("stopping stale server with mismatched version/nonce");
            let _ = runtime.cli("stop");
        }
        HealthProbeResult::Foreign | HealthProbeResult::Unreachable => {}
    }

    let shutdown = Arc::new(AtomicBool::new(false));
    {
        let shutdown = shutdown.clone();
        if let Err(err) = ctrlc::set_handler(move || shutdown.store(true, Ordering::SeqCst)) {
            logger.log(&format!("cannot install signal handler: {err}"));
        }
    }
    if shutdown.load(Ordering::SeqCst) {
        return 0;
    }

    runtime.port = config::allocate_loopback_port(runtime.config.preferred_port);
    let log_path = runtime.config.logs_dir().join("app.out");
    let _ = logging::rotate_if_larger(&log_path, logging::MAX_LOG_BYTES);
    let log_file = match std::fs::OpenOptions::new().create(true).append(true).open(&log_path) {
        Ok(file) => file,
        Err(err) => {
            eprintln!("OpenSciDesk: cannot open {}: {err}", log_path.display());
            return 1;
        }
    };
    let stderr_file = match log_file.try_clone() {
        Ok(file) => file,
        Err(err) => {
            eprintln!("OpenSciDesk: cannot duplicate log handle: {err}");
            return 1;
        }
    };
    let port_text = runtime.port.to_string();
    let mut cmd = runtime.command();
    cmd.args(["-u", "-P", "-m", "openscidesk", "serve", "--no-browser", "--host"])
        .arg(&runtime.config.bind_host)
        .args(["--port", &port_text])
        .env("OPENSCIDESK_LAUNCH_NONCE", &nonce)
        .stdout(Stdio::from(log_file))
        .stderr(Stdio::from(stderr_file));
    let mut child = match spawn_managed(&mut cmd) {
        Ok(child) => child,
        Err(err) => {
            eprintln!("OpenSciDesk: cannot start server: {err}");
            return 1;
        }
    };
    logger.log(&format!(
        "started server pid {} on {}:{}",
        child.id(),
        runtime.config.bind_host,
        runtime.port
    ));

    let start = Instant::now();
    let mut deadline = ProgressDeadline::new(HEALTH_DEADLINE, HEALTH_HARD_DEADLINE);
    let mut ready = false;
    let mut slow_notice = false;
    while !shutdown.load(Ordering::SeqCst) {
        if let Ok(Some(status)) = child.try_wait() {
            eprintln!(
                "OpenSciDesk: server exited during startup ({status}); see {}",
                log_path.display()
            );
            return exit_code_for(status, false).max(1);
        }
        if health::probe_identity(&runtime.config.client_host, runtime.port, &expected) {
            ready = true;
            break;
        }
        if !slow_notice && start.elapsed() >= Duration::from_secs(10) {
            slow_notice = true;
            logger.log("First launch can take a minute…");
        }
        let log_size = std::fs::metadata(&log_path).map(|m| m.len()).unwrap_or(0);
        if deadline.expired(Instant::now(), log_size) {
            break;
        }
        std::thread::sleep(health::poll_interval(start.elapsed()));
    }
    if ready {
        config::save_last_port(&runtime.config.data_dir, runtime.port);
        crate::startup_trace::mark("server_ready");
        let url = runtime.resolve_url();
        present_url(&url, opts.no_browser, &logger);
    } else if !shutdown.load(Ordering::SeqCst) {
        eprintln!(
            "OpenSciDesk: server did not become healthy within {}s; still waiting (logs: {}).",
            HEALTH_DEADLINE.as_secs(),
            log_path.display()
        );
    }

    let mut term_sent_at: Option<Instant> = None;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                let requested = shutdown.load(Ordering::SeqCst);
                logger.log(&format!("server exited: {status}"));
                return exit_code_for(status, requested);
            }
            Ok(None) => {}
            Err(err) => {
                eprintln!("OpenSciDesk: cannot wait for server: {err}");
                return 1;
            }
        }
        if shutdown.load(Ordering::SeqCst) {
            match term_sent_at {
                None => {
                    eprintln!("OpenSciDesk: stopping server…");
                    child.close_lifeline();
                    send_sigterm(child.id());
                    term_sent_at = Some(Instant::now());
                }
                Some(at) if at.elapsed() >= SHUTDOWN_GRACE => {
                    let _ = child.kill();
                    let status = child.wait_timeout(Duration::from_secs(5));
                    return status.map(|s| exit_code_for(s, true)).unwrap_or(1);
                }
                Some(_) => {}
            }
        }
        std::thread::sleep(Duration::from_millis(200));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn parses_flags() {
        assert_eq!(parse_args(args(&[])).unwrap(), Options::default());
        let opts = parse_args(args(&["--no-browser", "-V"])).unwrap();
        assert!(opts.no_browser && opts.version && !opts.help);
        assert!(parse_args(args(&["-h"])).unwrap().help);
        assert!(parse_args(args(&["--bogus"])).is_err());
    }

    #[test]
    fn exit_codes_follow_child() {
        assert_eq!(exit_code_for(ExitStatus::from_raw(0), false), 0);
        assert_eq!(exit_code_for(ExitStatus::from_raw(3 << 8), false), 3);
        assert_eq!(exit_code_for(ExitStatus::from_raw(15), true), 0);
        assert_eq!(exit_code_for(ExitStatus::from_raw(9), false), 137);
    }

    #[test]
    fn version_falls_back_to_crate() {
        assert_eq!(read_version(None), env!("CARGO_PKG_VERSION"));
    }
}
