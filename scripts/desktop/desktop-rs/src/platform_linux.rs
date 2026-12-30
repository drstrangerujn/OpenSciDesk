//! Linux launcher: a zero-GTK process supervisor that starts the bundled
//! Python runtime and opens the default browser when a display is present.

use crate::config::{self, Config};
use crate::health::{self, HealthIdentity, ProgressDeadline};
use crate::logging::{self, Logger};
use crate::process_util::send_sigterm;
use crate::unix_runtime::{PythonRuntime, ReuseOutcome};
use crate::url_policy;
use std::os::unix::process::ExitStatusExt;
use std::process::ExitStatus;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant};

const HEALTH_DEADLINE: Duration = Duration::from_secs(35);
const HEALTH_HARD_DEADLINE: Duration = Duration::from_secs(300);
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
        let ver = app_dir
            .as_deref()
            .map(config::app_version)
            .unwrap_or_else(|_| env!("CARGO_PKG_VERSION").to_string());
        println!("OpenSciDesk {ver}");
        return 0;
    }
    let config = match Config::from_env() {
        Ok(config) => config,
        Err(err) => {
            eprintln!("OpenSciDesk: {err}");
            return 1;
        }
    };
    let runtime = PythonRuntime {
        python: config.app_dir.join("runtime").join("bin").join("python3"),
        src: config.app_dir.join("src"),
        enforce_sandbox: false,
        config,
    };
    if let Err(err) = runtime.validate() {
        eprintln!("OpenSciDesk: {err}");
        return 1;
    }
    if let Err(err) = std::fs::create_dir_all(runtime.config.logs_dir()) {
        eprintln!(
            "OpenSciDesk: cannot create {}: {err}",
            runtime.config.logs_dir().display()
        );
        return 1;
    }
    logging::rotate_logs(&runtime.config.logs_dir());
    let logger = Logger::new(&runtime.config.logs_dir(), "launcher.log");
    let _ = std::fs::create_dir_all(runtime.config.data_dir.join("pycache"));

    let version = config::app_version(&runtime.config.app_dir);
    match runtime.try_reuse_or_stop_stale(&version, &logger) {
        ReuseOutcome::Reused(url) => {
            present_url(&url, opts.no_browser, &logger);
            return 0;
        }
        ReuseOutcome::StopFailed(err) => {
            eprintln!("OpenSciDesk: {err}");
            return 1;
        }
        ReuseOutcome::NotRunning => {}
    }

    let shutdown = Arc::new(AtomicBool::new(false));
    let signal_wake = Arc::new((Mutex::new(false), Condvar::new()));
    {
        let shutdown = shutdown.clone();
        let wake = signal_wake.clone();
        if let Err(err) = ctrlc::set_handler(move || {
            shutdown.store(true, Ordering::SeqCst);
            let mut flag = config::lock_unpoisoned(&wake.0);
            *flag = true;
            wake.1.notify_all();
        }) {
            logger.log(&format!("cannot install signal handler: {err}"));
        }
    }
    if shutdown.load(Ordering::SeqCst) {
        return 0;
    }

    let nonce = health::generate_nonce();
    let spawn_expected = HealthIdentity::expected(version, Some(&nonce));
    let port = config::allocate_port(&runtime.config.bind_host, runtime.config.preferred_port);
    let (mut child, log_path) = match runtime.spawn_serve(port, &nonce) {
        Ok(pair) => pair,
        Err(err) => {
            eprintln!("OpenSciDesk: {err}");
            return 1;
        }
    };
    logger.log(&format!(
        "started server pid {} on {}:{}",
        child.id(),
        runtime.config.bind_host,
        port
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
        if health::probe_identity(&runtime.config.client_host, port, &spawn_expected) {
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
        config::save_last_port(&runtime.config.data_dir, port);
        crate::startup_trace::mark("server_ready");
        let url = runtime.resolve_url(port);
        present_url(&url, opts.no_browser, &logger);
    } else if !shutdown.load(Ordering::SeqCst) {
        eprintln!(
            "OpenSciDesk: server did not become healthy within {}s; still waiting (logs: {}).",
            HEALTH_DEADLINE.as_secs(),
            log_path.display()
        );
    }

    let mut term_sent_at: Option<Instant> = None;
    let mut last_late_probe = Instant::now();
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
        if !ready
            && !shutdown.load(Ordering::SeqCst)
            && last_late_probe.elapsed() >= Duration::from_secs(1)
        {
            last_late_probe = Instant::now();
            if health::probe_identity(&runtime.config.client_host, port, &spawn_expected) {
                ready = true;
                config::save_last_port(&runtime.config.data_dir, port);
                crate::startup_trace::mark("server_ready");
                let url = runtime.resolve_url(port);
                present_url(&url, opts.no_browser, &logger);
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
        let wait_for = if term_sent_at.is_some() {
            Duration::from_millis(50)
        } else {
            Duration::from_millis(200)
        };
        let guard = config::lock_unpoisoned(&signal_wake.0);
        if !*guard {
            let _ = signal_wake.1.wait_timeout(guard, wait_for);
        } else {
            drop(guard);
            std::thread::sleep(wait_for);
        }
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
}
