//! WSL2 backend support.
//!
//! Parsing, classification and argument building are pure and compiled on all
//! platforms so they are unit-tested on Linux; the orchestration that shells
//! out to `wsl.exe` is Windows-only.

use serde::Serialize;
use std::net::Ipv4Addr;

/// Name of the dedicated distribution imported from the shipped rootfs.
#[cfg(target_os = "windows")]
pub const DEDICATED_DISTRO: &str = "OpenSciDesk";
/// Exit code of `bootstrap.sh preflight` meaning "run `prepare` as root".
#[cfg(target_os = "windows")]
pub const PREFLIGHT_NEEDS_PREPARE: i32 = 10;

/// Outcome of probing the local WSL installation.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum WslProbeKind {
    Ready,
    NeedsRootfsImport,
    WslMissingOrDisabled,
    VirtualizationDisabled,
    Wsl1Only,
    Error,
}

impl WslProbeKind {
    #[cfg(target_os = "windows")]
    pub fn as_str(self) -> &'static str {
        match self {
            WslProbeKind::Ready => "ready",
            WslProbeKind::NeedsRootfsImport => "needs_rootfs_import",
            WslProbeKind::WslMissingOrDisabled => "wsl_missing_or_disabled",
            WslProbeKind::VirtualizationDisabled => "virtualization_disabled",
            WslProbeKind::Wsl1Only => "wsl1_only",
            WslProbeKind::Error => "error",
        }
    }

    /// Whether the "Enable WSL2" action may fix this state.
    pub fn offers_enable(self) -> bool {
        matches!(
            self,
            WslProbeKind::WslMissingOrDisabled
                | WslProbeKind::VirtualizationDisabled
                | WslProbeKind::Wsl1Only
        )
    }
}

/// One row of `wsl.exe --list --verbose`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WslDistroInfo {
    pub name: String,
    pub state: String,
    pub version: u8,
    pub is_default: bool,
}

/// Full probe result.
#[cfg(target_os = "windows")]
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WslProbeResult {
    pub kind: WslProbeKind,
    pub distros: Vec<WslDistroInfo>,
    pub target: Option<WslDistroInfo>,
    pub detail: String,
}

/// Result of the elevated `wsl --install --no-distribution`.
#[cfg(target_os = "windows")]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WslEnableOutcome {
    Success,
    RebootRequired,
}

fn decode_utf16le(bytes: &[u8]) -> String {
    let (pairs, _) = bytes.as_chunks::<2>();
    let units = pairs.iter().map(|pair| u16::from_le_bytes(*pair));
    char::decode_utf16(units)
        .map(|r| r.unwrap_or(char::REPLACEMENT_CHARACTER))
        .collect()
}

fn looks_like_utf16le(bytes: &[u8]) -> bool {
    let pairs = bytes.len() / 2;
    if pairs == 0 {
        return false;
    }
    let (chunks, _) = bytes.as_chunks::<2>();
    let odd_zeros = chunks.iter().filter(|p| p[1] == 0).count();
    let even_zeros = chunks.iter().filter(|p| p[0] == 0).count();
    odd_zeros * 4 >= pairs && odd_zeros > even_zeros
}

/// Decode `wsl.exe` output: UTF-16LE with BOM, BOM-less UTF-16LE (detected
/// heuristically) or UTF-8. NULs, BOMs and carriage returns are removed.
pub fn clean_wsl_output(bytes: &[u8]) -> String {
    let text = if let Some(rest) = bytes.strip_prefix(&[0xFF, 0xFE]) {
        decode_utf16le(rest)
    } else if let Some(rest) = bytes.strip_prefix(&[0xEF, 0xBB, 0xBF]) {
        String::from_utf8_lossy(rest).into_owned()
    } else if looks_like_utf16le(bytes) {
        decode_utf16le(bytes)
    } else {
        String::from_utf8_lossy(bytes).into_owned()
    };
    text.chars()
        .filter(|c| !matches!(c, '\0' | '\u{feff}' | '\r'))
        .collect()
}

fn is_helper_distro(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    ["docker-desktop", "rancher-desktop", "podman-machine"]
        .iter()
        .any(|prefix| lower.starts_with(prefix))
}

/// Parse `wsl.exe --list --verbose` output, skipping the (possibly localized)
/// header and container-engine helper distributions.
pub fn parse_distros(output: &str) -> Vec<WslDistroInfo> {
    let mut distros = Vec::new();
    for raw in output.lines() {
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            continue;
        }
        let (is_default, body) = match trimmed.strip_prefix('*') {
            Some(rest) => (true, rest.trim()),
            None => (false, trimmed),
        };
        let columns: Vec<&str> = body
            .split("  ")
            .map(str::trim)
            .filter(|c| !c.is_empty())
            .collect();
        let (name, state, version) = if columns.len() >= 3 {
            (
                columns[0].to_string(),
                columns[1].to_string(),
                columns[columns.len() - 1],
            )
        } else {
            let tokens: Vec<&str> = body.split_whitespace().collect();
            if tokens.len() < 3 {
                continue;
            }
            let n = tokens.len();
            (tokens[..n - 2].join(" "), tokens[n - 2].to_string(), tokens[n - 1])
        };
        let Ok(version) = version.parse::<u8>() else {
            continue; // header row
        };
        if name.is_empty() || is_helper_distro(&name) {
            continue;
        }
        distros.push(WslDistroInfo {
            name,
            state,
            version,
            is_default,
        });
    }
    distros
}

const VIRTUALIZATION_HINTS: &[&str] = &[
    "hcs_e_hyperv_not_installed",
    "0x80370102",
    "virtual machine platform",
    "enable virtualization",
    "virtualization is enabled",
    "virtualization in the bios",
    "wsl2 is not supported",
    "wsl 2 is not supported",
];

const MISSING_HINTS: &[&str] = &[
    "wsl_e_wsl_optional_component_required",
    "0x8007019e",
    "is not installed",
    "not been enabled",
    "is not enabled",
];

/// Classify the probe outputs, including whether `wsl --status` succeeded.
/// When `wsl --status` succeeds and no distributions are parsed (e.g. localized
/// Windows where `wsl --list` emits non-English text), treat it as
/// `NeedsRootfsImport` instead of `Error`.
pub fn classify_probe_with_status(
    wsl_available: bool,
    status_ok: bool,
    status_text: &str,
    list_ok: bool,
    list_text: &str,
    distros: &[WslDistroInfo],
    target: &str,
) -> WslProbeKind {
    if !wsl_available {
        return WslProbeKind::WslMissingOrDisabled;
    }
    let text = format!("{status_text}\n{list_text}").to_lowercase();
    if VIRTUALIZATION_HINTS.iter().any(|h| text.contains(h)) {
        return WslProbeKind::VirtualizationDisabled;
    }
    if let Some(distro) = distros.iter().find(|d| d.name.eq_ignore_ascii_case(target)) {
        return if distro.version >= 2 {
            WslProbeKind::Ready
        } else {
            WslProbeKind::Wsl1Only
        };
    }
    if MISSING_HINTS.iter().any(|h| text.contains(h)) {
        return WslProbeKind::WslMissingOrDisabled;
    }
    if list_ok || (status_ok && distros.is_empty()) || text.contains("no installed distributions") {
        return WslProbeKind::NeedsRootfsImport;
    }
    WslProbeKind::Error
}

/// Classify the probe outputs. `wsl_available` is false when `wsl.exe` could
/// not be started at all.
#[cfg(test)]
pub fn classify_probe(
    wsl_available: bool,
    status_text: &str,
    list_ok: bool,
    list_text: &str,
    distros: &[WslDistroInfo],
    target: &str,
) -> WslProbeKind {
    classify_probe_with_status(wsl_available, false, status_text, list_ok, list_text, distros, target)
}

/// Convert `HKCU\Software\Microsoft\Windows\CurrentVersion\Lxss\<guid>` values
/// into a [`WslDistroInfo`]. Bit `0x08` of `Flags` marks WSL2.
pub fn distro_from_registry_values(name: &str, flags: u32, is_default: bool) -> Option<WslDistroInfo> {
    let name = name.trim();
    if name.is_empty() || is_helper_distro(name) {
        return None;
    }
    let version = if (flags & 0x08) != 0 { 2 } else { 1 };
    Some(WslDistroInfo {
        name: name.to_string(),
        state: "Registered".to_string(),
        version,
        is_default,
    })
}

/// Observation of our own recorded WSL server during startup.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OwnServerProbe {
    Healthy,
    VersionMismatch,
    Foreign,
    Refused,
    TimedOut,
}

/// Pure startup decision table so another user's server on `preferred` can
/// never cause us to stop our own healthy server, and an alive-but-slow server
/// is never killed automatically.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WslStartupAction {
    Reuse(u16),
    StopAndSpawn(u16),
    WaitUnresponsive(u16),
    SpawnNew,
}

pub fn decide_wsl_startup(own_port: Option<u16>, own_probe: Option<OwnServerProbe>) -> WslStartupAction {
    let Some(port) = own_port else {
        return WslStartupAction::SpawnNew;
    };
    match own_probe {
        Some(OwnServerProbe::Healthy) => WslStartupAction::Reuse(port),
        Some(OwnServerProbe::TimedOut) => WslStartupAction::WaitUnresponsive(port),
        Some(OwnServerProbe::VersionMismatch)
        | Some(OwnServerProbe::Foreign)
        | Some(OwnServerProbe::Refused)
        | None => WslStartupAction::StopAndSpawn(port),
    }
}

/// True when `.wslconfig` disables localhost forwarding (and mirrored
/// networking, which ignores that key, is not enabled).
pub fn is_localhost_forwarding_disabled(wslconfig_content: &str) -> bool {
    let mut in_wsl2 = false;
    let mut forwarding_disabled = false;
    let mut mirrored = false;
    for raw in wslconfig_content.lines() {
        let line = raw.trim().trim_start_matches('\u{feff}').trim();
        if line.is_empty() || line.starts_with('#') || line.starts_with(';') {
            continue;
        }
        if line.starts_with('[') {
            let section = line
                .split(['#', ';'])
                .next()
                .unwrap_or(line)
                .trim()
                .trim_start_matches('[')
                .trim_end_matches(']')
                .trim();
            in_wsl2 = section.eq_ignore_ascii_case("wsl2");
            continue;
        }
        if !in_wsl2 {
            continue;
        }
        let Some((key, value)) = line.split_once('=') else {
            continue;
        };
        let value = value
            .split(['#', ';'])
            .next()
            .unwrap_or("")
            .trim()
            .trim_matches('"')
            .to_ascii_lowercase();
        let key = key.trim();
        if key.eq_ignore_ascii_case("localhostForwarding") {
            forwarding_disabled = matches!(value.as_str(), "false" | "0" | "no" | "off");
        } else if key.eq_ignore_ascii_case("networkingMode") {
            mirrored = value == "mirrored";
        }
    }
    forwarding_disabled && !mirrored
}

/// First non-loopback, non-link-local IPv4 address in `output` (works for
/// `hostname -I` and `ip -4 addr` output).
pub fn extract_first_non_loopback_ipv4(output: &str) -> Option<String> {
    output
        .split(|c: char| c.is_whitespace() || c == ',')
        .filter_map(|token| token.split('/').next())
        .filter_map(|token| token.parse::<Ipv4Addr>().ok())
        .find(|ip| !ip.is_loopback() && !ip.is_unspecified() && !ip.is_link_local() && !ip.is_broadcast())
        .map(|ip| ip.to_string())
}

/// Convert a Windows path to its WSL Linux path.
///
/// Drive paths map to `/mnt/<drive>/...`; `\\wsl.localhost\<distro>\...`
/// (and `\\wsl$\...`) map to the distro's Linux path. Other UNC paths return
/// `None` so callers can fall back to `wslpath`.
pub fn win_to_wsl_path(path: &str) -> Option<String> {
    let path = path.trim();
    if path.is_empty() {
        return None;
    }
    for prefix in [r"\\wsl.localhost\", r"\\wsl$\"] {
        if let Some(rest) = path.strip_prefix(prefix) {
            let mut parts = rest.splitn(2, '\\');
            let _distro = parts.next()?;
            let tail = parts.next().unwrap_or("");
            let tail = tail.replace('\\', "/");
            let tail = tail.trim_start_matches('/');
            return Some(format!("/{tail}"));
        }
    }
    if path.starts_with(r"\\") {
        return None;
    }
    let bytes = path.as_bytes();
    if bytes.len() >= 2 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':' {
        let drive = (bytes[0] as char).to_ascii_lowercase();
        let rest = path[2..].replace('\\', "/");
        let rest = rest.trim_start_matches('/');
        return Some(format!("/mnt/{drive}/{rest}"));
    }
    None
}

/// True for a valid POSIX environment variable name.
pub fn is_valid_env_name(name: &str) -> bool {
    let mut chars = name.chars();
    matches!(chars.next(), Some(c) if c == '_' || c.is_ascii_alphabetic())
        && chars.all(|c| c == '_' || c.is_ascii_alphanumeric())
}

/// Parse a user-provided list of variable names to pass through to WSL
/// (separated by commas, semicolons or whitespace).
pub fn parse_passthrough_names(spec: &str) -> Vec<String> {
    let mut names: Vec<String> = Vec::new();
    for name in spec.split(|c: char| c == ',' || c == ';' || c.is_whitespace()) {
        let name = name.trim();
        if is_valid_env_name(name) && !names.iter().any(|n| n == name) {
            names.push(name.to_string());
        }
    }
    names
}

pub use crate::config::merge_no_proxy;

/// Parse `prepare-launch` stdout to determine whether a daemon PID is live.
/// Returns `false` only when `running-pid=none` is explicitly reported.
pub fn parse_prepare_launch_has_running_daemon(output: &str) -> bool {
    for line in output.lines() {
        if let Some(val) = line.trim().strip_prefix("running-pid=") {
            return val.trim() != "none";
        }
    }
    true
}

/// Collect optional WSL environment overrides from Windows-side variables
/// without hardcoding any regional endpoints.
pub fn collect_extra_wsl_env_with(lookup: impl Fn(&str) -> Option<String>) -> Vec<(String, String)> {
    let mut out: Vec<(String, String)> = Vec::new();
    let mut upsert = |key: &str, val: &str| {
        if let Some(slot) = out.iter_mut().find(|(k, _)| k == key) {
            slot.1 = val.to_string();
        } else {
            out.push((key.to_string(), val.to_string()));
        }
    };

    if let Some(pypi) = crate::config::env_first_with(&["OPENSCIDESK_WSL_PYPI_INDEX"], &lookup) {
        if pypi.eq_ignore_ascii_case("off") {
            upsert("OPENAI4S_PYPI_INDEX_URL", "off");
        } else {
            upsert("OPENAI4S_PYPI_INDEX_URL", &pypi);
            upsert("PIP_INDEX_URL", &pypi);
            upsert("UV_DEFAULT_INDEX", &pypi);
        }
    }
    if let Some(conda) = crate::config::env_first_with(&["OPENSCIDESK_WSL_CONDA_MIRROR"], &lookup) {
        upsert("OPENAI4S_CONDA_MIRROR", &conda);
    }
    if let Some(fake_ip) = crate::config::env_first_with(&["OPENSCIDESK_WSL_FAKE_IP_DNS"], &lookup) {
        upsert("OPENAI4S_FAKE_IP_DNS_MODE", &fake_ip);
    }
    if let Some(proxy) = crate::config::env_first_with(&["OPENSCIDESK_WSL_PROXY"], &lookup) {
        for var in [
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
        ] {
            upsert(var, &proxy);
        }
    }
    if let Some(spec) = crate::config::env_first_with(&["OPENSCIDESK_WSL_PASSTHROUGH"], &lookup) {
        for name in parse_passthrough_names(&spec) {
            if let Some(val) = lookup(&name) {
                upsert(&name, &val);
            }
        }
    }
    out
}

/// Environment forwarded into every `bootstrap.sh` invocation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BootstrapEnv {
    pub host: String,
    pub port: u16,
    /// Value for `OPENSCIDESK_SLIM_RUNTIME` (`"1"` unless the user overrode it).
    pub slim_runtime: String,
    /// Linux-side data directory, when configured.
    pub wsl_data_dir: Option<String>,
    /// Value for `NO_PROXY` / `no_proxy`.
    pub no_proxy: String,
    /// Per-launch nonce passed to the server as `OPENSCIDESK_LAUNCH_NONCE`.
    pub launch_nonce: Option<String>,
    /// User-configured pass-through variables.
    pub extra_env: Vec<(String, String)>,
}

const RESERVED_ENV: &[&str] = &[
    "OPENSCIDESK_HOST",
    "OPENSCIDESK_PORT",
    "OPENAI4S_HOST",
    "OPENAI4S_PORT",
    "OPENSCIDESK_SLIM_RUNTIME",
    "OPENSCIDESK_LAUNCH_NONCE",
    "OPENAI4S_DATA_DIR",
    "OPENSCIDESK_DATA_DIR",
    "NO_PROXY",
    "no_proxy",
];

/// `wsl.exe` invocation separating command-line args from secret-bearing
/// environment variables forwarded via `WSLENV`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BootstrapInvocation {
    pub args: Vec<String>,
    pub child_env: Vec<(String, String)>,
    pub wslenv: String,
}

/// Merge variable names into an existing `WSLENV` string without duplicates
/// (preserving existing `/flags` entries).
pub fn merge_wslenv(existing: Option<&str>, names: &[String]) -> String {
    let mut entries: Vec<String> = Vec::new();
    fn entry_key(entry: &str) -> &str {
        entry.split('/').next().unwrap_or(entry).trim()
    }
    for raw in existing.unwrap_or("").split(':') {
        let entry = raw.trim();
        let key = entry_key(entry);
        if !entry.is_empty()
            && !entries
                .iter()
                .any(|e| entry_key(e).eq_ignore_ascii_case(key))
        {
            entries.push(entry.to_string());
        }
    }
    for name in names {
        let name = name.trim();
        if !is_valid_env_name(name) {
            continue;
        }
        if !entries
            .iter()
            .any(|e| entry_key(e).eq_ignore_ascii_case(name))
        {
            entries.push(name.to_string());
        }
    }
    entries.join(":")
}

/// Build a `wsl.exe` invocation:
/// non-secret runtime settings stay on `--exec env`, while `extra_env` (proxy
/// credentials and passthrough secrets) are placed in `child_env` and forwarded
/// by name via `WSLENV` so they never appear on the `wsl.exe` command line.
pub fn build_bootstrap_invocation(
    distro: &str,
    user: Option<&str>,
    bootstrap_linux: &str,
    env: &BootstrapEnv,
    args: &[String],
    existing_wslenv: Option<&str>,
) -> BootstrapInvocation {
    let mut out = vec!["-d".to_string(), distro.to_string()];
    if let Some(user) = user.filter(|u| !u.is_empty()) {
        out.push("-u".into());
        out.push(user.to_string());
    }
    out.push("--exec".into());
    out.push("env".into());
    out.push(format!("OPENSCIDESK_HOST={}", env.host));
    out.push(format!("OPENSCIDESK_PORT={}", env.port));
    out.push(format!("OPENSCIDESK_SLIM_RUNTIME={}", env.slim_runtime));
    if let Some(nonce) = env.launch_nonce.as_deref().filter(|n| !n.is_empty()) {
        out.push(format!("OPENSCIDESK_LAUNCH_NONCE={nonce}"));
    }
    if let Some(dir) = env.wsl_data_dir.as_deref().filter(|d| !d.is_empty()) {
        out.push(format!("OPENSCIDESK_DATA_DIR={dir}"));
    }
    out.push(format!("NO_PROXY={}", env.no_proxy));
    out.push(format!("no_proxy={}", env.no_proxy));
    let mut child_env: Vec<(String, String)> = Vec::new();
    let mut names: Vec<String> = Vec::new();
    for (key, value) in &env.extra_env {
        if is_valid_env_name(key) && !RESERVED_ENV.contains(&key.as_str()) {
            child_env.push((key.clone(), value.clone()));
            names.push(key.clone());
        }
    }
    let wslenv = merge_wslenv(existing_wslenv, &names);
    out.push("sh".into());
    out.push(bootstrap_linux.to_string());
    out.extend(args.iter().cloned());
    BootstrapInvocation {
        args: out,
        child_env,
        wslenv,
    }
}

/// Build `wsl.exe` arguments (without secret `extra_env` values on the command line).
#[cfg(test)]
pub fn build_bootstrap_args(
    distro: &str,
    user: Option<&str>,
    bootstrap_linux: &str,
    env: &BootstrapEnv,
    args: &[String],
) -> Vec<String> {
    build_bootstrap_invocation(distro, user, bootstrap_linux, env, args, None).args
}

#[cfg(target_os = "windows")]
pub use runtime::*;

#[cfg(target_os = "windows")]
mod runtime {
    use super::*;
    use crate::config::{self, Config};
    use crate::health::{self, HealthIdentity, HealthProbeResult, ProgressDeadline, ReadyState};
    use crate::launch::{self, LaunchUrl, StartupExit};
    use crate::logging::{self, Logger};
    use crate::manifest::{self, PackageFacts};
    use crate::ownership::{self, DaemonStatus};
    use crate::process_util::{hidden_command, run_with_timeout, spawn_managed, CmdOutput, ManagedChild};
    use crate::url_policy;
    use crate::win_util::{wide, wsl_exe};
    use std::path::{Path, PathBuf};
    use std::process::Stdio;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Mutex;
    use std::time::{Duration, Instant};

    const PROBE_TIMEOUT: Duration = Duration::from_secs(8);
    const SHORT_TIMEOUT: Duration = Duration::from_secs(60);
    const LONG_TIMEOUT: Duration = Duration::from_secs(20 * 60);
    const HEALTH_DEADLINE: Duration = Duration::from_secs(60);
    const HEALTH_HARD_DEADLINE: Duration = Duration::from_secs(300);
    const ERROR_SUCCESS_REBOOT_REQUIRED: u32 = 3010;

    /// Progress notifications emitted while starting the backend.
    #[derive(Debug, Clone)]
    pub enum Progress {
        Status(String, u8),
        Log(String),
    }

    /// Startup failure with an optional WSL classification for the UI.
    #[derive(Debug, Clone)]
    pub struct BackendError {
        pub kind: Option<WslProbeKind>,
        pub message: String,
        pub show_migrate: bool,
    }

    impl BackendError {
        fn new(message: impl Into<String>) -> Self {
            Self {
                kind: None,
                message: message.into(),
                show_migrate: false,
            }
        }
        fn with_kind(kind: WslProbeKind, message: impl Into<String>) -> Self {
            Self {
                kind: Some(kind),
                message: message.into(),
                show_migrate: false,
            }
        }
    }

    #[derive(Clone)]
    struct RunState {
        bootstrap_linux: String,
        env: BootstrapEnv,
        connect_host: String,
        port: u16,
        force_host_rewrite: bool,
    }

    /// Orchestrates the Linux payload inside a WSL2 distribution.
    pub struct WslBackend {
        app_dir: PathBuf,
        facts: PackageFacts,
        config: Config,
        distro: String,
        user: Option<String>,
        logger: Logger,
        serve_child: Mutex<Option<ManagedChild>>,
        state: Mutex<Option<RunState>>,
        boot_id: Mutex<Option<String>>,
        shutting_down: AtomicBool,
    }

    fn wsl_text(out: &CmdOutput) -> String {
        let mut text = clean_wsl_output(&out.stdout);
        let err = clean_wsl_output(&out.stderr);
        if !err.trim().is_empty() {
            if !text.is_empty() {
                text.push('\n');
            }
            text.push_str(&err);
        }
        text.trim().to_string()
    }

    fn tail(text: &str, max_lines: usize) -> String {
        let lines: Vec<&str> = text.lines().collect();
        let start = lines.len().saturating_sub(max_lines);
        lines[start..].join("\n")
    }

    fn run_wsl_with_env<I, S>(
        args: I,
        extra_env: &[(String, String)],
        wslenv: Option<&str>,
        timeout: Duration,
    ) -> Result<CmdOutput, String>
    where
        I: IntoIterator<Item = S>,
        S: AsRef<std::ffi::OsStr>,
    {
        let mut cmd = hidden_command(wsl_exe());
        cmd.env("WSL_UTF8", "1");
        for (k, v) in extra_env {
            cmd.env(k, v);
        }
        if let Some(wslenv) = wslenv.filter(|s| !s.is_empty()) {
            cmd.env("WSLENV", wslenv);
        }
        cmd.args(args);
        run_with_timeout(&mut cmd, timeout).map_err(|e| format!("cannot run wsl.exe: {e}"))
    }

    fn run_wsl<I, S>(args: I, timeout: Duration) -> Result<CmdOutput, String>
    where
        I: IntoIterator<Item = S>,
        S: AsRef<std::ffi::OsStr>,
    {
        run_wsl_with_env(args, &[], None, timeout)
    }

    /// Locale-independent WSL distribution enumeration from `HKCU\...\Lxss`.
    fn read_registry_distros() -> Vec<WslDistroInfo> {
        use windows_sys::Win32::Foundation::{ERROR_MORE_DATA, ERROR_NO_MORE_ITEMS, ERROR_SUCCESS};
        use windows_sys::Win32::System::Registry::{
            RegCloseKey, RegEnumKeyExW, RegOpenKeyExW, RegQueryValueExW, HKEY, HKEY_CURRENT_USER,
            KEY_READ, REG_DWORD, REG_SZ,
        };

        unsafe fn query_sz(hkey: HKEY, name: &str) -> Option<String> {
            let name_w = wide(name);
            let mut ty = 0u32;
            let mut bytes = 0u32;
            let rc = RegQueryValueExW(
                hkey,
                name_w.as_ptr(),
                std::ptr::null(),
                &mut ty,
                std::ptr::null_mut(),
                &mut bytes,
            );
            if rc != ERROR_SUCCESS || ty != REG_SZ || bytes == 0 {
                return None;
            }
            let mut buf = vec![0u16; (bytes as usize).div_ceil(2)];
            let rc = RegQueryValueExW(
                hkey,
                name_w.as_ptr(),
                std::ptr::null(),
                &mut ty,
                buf.as_mut_ptr() as *mut u8,
                &mut bytes,
            );
            if rc != ERROR_SUCCESS {
                return None;
            }
            let len = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
            Some(String::from_utf16_lossy(&buf[..len]))
        }

        unsafe fn query_dword(hkey: HKEY, name: &str) -> Option<u32> {
            let name_w = wide(name);
            let mut ty = 0u32;
            let mut value = 0u32;
            let mut bytes = std::mem::size_of::<u32>() as u32;
            let rc = RegQueryValueExW(
                hkey,
                name_w.as_ptr(),
                std::ptr::null(),
                &mut ty,
                &mut value as *mut u32 as *mut u8,
                &mut bytes,
            );
            (rc == ERROR_SUCCESS && ty == REG_DWORD).then_some(value)
        }

        let mut out = Vec::new();
        let root_path = wide(r"Software\Microsoft\Windows\CurrentVersion\Lxss");
        let mut root: HKEY = std::ptr::null_mut();
        if unsafe {
            RegOpenKeyExW(
                HKEY_CURRENT_USER,
                root_path.as_ptr(),
                0,
                KEY_READ,
                &mut root,
            )
        } != ERROR_SUCCESS
        {
            return out;
        }
        let default_guid = unsafe { query_sz(root, "DefaultDistribution") };
        let mut index = 0u32;
        loop {
            let mut name_buf = [0u16; 256];
            let mut name_len = name_buf.len() as u32;
            let rc = unsafe {
                RegEnumKeyExW(
                    root,
                    index,
                    name_buf.as_mut_ptr(),
                    &mut name_len,
                    std::ptr::null(),
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                )
            };
            index += 1;
            if rc == ERROR_NO_MORE_ITEMS {
                break;
            }
            if rc != ERROR_SUCCESS && rc != ERROR_MORE_DATA {
                continue;
            }
            let sub_name = String::from_utf16_lossy(&name_buf[..name_len as usize]);
            let sub_w = wide(&sub_name);
            let mut sub: HKEY = std::ptr::null_mut();
            if unsafe { RegOpenKeyExW(root, sub_w.as_ptr(), 0, KEY_READ, &mut sub) }
                != ERROR_SUCCESS
            {
                continue;
            }
            let dist_name = unsafe { query_sz(sub, "DistributionName") };
            let flags = unsafe { query_dword(sub, "Flags") }.unwrap_or(0);
            unsafe { RegCloseKey(sub) };
            if let Some(name) = dist_name {
                let is_default = default_guid
                    .as_deref()
                    .is_some_and(|g| g.eq_ignore_ascii_case(&sub_name));
                if let Some(info) = distro_from_registry_values(&name, flags, is_default) {
                    out.push(info);
                }
            }
        }
        unsafe { RegCloseKey(root) };
        out
    }

    /// Probe WSL availability (`--status`, `--list --verbose`) concurrently for `distro`,
    /// falling back to `HKCU\...\Lxss` when CLI parsing yields no distros.
    pub fn probe_wsl(distro: &str) -> WslProbeResult {
        let (status_res, list_res) = std::thread::scope(|scope| {
            let status_handle = scope.spawn(|| run_wsl(["--status"], PROBE_TIMEOUT));
            let list_handle = scope.spawn(|| run_wsl(["--list", "--verbose"], PROBE_TIMEOUT));
            (
                status_handle
                    .join()
                    .unwrap_or_else(|_| Err("wsl --status thread panicked".to_string())),
                list_handle
                    .join()
                    .unwrap_or_else(|_| Err("wsl --list thread panicked".to_string())),
            )
        });
        let status = match status_res {
            Ok(out) => out,
            Err(e) => {
                return WslProbeResult {
                    kind: WslProbeKind::WslMissingOrDisabled,
                    distros: Vec::new(),
                    target: None,
                    detail: e,
                }
            }
        };
        let list = list_res.unwrap_or_default();
        let status_text = wsl_text(&status);
        let list_text = wsl_text(&list);
        let mut distros = parse_distros(&list_text);
        if distros.is_empty() {
            distros = read_registry_distros();
        }
        let mut kind = classify_probe_with_status(
            true,
            status.success(),
            &status_text,
            list.success(),
            &list_text,
            &distros,
            distro,
        );
        if status.timed_out && list.timed_out {
            kind = WslProbeKind::Error;
        }
        let target = distros
            .iter()
            .find(|d| d.name.eq_ignore_ascii_case(distro))
            .cloned();
        WslProbeResult {
            kind,
            distros,
            target,
            detail: tail(&format!("{status_text}\n{list_text}"), 40),
        }
    }

    impl WslBackend {
        pub fn new(config: Config, facts: PackageFacts, logger: Logger) -> Self {
            let distro = config::env_first(&["OPENSCIDESK_WSL_DISTRO"])
                .unwrap_or_else(|| DEDICATED_DISTRO.to_string());
            let user = config::env_first(&["OPENSCIDESK_WSL_USER"]);
            Self {
                app_dir: config.app_dir.clone(),
                facts,
                config,
                distro,
                user,
                logger,
                serve_child: Mutex::new(None),
                state: Mutex::new(None),
                boot_id: Mutex::new(None),
                shutting_down: AtomicBool::new(false),
            }
        }

        pub fn current_boot_id(&self) -> Option<String> {
            config::lock_unpoisoned(&self.boot_id).clone()
        }

        pub fn mint_launch_url(&self) -> Result<LaunchUrl, String> {
            let state = config::lock_unpoisoned(&self.state)
                .clone()
                .ok_or_else(|| "WSL backend state is not initialized".to_string())?;
            self.resolve_launch_url(
                &state,
                &self.facts.bundle_dir,
                &state.connect_host,
                state.port,
                state.force_host_rewrite,
            )
            .map_err(|e| e.message)
        }

        fn store_dir(&self) -> PathBuf {
            self.config.data_dir.join("wsl").join(&self.distro)
        }

        /// Import the dedicated distribution after verifying the rootfs digest.
        pub fn ensure_dedicated_distro(
            &self,
            progress: &dyn Fn(Progress),
        ) -> Result<(), BackendError> {
            if !self.distro.eq_ignore_ascii_case(DEDICATED_DISTRO) {
                return Err(BackendError::with_kind(
                    WslProbeKind::NeedsRootfsImport,
                    format!("WSL distribution '{}' is not installed.", self.distro),
                ));
            }
            let (Some(rootfs), Some(digest)) =
                (self.facts.rootfs_path.as_ref(), self.facts.rootfs_digest.as_ref())
            else {
                return Err(BackendError::with_kind(
                    WslProbeKind::NeedsRootfsImport,
                    "The OpenSciDesk Linux image is missing from this installation.",
                ));
            };
            progress(Progress::Status("Verifying Linux image…".into(), 15));
            manifest::verify_file_sha256(rootfs, digest).map_err(BackendError::new)?;
            progress(Progress::Log(format!("rootfs digest OK: {digest}")));

            let store = self.store_dir();
            std::fs::create_dir_all(&store)
                .map_err(|e| BackendError::new(format!("cannot create {}: {e}", store.display())))?;
            progress(Progress::Status("Importing Linux environment (first run)…".into(), 25));
            let args = vec![
                "--import".to_string(),
                self.distro.clone(),
                store.to_string_lossy().into_owned(),
                rootfs.to_string_lossy().into_owned(),
                "--version".to_string(),
                "2".to_string(),
            ];
            let out = run_wsl(&args, LONG_TIMEOUT).map_err(BackendError::new)?;
            let text = wsl_text(&out);
            self.logger.log(&format!("wsl --import: {text}"));
            if !out.success() {
                let kind = classify_probe_with_status(true, false, &text, false, "", &[], &self.distro);
                let kind = if kind.offers_enable() { Some(kind) } else { None };
                return Err(BackendError {
                    kind,
                    message: format!("Importing the Linux environment failed:\n{}", tail(&text, 20)),
                    show_migrate: false,
                });
            }
            Ok(())
        }

        fn bootstrap_windows_path(&self) -> Result<PathBuf, BackendError> {
            if let Some(custom) = config::env_first(&["OPENSCIDESK_WSL_BOOTSTRAP"]) {
                return Ok(PathBuf::from(custom));
            }
            [self.app_dir.join("wsl").join("bootstrap.sh"), self.app_dir.join("bootstrap.sh")]
                .into_iter()
                .find(|p| p.is_file())
                .ok_or_else(|| BackendError::new("bootstrap.sh is missing from this installation."))
        }

        fn wslpath(&self, path: &Path) -> Result<String, BackendError> {
            if let Some(converted) = win_to_wsl_path(&path.to_string_lossy()) {
                return Ok(converted);
            }
            let mut args = vec!["-d".to_string(), self.distro.clone()];
            if let Some(user) = &self.user {
                args.push("-u".into());
                args.push(user.clone());
            }
            args.extend(["--exec".into(), "wslpath".into(), "-a".into()]);
            args.push(path.to_string_lossy().into_owned());
            let out = run_wsl(&args, SHORT_TIMEOUT).map_err(BackendError::new)?;
            let text = clean_wsl_output(&out.stdout).trim().to_string();
            if !out.success() || text.is_empty() {
                return Err(BackendError::new(format!(
                    "wslpath failed for {}: {}",
                    path.display(),
                    wsl_text(&out)
                )));
            }
            Ok(text.lines().next().unwrap_or("").trim().to_string())
        }

        fn wsl_ipv4(&self) -> Option<String> {
            let args: Vec<String> = [
                "-d",
                &self.distro,
                "--exec",
                "sh",
                "-c",
                "hostname -I 2>/dev/null; ip -4 addr 2>/dev/null",
            ]
            .iter()
            .map(|s| s.to_string())
            .collect();
            let out = run_wsl(&args, SHORT_TIMEOUT).ok()?;
            extract_first_non_loopback_ipv4(&clean_wsl_output(&out.stdout))
        }

        fn stop_cli(&self, state: &RunState, bundle: &str, timeout: Duration) -> Result<CmdOutput, BackendError> {
            self.bootstrap(state, false, &["cli", bundle, "stop"], timeout)
        }

        pub fn is_child_alive(&self) -> Option<bool> {
            let mut guard = config::lock_unpoisoned(&self.serve_child);
            let child = guard.as_mut()?;
            match child.try_wait() {
                Ok(Some(_)) => Some(false),
                Ok(None) => Some(true),
                Err(_) => None,
            }
        }

        fn bootstrap(
            &self,
            state: &RunState,
            as_root: bool,
            args: &[&str],
            timeout: Duration,
        ) -> Result<CmdOutput, BackendError> {
            let user = if as_root { Some("root") } else { self.user.as_deref() };
            let args: Vec<String> = args.iter().map(|s| s.to_string()).collect();
            let existing_wslenv = std::env::var("WSLENV").ok();
            let inv = build_bootstrap_invocation(
                &self.distro,
                user,
                &state.bootstrap_linux,
                &state.env,
                &args,
                existing_wslenv.as_deref(),
            );
            let out = run_wsl_with_env(&inv.args, &inv.child_env, Some(&inv.wslenv), timeout)
                .map_err(BackendError::new)?;
            self.logger.log(&format!(
                "bootstrap {} -> {:?}{}\n{}",
                args.join(" "),
                out.code,
                if out.timed_out { " (timed out)" } else { "" },
                logging::redact_lines(&tail(&wsl_text(&out), 40))
            ));
            Ok(out)
        }

        /// Run `bootstrap.sh` for secret-bearing commands (`cli <bundle> url`)
        /// logging ONLY the command name, exit code, and timeout flag.
        fn bootstrap_secret(
            &self,
            state: &RunState,
            as_root: bool,
            args: &[&str],
            timeout: Duration,
        ) -> Result<CmdOutput, BackendError> {
            let user = if as_root { Some("root") } else { self.user.as_deref() };
            let args: Vec<String> = args.iter().map(|s| s.to_string()).collect();
            let existing_wslenv = std::env::var("WSLENV").ok();
            let inv = build_bootstrap_invocation(
                &self.distro,
                user,
                &state.bootstrap_linux,
                &state.env,
                &args,
                existing_wslenv.as_deref(),
            );
            let out = run_wsl_with_env(&inv.args, &inv.child_env, Some(&inv.wslenv), timeout)
                .map_err(BackendError::new)?;
            self.logger.log(&format!(
                "bootstrap_secret {} -> {:?}{}",
                args.join(" "),
                out.code,
                if out.timed_out { " (timed out)" } else { "" },
            ));
            Ok(out)
        }

        fn build_env(&self, bind_host: &str, port: u16, nonce: &str) -> BootstrapEnv {
            let extra_env = collect_extra_wsl_env_with(|name| std::env::var(name).ok());
            BootstrapEnv {
                host: bind_host.to_string(),
                port,
                slim_runtime: config::slim_runtime_value(),
                wsl_data_dir: config::env_first(&["OPENSCIDESK_WSL_DATA_DIR"]),
                no_proxy: merge_no_proxy(config::env_first(&["NO_PROXY", "no_proxy"]).as_deref()),
                launch_nonce: Some(nonce.to_string()),
                extra_env,
            }
        }

        fn wslconfig_disables_forwarding(&self) -> bool {
            config::env_first(&["USERPROFILE"])
                .map(|home| PathBuf::from(home).join(".wslconfig"))
                .and_then(|path| std::fs::read(path).ok())
                .map(|bytes| is_localhost_forwarding_disabled(&clean_wsl_output(&bytes)))
                .unwrap_or(false)
        }

        /// Port of the live server of our own data directory inside WSL.
        fn own_server_port(&self, state: &RunState, bundle: &str) -> Option<u16> {
            let json_out = self
                .bootstrap(
                    state,
                    false,
                    &["cli", bundle, "status", "--json"],
                    SHORT_TIMEOUT,
                )
                .ok()?;
            let status = if json_out.code == Some(2)
                && !clean_wsl_output(&json_out.stdout).trim_start().starts_with('{')
            {
                let text_out = self
                    .bootstrap(state, false, &["cli", bundle, "status"], SHORT_TIMEOUT)
                    .ok()?;
                ownership::parse_status(text_out.code, &clean_wsl_output(&text_out.stdout))
            } else {
                ownership::parse_status(json_out.code, &clean_wsl_output(&json_out.stdout))
            };
            match status {
                DaemonStatus::Running(port) => Some(port),
                // `url` reads the recorded address and does not ask the server.
                DaemonStatus::Unresponsive => {
                    let out = self
                        .bootstrap_secret(state, false, &["cli", bundle, "url"], SHORT_TIMEOUT)
                        .ok()?;
                    url_policy::extract_http_url(&clean_wsl_output(&out.stdout))
                        .and_then(|url| url_policy::split_http_url(&url))
                        .map(|parts| parts.port)
                }
                DaemonStatus::NotRunning => None,
            }
        }

        fn own_healthy_port(
            &self,
            state: &RunState,
            bundle: &str,
            host: &str,
            expected: &HealthIdentity,
        ) -> Option<u16> {
            self.own_server_port(state, bundle)
                .filter(|port| health::probe_identity(host, *port, expected))
        }

        fn resolve_launch_url(
            &self,
            state: &RunState,
            bundle: &str,
            connect_host: &str,
            port: u16,
            force_host_rewrite: bool,
        ) -> Result<LaunchUrl, BackendError> {
            let url_out =
                self.bootstrap_secret(state, false, &["cli", bundle, "url"], SHORT_TIMEOUT)?;
            let reported = if url_out.success() {
                url_policy::extract_http_url(&clean_wsl_output(&url_out.stdout))
            } else {
                None
            };
            let mut url = reported.ok_or_else(|| {
                BackendError::new("WSL did not report a launch URL for the running server")
            })?;
            if let Some(parts) = url_policy::split_http_url(&url) {
                let needs_rewrite =
                    force_host_rewrite || matches!(parts.host.as_str(), "0.0.0.0" | "::");
                if needs_rewrite {
                    url = url_policy::rewrite_url_host(&url, connect_host).unwrap_or(url);
                }
            }
            LaunchUrl::parse(&url, connect_host, port).map_err(BackendError::new)
        }

        /// Full startup sequence; returns the validated [`LaunchUrl`] the WebView should load.
        pub fn ensure_running_and_get_url(
            &self,
            progress: &dyn Fn(Progress),
        ) -> Result<LaunchUrl, BackendError> {
            if self.shutting_down.load(Ordering::SeqCst) {
                return Err(BackendError::new("OpenSciDesk is shutting down."));
            }
            let preferred = self.config.preferred_port;
            let nonce = health::generate_nonce();
            let reuse_expected = HealthIdentity::expected(self.facts.version.clone(), None);
            let spawn_expected = HealthIdentity::expected(self.facts.version.clone(), Some(&nonce));
            let forwarding_disabled = self.wslconfig_disables_forwarding();

            // Warm reuse fast path: skip wsl --status/--list, preflight and install
            // when a healthy server of the exact same version is already answering
            // and it is the server of our own data directory.
            if !forwarding_disabled {
                let client_host = self.config.client_host.clone();
                if let HealthProbeResult::Healthy(ident) =
                    health::classify_identity(&client_host, preferred, &reuse_expected)
                {
                    let bundle = self.facts.bundle_dir.clone();
                    let reused = self
                        .bootstrap_windows_path()
                        .and_then(|win| self.wslpath(&win))
                        .and_then(|bootstrap_linux| {
                            let mut state = RunState {
                                bootstrap_linux,
                                env: self.build_env(&self.config.bind_host, preferred, &nonce),
                                connect_host: client_host.clone(),
                                port: preferred,
                                force_host_rewrite: false,
                            };
                            let port = self
                                .own_healthy_port(&state, &bundle, &client_host, &reuse_expected)
                                .ok_or_else(|| BackendError::new("the server is not ours"))?;
                            state.port = port;
                            self.resolve_launch_url(&state, &bundle, &client_host, port, false)
                                .map(|url| (state, port, url))
                        });
                    match reused {
                        Ok((state, port, url)) => {
                            config::save_last_port(&self.config.data_dir, port);
                            *config::lock_unpoisoned(&self.boot_id) = ident.boot_id;
                            *config::lock_unpoisoned(&self.state) = Some(state);
                            progress(Progress::Status("Opening OpenSciDesk…".into(), 100));
                            self.logger.log(&format!(
                                "reusing running server (fast path) at {}",
                                url.base()
                            ));
                            return Ok(url);
                        }
                        Err(err) => {
                            self.logger.log(&format!(
                                "warm reuse fast path skipped ({}); falling back to full WSL startup",
                                err.message
                            ));
                        }
                    }
                }
            }

            progress(Progress::Status("Checking WSL…".into(), 5));
            let probe = probe_wsl(&self.distro);
            progress(Progress::Log(format!("WSL probe: {}", probe.kind.as_str())));
            self.logger.log(&format!("WSL probe: {:?}\n{}", probe.kind, probe.detail));
            match probe.kind {
                WslProbeKind::Ready => {}
                WslProbeKind::NeedsRootfsImport => self.ensure_dedicated_distro(progress)?,
                WslProbeKind::Wsl1Only => {
                    progress(Progress::Status("Converting distribution to WSL2…".into(), 15));
                    let out = run_wsl(["--set-version", self.distro.as_str(), "2"], LONG_TIMEOUT)
                        .map_err(BackendError::new)?;
                    if !out.success() {
                        return Err(BackendError::with_kind(
                            WslProbeKind::Wsl1Only,
                            format!("WSL2 is required.\n{}", tail(&wsl_text(&out), 12)),
                        ));
                    }
                }
                kind => {
                    let message = match kind {
                        WslProbeKind::WslMissingOrDisabled => {
                            "WSL2 is not installed or not enabled on this PC.".to_string()
                        }
                        WslProbeKind::VirtualizationDisabled => {
                            "Hardware virtualization or the Virtual Machine Platform is disabled.".to_string()
                        }
                        _ => format!("WSL could not be queried.\n{}", tail(&probe.detail, 12)),
                    };
                    return Err(BackendError::with_kind(kind, message));
                }
            }

            let mut nat_ip = if forwarding_disabled {
                progress(Progress::Status("Resolving WSL network address…".into(), 30));
                let ip = self.wsl_ipv4().ok_or_else(|| {
                    BackendError::new("localhostForwarding is disabled and the WSL IPv4 address could not be resolved.")
                })?;
                progress(Progress::Log(format!("localhost forwarding disabled; using {ip}")));
                Some(ip)
            } else {
                None
            };
            // Bind the resolved WSL IPv4 directly (never 0.0.0.0).
            let mut bind_host = nat_ip
                .clone()
                .unwrap_or_else(|| self.config.bind_host.clone());
            let connect_host = nat_ip.clone().unwrap_or_else(|| self.config.client_host.clone());

            progress(Progress::Status("Preparing Linux environment…".into(), 35));
            let bootstrap_win = self.bootstrap_windows_path()?;
            let bootstrap_linux = self.wslpath(&bootstrap_win)?;
            let payload_linux = self.wslpath(&self.facts.payload_path)?;
            let mut state = RunState {
                bootstrap_linux,
                env: self.build_env(&bind_host, preferred, &nonce),
                connect_host: connect_host.clone(),
                port: preferred,
                force_host_rewrite: nat_ip.is_some(),
            };

            let mut combined = self.bootstrap(
                &state,
                false,
                &[
                    "prepare-launch",
                    "x86_64",
                    &payload_linux,
                    &self.facts.payload_digest,
                    &self.facts.bundle_dir,
                ],
                LONG_TIMEOUT,
            )?;
            let has_running_daemon = if combined.code == Some(2) {
                // Compatibility fallback for a custom user-supplied bootstrap.sh.
                let mut pre = self.bootstrap(&state, false, &["preflight", "x86_64"], SHORT_TIMEOUT * 2)?;
                if pre.code == Some(PREFLIGHT_NEEDS_PREPARE) {
                    progress(Progress::Status("Installing Linux prerequisites…".into(), 42));
                    let prep = self.bootstrap(&state, true, &["prepare"], LONG_TIMEOUT)?;
                    if !prep.success() {
                        return Err(BackendError::new(format!(
                            "Preparing the Linux environment failed:\n{}",
                            tail(&wsl_text(&prep), 20)
                        )));
                    }
                    pre = self.bootstrap(&state, false, &["preflight", "x86_64"], SHORT_TIMEOUT * 2)?;
                }
                if !pre.success() {
                    return Err(BackendError::new(format!(
                        "Linux environment check failed:\n{}",
                        tail(&wsl_text(&pre), 20)
                    )));
                }
                progress(Progress::Status(format!("Installing OpenSciDesk {}…", self.facts.version), 55));
                let install = self.bootstrap(
                    &state,
                    false,
                    &["install", &payload_linux, &self.facts.payload_digest, &self.facts.bundle_dir],
                    LONG_TIMEOUT,
                )?;
                if !install.success() {
                    return Err(BackendError::new(format!(
                        "Installing the OpenSciDesk payload failed:\n{}",
                        tail(&wsl_text(&install), 20)
                    )));
                }
                true
            } else {
                if combined.code == Some(PREFLIGHT_NEEDS_PREPARE) {
                    progress(Progress::Status("Installing Linux prerequisites…".into(), 42));
                    let prep = self.bootstrap(&state, true, &["prepare"], LONG_TIMEOUT)?;
                    if !prep.success() {
                        return Err(BackendError::new(format!(
                            "Preparing the Linux environment failed:\n{}",
                            tail(&wsl_text(&prep), 20)
                        )));
                    }
                    progress(Progress::Status(format!("Installing OpenSciDesk {}…", self.facts.version), 55));
                    combined = self.bootstrap(
                        &state,
                        false,
                        &[
                            "prepare-launch",
                            "x86_64",
                            &payload_linux,
                            &self.facts.payload_digest,
                            &self.facts.bundle_dir,
                        ],
                        LONG_TIMEOUT,
                    )?;
                }
                if !combined.success() {
                    return Err(BackendError::new(format!(
                        "Preparing or installing OpenSciDesk failed:\n{}",
                        tail(&wsl_text(&combined), 20)
                    )));
                }
                parse_prepare_launch_has_running_daemon(&wsl_text(&combined))
            };

            let bundle = self.facts.bundle_dir.clone();
            progress(Progress::Status("Starting OpenSciDesk server…".into(), 70));
            let mut health_target = (connect_host.clone(), preferred);
            let mut already_running = false;
            // Check our own server first so another user's older server on
            // `preferred` never causes us to stop our own healthy instance.
            let own_port = if has_running_daemon {
                self.own_server_port(&state, &bundle)
            } else {
                None
            };
            let own_probe = own_port.map(|port| {
                match health::classify_identity(&connect_host, port, &reuse_expected) {
                    HealthProbeResult::Healthy(_) => OwnServerProbe::Healthy,
                    HealthProbeResult::VersionMismatch(_) => OwnServerProbe::VersionMismatch,
                    HealthProbeResult::Foreign => OwnServerProbe::Foreign,
                    HealthProbeResult::TimedOut => OwnServerProbe::TimedOut,
                    HealthProbeResult::Unreachable => OwnServerProbe::Refused,
                }
            });
            match decide_wsl_startup(own_port, own_probe) {
                WslStartupAction::Reuse(port) => {
                    health_target.1 = port;
                    already_running = true;
                    self.logger.log(&format!(
                        "reusing running server at {}",
                        logging::redact_url(&format!("http://{connect_host}:{port}/"))
                    ));
                }
                WslStartupAction::WaitUnresponsive(port) => {
                    return Err(BackendError::new(format!(
                        "OpenSciDesk is already running on port {port} but is busy or not responding yet. Wait for running work to finish, or restart WSL from the menu."
                    )));
                }
                WslStartupAction::StopAndSpawn(port) => {
                    self.logger.log(&format!(
                        "stopping unhealthy or outdated OpenSciDesk server on port {port}"
                    ));
                    let stop_out = self.stop_cli(&state, &bundle, Duration::from_secs(35))?;
                    if !stop_out.success() {
                        return Err(BackendError::new(format!(
                            "Could not stop the existing OpenSciDesk server on port {port}: {}",
                            tail(&wsl_text(&stop_out), 10)
                        )));
                    }
                    let _ = config::wait_port_free_on(&bind_host, port, Duration::from_secs(2));
                }
                WslStartupAction::SpawnNew => {}
            }
            let serve_log_path = self.config.logs_dir().join("wsl-serve.log");
            let mut serve_log_offset = std::fs::metadata(&serve_log_path).map(|m| m.len()).unwrap_or(0);
            if !already_running {
                if let Some(mut old) = config::lock_unpoisoned(&self.serve_child).take() {
                    let _ = old.terminate(Duration::from_secs(12));
                    let _ = config::wait_port_free_on(&bind_host, preferred, Duration::from_secs(2));
                }
                let port = config::allocate_port(&bind_host, preferred);
                state.env.port = port;
                state.port = port;
                health_target.1 = port;
                *config::lock_unpoisoned(&self.state) = Some(state.clone());
                serve_log_offset = self.spawn_serve(&state, &bind_host, port)?;
            }

            progress(Progress::Status("Waiting for OpenSciDesk to respond…".into(), 82));
            let mut start = Instant::now();
            let mut deadline = ProgressDeadline::new(HEALTH_DEADLINE, HEALTH_HARD_DEADLINE);
            let mut slow_notice = false;
            let mut tried_nat_fallback = false;
            let mut healthy = false;
            let mut recovering_notice = false;
            let active_expected = if already_running {
                &reuse_expected
            } else {
                &spawn_expected
            };
            loop {
                if self.shutting_down.load(Ordering::SeqCst) {
                    return Err(BackendError::new("OpenSciDesk is shutting down."));
                }
                if !healthy {
                    if let HealthProbeResult::Healthy(ident) =
                        health::classify_identity(&health_target.0, health_target.1, active_expected)
                    {
                        *config::lock_unpoisoned(&self.boot_id) = ident.boot_id;
                        healthy = true;
                    }
                }
                if healthy {
                    match health::probe_ready(&health_target.0, health_target.1) {
                        ReadyState::Ready => break,
                        ReadyState::Recovering => {
                            if !recovering_notice {
                                recovering_notice = true;
                                progress(
                                    Progress::Status("Recovering previous workspace…".into(), 90),
                                );
                            }
                        }
                        ReadyState::Unreachable => {}
                    }
                }
                if let Some(child) = config::lock_unpoisoned(&self.serve_child).as_mut() {
                    if let Ok(Some(exit)) = child.try_wait() {
                        let is_free = std::net::TcpListener::bind((
                            config::client_host_for(&bind_host).as_str(),
                            health_target.1,
                        ))
                        .is_ok();
                        let detail = match launch::classify_exit(
                            exit.code(),
                            &serve_log_path,
                            serve_log_offset,
                            is_free,
                        ) {
                            StartupExit::LockHeld => {
                                "Another OpenSciDesk instance is using this data folder inside WSL."
                                    .to_string()
                            }
                            StartupExit::PortTaken => format!(
                                "Port {} is already in use.",
                                health_target.1
                            ),
                            StartupExit::Crashed(tail) => format!(
                                "The OpenSciDesk server exited early ({exit}):\n{tail}"
                            ),
                        };
                        return Err(BackendError::new(detail));
                    }
                }
                if !already_running
                    && !tried_nat_fallback
                    && bind_host == "127.0.0.1"
                    && start.elapsed() >= Duration::from_secs(8)
                {
                    tried_nat_fallback = true;
                    let port_text = health_target.1.to_string();
                    let listening = self
                        .bootstrap(&state, false, &["probe-local", &port_text], Duration::from_secs(5))
                        .map(|out| out.success())
                        .unwrap_or(false);
                    if listening {
                        if let Some(ip) = self.wsl_ipv4() {
                            self.logger.log(&format!(
                                "WSL localhost forwarding appears broken on port {}; switching to NAT IP {ip}",
                                health_target.1
                            ));
                            progress(Progress::Log(format!(
                                "localhost forwarding unavailable; retrying via {ip}"
                            )));
                            let _ = self.stop_cli(&state, &bundle, Duration::from_secs(12));
                            if let Some(mut old) = config::lock_unpoisoned(&self.serve_child).take() {
                                let _ = old.terminate(Duration::from_millis(500));
                            }
                            let _ = config::wait_port_free_on(
                                &bind_host,
                                health_target.1,
                                Duration::from_secs(2),
                            );
                            // Bind resolved WSL IPv4 directly (never 0.0.0.0).
                            bind_host = ip.clone();
                            state.env.host = bind_host.clone();
                            state.connect_host = ip.clone();
                            state.force_host_rewrite = true;
                            nat_ip = Some(ip.clone());
                            health_target.0 = ip;
                            *config::lock_unpoisoned(&self.state) = Some(state.clone());
                            serve_log_offset = self.spawn_serve(&state, &bind_host, health_target.1)?;
                            start = Instant::now();
                            deadline = ProgressDeadline::new(HEALTH_DEADLINE, HEALTH_HARD_DEADLINE);
                            continue;
                        }
                    }
                }
                if !slow_notice && start.elapsed() >= Duration::from_secs(10) {
                    slow_notice = true;
                    progress(Progress::Status("First launch can take a minute…".into(), 85));
                }
                let log_size = std::fs::metadata(&serve_log_path)
                    .map(|m| m.len())
                    .unwrap_or(0);
                if deadline.expired(Instant::now(), log_size) {
                    return Err(BackendError::new(format!(
                        "OpenSciDesk did not answer on {}:{} within {} seconds.",
                        health_target.0,
                        health_target.1,
                        HEALTH_DEADLINE.as_secs()
                    )));
                }
                std::thread::sleep(health::poll_interval(start.elapsed()));
            }
            config::save_last_port(&self.config.data_dir, health_target.1);

            state.connect_host = health_target.0.clone();
            state.port = health_target.1;
            state.force_host_rewrite = nat_ip.is_some();
            let url = self.resolve_launch_url(
                &state,
                &bundle,
                &health_target.0,
                health_target.1,
                nat_ip.is_some(),
            )?;
            *config::lock_unpoisoned(&self.state) = Some(state);
            progress(Progress::Status("Opening OpenSciDesk…".into(), 100));
            self.logger.log(&format!("backend ready at {}", url.base()));
            Ok(url)
        }

        fn spawn_serve(&self, state: &RunState, bind_host: &str, port: u16) -> Result<u64, BackendError> {
            let port_text = port.to_string();
            let mut args: Vec<String> = ["serve", &self.facts.bundle_dir, bind_host, &port_text]
                .iter()
                .map(|s| s.to_string())
                .collect();
            if !matches!(bind_host, "127.0.0.1" | "::1" | "localhost") {
                args.push("--allow-non-loopback".to_string());
            }
            let existing_wslenv = std::env::var("WSLENV").ok();
            let inv = build_bootstrap_invocation(
                &self.distro,
                self.user.as_deref(),
                &state.bootstrap_linux,
                &state.env,
                &args,
                existing_wslenv.as_deref(),
            );
            let log_path = self.config.logs_dir().join("wsl-serve.log");
            let _ = std::fs::create_dir_all(self.config.logs_dir());
            let _ = logging::rotate_if_larger(&log_path, logging::MAX_LOG_BYTES);
            let log_offset = std::fs::metadata(&log_path).map(|m| m.len()).unwrap_or(0);
            let (stdout, stderr) = match std::fs::OpenOptions::new().create(true).append(true).open(&log_path) {
                Ok(file) => match file.try_clone() {
                    Ok(clone) => (Stdio::from(file), Stdio::from(clone)),
                    Err(_) => (Stdio::from(file), Stdio::null()),
                },
                Err(_) => (Stdio::null(), Stdio::null()),
            };
            let mut previous = {
                let mut guard = config::lock_unpoisoned(&self.serve_child);
                if self.shutting_down.load(Ordering::SeqCst) {
                    return Err(BackendError::new("OpenSciDesk is shutting down."));
                }
                guard.take()
            };
            if let Some(mut old) = previous.take() {
                let _ = old.terminate(Duration::from_millis(500));
            }
            let mut cmd = hidden_command(wsl_exe());
            cmd.env("WSL_UTF8", "1");
            for (k, v) in &inv.child_env {
                cmd.env(k, v);
            }
            if !inv.wslenv.is_empty() {
                cmd.env("WSLENV", &inv.wslenv);
            }
            cmd.args(&inv.args).stdout(stdout).stderr(stderr);
            let child = spawn_managed(&mut cmd)
                .map_err(|e| BackendError::new(format!("cannot start the server: {e}")))?;
            self.logger.log(&format!("spawned serve on {bind_host}:{port} (pid {})", child.id()));
            let mut guard = config::lock_unpoisoned(&self.serve_child);
            if self.shutting_down.load(Ordering::SeqCst) {
                let mut child = child;
                let _ = child.terminate(Duration::from_millis(200));
                return Err(BackendError::new("OpenSciDesk is shutting down."));
            }
            *guard = Some(child);
            Ok(log_offset)
        }

        /// Stop the server (`cli <bundle> stop`, <=5 s) and reap the serve child.
        pub fn stop_server(&self) {
            self.shutting_down.store(true, Ordering::SeqCst);
            let mut child = config::lock_unpoisoned(&self.serve_child).take();
            if let Some(child) = child.as_mut() {
                child.close_lifeline();
            }
            let state = config::lock_unpoisoned(&self.state).clone();
            if let Some(state) = state {
                let _ = self.stop_cli(&state, &self.facts.bundle_dir, Duration::from_secs(12));
            }
            if let Some(mut child) = child.take() {
                if child.wait_timeout(Duration::from_secs(3)).is_none() {
                    let _ = child.kill();
                    let _ = child.wait();
                }
            }
        }

        /// Recovery action: drop tracked state and terminate only the
        /// dedicated OpenSciDesk WSL distro so Docker Desktop or other user
        /// distros keep running undisturbed.
        pub fn restart_wsl(&self) -> Result<(), String> {
            if let Some(mut child) = config::lock_unpoisoned(&self.serve_child).take() {
                let _ = child.terminate(Duration::from_millis(500));
            }
            *config::lock_unpoisoned(&self.state) = None;
            let out = run_wsl(["--terminate", DEDICATED_DISTRO], Duration::from_secs(10))?;
            if out.success() {
                Ok(())
            } else {
                Err(format!(
                    "wsl --terminate {DEDICATED_DISTRO} failed (code {:?}): {}",
                    out.code,
                    tail(&wsl_text(&out), 10)
                ))
            }
        }
    }

    /// Run `wsl.exe --install --no-distribution` elevated (UAC) and wait.
    pub fn enable_wsl2_elevated() -> Result<WslEnableOutcome, String> {
        use windows_sys::Win32::Foundation::{CloseHandle, GetLastError, WAIT_OBJECT_0};
        use windows_sys::Win32::System::Threading::{GetExitCodeProcess, WaitForSingleObject, INFINITE};
        use windows_sys::Win32::UI::Shell::{ShellExecuteExW, SEE_MASK_NOCLOSEPROCESS, SHELLEXECUTEINFOW};
        use windows_sys::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;

        let verb = wide("runas");
        let file = wide(&wsl_exe().to_string_lossy());
        let params = wide("--install --no-distribution");
        unsafe {
            let mut info: SHELLEXECUTEINFOW = std::mem::zeroed();
            info.cbSize = std::mem::size_of::<SHELLEXECUTEINFOW>() as u32;
            info.fMask = SEE_MASK_NOCLOSEPROCESS;
            info.lpVerb = verb.as_ptr();
            info.lpFile = file.as_ptr();
            info.lpParameters = params.as_ptr();
            info.nShow = SW_SHOWNORMAL;
            if ShellExecuteExW(&mut info) == 0 {
                let code = GetLastError();
                return Err(if code == 1223 {
                    "The administrator prompt was cancelled.".to_string()
                } else {
                    format!("Could not start the WSL installer (error {code}).")
                });
            }
            if info.hProcess.is_null() {
                return Err("The WSL installer did not return a process handle.".into());
            }
            let wait = WaitForSingleObject(info.hProcess, INFINITE);
            let mut exit_code = 0u32;
            let got = GetExitCodeProcess(info.hProcess, &mut exit_code);
            CloseHandle(info.hProcess);
            if wait != WAIT_OBJECT_0 || got == 0 {
                return Err("Waiting for the WSL installer failed.".into());
            }
            match exit_code {
                0 => Ok(WslEnableOutcome::Success),
                ERROR_SUCCESS_REBOOT_REQUIRED => Ok(WslEnableOutcome::RebootRequired),
                code => Err(format!("The WSL installer failed with exit code {code} (0x{code:08X}).")),
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn utf16le(text: &str, bom: bool) -> Vec<u8> {
        let mut out = if bom { vec![0xFF, 0xFE] } else { Vec::new() };
        for unit in text.encode_utf16() {
            out.extend_from_slice(&unit.to_le_bytes());
        }
        out
    }

    const LIST: &str = "  NAME                   STATE           VERSION\r\n\
* Ubuntu-22.04           Running         2\r\n\
  docker-desktop         Stopped         2\r\n\
  docker-desktop-data    Stopped         2\r\n\
  OpenSciDesk            Stopped         2\r\n\
  Legacy                 Stopped         1\r\n";

    #[test]
    fn parses_prepare_launch_running_pid_marker() {
        assert!(!parse_prepare_launch_has_running_daemon(
            "preflight-ok WSL2 bubblewrap-0.9.0\nalready-installed /x\nrunning-pid=none\n"
        ));
        assert!(parse_prepare_launch_has_running_daemon(
            "preflight-ok WSL2 bubblewrap-0.9.0\nrunning-pid=12345\n"
        ));
        assert!(parse_prepare_launch_has_running_daemon(
            "no marker present\n"
        ));
    }

    #[test]
    fn cleans_utf16_with_and_without_bom_and_utf8() {
        let expected = "  NAME  STATE\nUbuntu 2\n";
        let raw = "  NAME  STATE\r\nUbuntu 2\r\n";
        assert_eq!(clean_wsl_output(&utf16le(raw, true)), expected);
        assert_eq!(clean_wsl_output(&utf16le(raw, false)), expected);
        assert_eq!(clean_wsl_output(raw.as_bytes()), expected);
        assert_eq!(clean_wsl_output(b"\xEF\xBB\xBFhi\0\r\n"), "hi\n");
        assert_eq!(clean_wsl_output(&utf16le("版本 2\n", true)), "版本 2\n");
        assert_eq!(clean_wsl_output(b""), "");
        assert_eq!(clean_wsl_output("中文输出".as_bytes()), "中文输出");
    }

    #[test]
    fn parses_distros_and_filters_helpers() {
        let distros = parse_distros(&clean_wsl_output(&utf16le(LIST, true)));
        let names: Vec<&str> = distros.iter().map(|d| d.name.as_str()).collect();
        assert_eq!(names, ["Ubuntu-22.04", "OpenSciDesk", "Legacy"]);
        assert!(distros[0].is_default);
        assert_eq!(distros[0].state, "Running");
        assert_eq!(distros[0].version, 2);
        assert!(!distros[1].is_default);
        assert_eq!(distros[2].version, 1);
    }

    #[test]
    fn parses_single_space_and_localized_headers() {
        let text = "NAME STATUS VERSION\n* Debian Running 2\nrancher-desktop Stopped 2\npodman-machine-default Running 2\n";
        let distros = parse_distros(text);
        assert_eq!(distros.len(), 1);
        assert_eq!(distros[0].name, "Debian");
        assert!(distros[0].is_default);
        assert!(parse_distros("  名称  状态  版本\n").is_empty());
    }

    #[test]
    fn classifies_probe_states() {
        let distros = parse_distros(LIST);
        assert_eq!(
            classify_probe(true, "Default Version: 2", true, LIST, &distros, "OpenSciDesk"),
            WslProbeKind::Ready
        );
        assert_eq!(
            classify_probe(true, "", true, LIST, &distros, "openscidesk"),
            WslProbeKind::Ready
        );
        assert_eq!(
            classify_probe(true, "", true, LIST, &distros, "Legacy"),
            WslProbeKind::Wsl1Only
        );
        assert_eq!(
            classify_probe(true, "", true, LIST, &distros, "Missing"),
            WslProbeKind::NeedsRootfsImport
        );
        assert_eq!(
            classify_probe(
                true,
                "Default Version: 2",
                false,
                "Windows Subsystem for Linux has no installed distributions.\nUse 'wsl.exe --install' to install.",
                &[],
                "OpenSciDesk"
            ),
            WslProbeKind::NeedsRootfsImport
        );
        assert_eq!(
            classify_probe(false, "", false, "", &[], "OpenSciDesk"),
            WslProbeKind::WslMissingOrDisabled
        );
        assert_eq!(
            classify_probe(
                true,
                "The Windows Subsystem for Linux is not installed. You can install by running 'wsl.exe --install'.",
                false,
                "",
                &[],
                "OpenSciDesk"
            ),
            WslProbeKind::WslMissingOrDisabled
        );
        assert_eq!(
            classify_probe(
                true,
                "WSL2 is not supported with your current machine configuration. Please enable the \"Virtual Machine Platform\" optional component.",
                false,
                "",
                &[],
                "OpenSciDesk"
            ),
            WslProbeKind::VirtualizationDisabled
        );
        assert_eq!(
            classify_probe(
                true,
                "Default Version: 2\nWSL1 is not supported with your current machine configuration.",
                true,
                LIST,
                &distros,
                "OpenSciDesk"
            ),
            WslProbeKind::Ready
        );
        assert_eq!(
            classify_probe(true, "garbage", false, "garbage", &[], "OpenSciDesk"),
            WslProbeKind::Error
        );
        // Localized Windows: `wsl --status` succeeds even when `wsl --list` fails in non-English text.
        assert_eq!(
            classify_probe_with_status(
                true,
                true,
                "默认版本: 2",
                false,
                "适用于 Linux 的 Windows 子系统没有已安装的分发版。",
                &[],
                "OpenSciDesk"
            ),
            WslProbeKind::NeedsRootfsImport
        );
        assert!(WslProbeKind::WslMissingOrDisabled.offers_enable());
        assert!(!WslProbeKind::Ready.offers_enable());
        assert_eq!(serde_json::to_string(&WslProbeKind::Wsl1Only).unwrap(), "\"wsl1_only\"");
    }

    #[test]
    fn registry_distro_flags_and_startup_decision_table() {
        let wsl2 = distro_from_registry_values("OpenSciDesk", 0x0F, true).unwrap();
        assert_eq!(wsl2.version, 2);
        assert!(wsl2.is_default);
        let wsl1 = distro_from_registry_values("Legacy", 0x07, false).unwrap();
        assert_eq!(wsl1.version, 1);
        assert!(distro_from_registry_values("docker-desktop", 0x0F, false).is_none());
        assert!(distro_from_registry_values("  ", 0x0F, false).is_none());

        assert_eq!(decide_wsl_startup(None, None), WslStartupAction::SpawnNew);
        assert_eq!(
            decide_wsl_startup(Some(8765), Some(OwnServerProbe::Healthy)),
            WslStartupAction::Reuse(8765)
        );
        assert_eq!(
            decide_wsl_startup(Some(8765), Some(OwnServerProbe::TimedOut)),
            WslStartupAction::WaitUnresponsive(8765)
        );
        assert_eq!(
            decide_wsl_startup(Some(8765), Some(OwnServerProbe::VersionMismatch)),
            WslStartupAction::StopAndSpawn(8765)
        );
        assert_eq!(
            decide_wsl_startup(Some(8765), Some(OwnServerProbe::Foreign)),
            WslStartupAction::StopAndSpawn(8765)
        );
        assert_eq!(
            decide_wsl_startup(Some(8765), Some(OwnServerProbe::Refused)),
            WslStartupAction::StopAndSpawn(8765)
        );
    }

    #[test]
    fn wslconfig_localhost_forwarding() {
        assert!(is_localhost_forwarding_disabled("[wsl2]\nlocalhostForwarding=false\n"));
        assert!(is_localhost_forwarding_disabled(
            "\u{feff}[WSL2]\r\nmemory=8GB\r\nLocalhostForwarding = off # NAT only\r\n"
        ));
        assert!(is_localhost_forwarding_disabled("[wsl2]\nlocalhostForwarding=\"0\"\n"));
        assert!(!is_localhost_forwarding_disabled("[wsl2]\nlocalhostForwarding=true\n"));
        assert!(!is_localhost_forwarding_disabled(
            "[wsl2]\nlocalhostForwarding=false\nnetworkingMode=mirrored\n"
        ));
        assert!(!is_localhost_forwarding_disabled(
            "[experimental]\nlocalhostForwarding=false\n"
        ));
        assert!(!is_localhost_forwarding_disabled("# [wsl2]\n;localhostForwarding=false\n"));
        assert!(!is_localhost_forwarding_disabled(""));
        assert!(is_localhost_forwarding_disabled(
            "[wsl2]\nnetworkingMode=NAT\nlocalhostForwarding=no\n"
        ));
        assert!(is_localhost_forwarding_disabled(
            "[wsl2] # comment\nlocalhostForwarding=false\n"
        ));
    }

    #[test]
    fn extracts_ipv4() {
        assert_eq!(
            extract_first_non_loopback_ipv4("127.0.0.1 172.24.10.3 10.0.0.2 \n").as_deref(),
            Some("172.24.10.3")
        );
        let ip_addr = "1: lo: <LOOPBACK>\n    inet 127.0.0.1/8 scope host lo\n2: eth0:\n    inet 172.20.1.5/20 brd 172.20.15.255 scope global eth0\n";
        assert_eq!(extract_first_non_loopback_ipv4(ip_addr).as_deref(), Some("172.20.1.5"));
        assert_eq!(extract_first_non_loopback_ipv4("127.0.0.53 169.254.1.1 fe80::1"), None);
        assert_eq!(extract_first_non_loopback_ipv4(""), None);
    }

    #[test]
    fn win_to_wsl_path_cases() {
        assert_eq!(
            win_to_wsl_path(r"C:\a b\x.csv").as_deref(),
            Some("/mnt/c/a b/x.csv")
        );
        assert_eq!(
            win_to_wsl_path(r"D:/data/file.txt").as_deref(),
            Some("/mnt/d/data/file.txt")
        );
        assert_eq!(
            win_to_wsl_path(r"\\wsl.localhost\Distro\home\u").as_deref(),
            Some("/home/u")
        );
        assert_eq!(
            win_to_wsl_path(r"\\wsl$\OpenSciDesk\home\u\x").as_deref(),
            Some("/home/u/x")
        );
        assert_eq!(win_to_wsl_path(r"\\server\share\file"), None);
        assert_eq!(win_to_wsl_path("relative/path"), None);
        assert_eq!(win_to_wsl_path(""), None);
    }

    #[test]
    fn env_names_and_no_proxy() {
        assert!(is_valid_env_name("HTTP_PROXY"));
        assert!(is_valid_env_name("_x1"));
        assert!(!is_valid_env_name("1X"));
        assert!(!is_valid_env_name("A-B"));
        assert!(!is_valid_env_name(""));
        assert_eq!(
            parse_passthrough_names("HTTP_PROXY, https_proxy;BAD-NAME  HTTP_PROXY"),
            ["HTTP_PROXY", "https_proxy"]
        );
        assert_eq!(merge_no_proxy(None), "127.0.0.1,localhost,::1");
        assert_eq!(
            merge_no_proxy(Some("LOCALHOST, corp.local,,10.0.0.0/8")),
            "127.0.0.1,localhost,::1,corp.local,10.0.0.0/8"
        );
    }

    #[test]
    fn bootstrap_args_forward_secrets_via_wslenv_not_cmdline() {
        let env = BootstrapEnv {
            host: "127.0.0.1".into(),
            port: 8761,
            slim_runtime: "1".into(),
            wsl_data_dir: Some("/home/u/.openscidesk".into()),
            no_proxy: merge_no_proxy(None),
            launch_nonce: Some("nonce-1".into()),
            extra_env: vec![
                ("HTTPS_PROXY".into(), "http://user:pass@proxy:3128".into()),
                ("OPENAI4S_PORT".into(), "1".into()),
                ("bad-name".into(), "x".into()),
            ],
        };
        let inv = build_bootstrap_invocation(
            "OpenSciDesk",
            Some("root"),
            "/mnt/c/App/wsl/bootstrap.sh",
            &env,
            &["preflight".to_string(), "x86_64".to_string()],
            Some("EXISTING/u:https_proxy"),
        );
        assert_eq!(
            inv.args,
            [
                "-d",
                "OpenSciDesk",
                "-u",
                "root",
                "--exec",
                "env",
                "OPENSCIDESK_HOST=127.0.0.1",
                "OPENSCIDESK_PORT=8761",
                "OPENSCIDESK_SLIM_RUNTIME=1",
                "OPENSCIDESK_LAUNCH_NONCE=nonce-1",
                "OPENSCIDESK_DATA_DIR=/home/u/.openscidesk",
                "NO_PROXY=127.0.0.1,localhost,::1",
                "no_proxy=127.0.0.1,localhost,::1",
                "sh",
                "/mnt/c/App/wsl/bootstrap.sh",
                "preflight",
                "x86_64",
            ]
        );
        assert!(!inv.args.iter().any(|a| a.contains("user:pass")));
        assert_eq!(
            inv.child_env,
            vec![("HTTPS_PROXY".into(), "http://user:pass@proxy:3128".into())]
        );
        assert_eq!(inv.wslenv, "EXISTING/u:https_proxy");
        assert_eq!(
            merge_wslenv(Some("FOO/u"), &["HTTPS_PROXY".into(), "NVIDIA_API_KEY".into(), "foo".into()]),
            "FOO/u:HTTPS_PROXY:NVIDIA_API_KEY"
        );
    }

    #[test]
    fn bootstrap_args_minimal() {
        let env = BootstrapEnv {
            host: "0.0.0.0".into(),
            port: 8760,
            slim_runtime: "0".into(),
            wsl_data_dir: None,
            no_proxy: "127.0.0.1".into(),
            launch_nonce: None,
            extra_env: Vec::new(),
        };
        let args = build_bootstrap_args("D", None, "/b.sh", &env, &[]);
        assert_eq!(&args[..3], ["-d", "D", "--exec"]);
        assert!(args.contains(&"OPENSCIDESK_SLIM_RUNTIME=0".to_string()));
        assert!(!args.iter().any(|a| a.starts_with("OPENSCIDESK_DATA_DIR")));
        assert!(!args.iter().any(|a| a.starts_with("OPENAI4S_")));
        assert_eq!(args.last().unwrap(), "/b.sh");
    }

    #[test]
    fn collects_optional_wsl_env_without_duplicates() {
        use std::collections::HashMap;
        let map: HashMap<&str, &str> = [
            ("OPENSCIDESK_WSL_PYPI_INDEX", "https://example.org/simple"),
            ("OPENSCIDESK_WSL_CONDA_MIRROR", "https://example.org/conda"),
            ("OPENSCIDESK_WSL_FAKE_IP_DNS", "off"),
            ("OPENSCIDESK_WSL_PROXY", "http://127.0.0.1:7890"),
            ("OPENSCIDESK_WSL_PASSTHROUGH", "HTTPS_PROXY, CUSTOM_VAR"),
            ("HTTPS_PROXY", "http://127.0.0.1:9999"),
            ("CUSTOM_VAR", "val123"),
        ]
        .into_iter()
        .collect();
        let got = collect_extra_wsl_env_with(|k| map.get(k).map(|v| v.to_string()));
        assert!(got.contains(&("OPENAI4S_PYPI_INDEX_URL".into(), "https://example.org/simple".into())));
        assert!(got.contains(&("PIP_INDEX_URL".into(), "https://example.org/simple".into())));
        assert!(got.contains(&("UV_DEFAULT_INDEX".into(), "https://example.org/simple".into())));
        assert!(got.contains(&("OPENAI4S_CONDA_MIRROR".into(), "https://example.org/conda".into())));
        assert!(got.contains(&("OPENAI4S_FAKE_IP_DNS_MODE".into(), "off".into())));
        assert!(got.contains(&("HTTP_PROXY".into(), "http://127.0.0.1:7890".into())));
        assert!(got.contains(&("HTTPS_PROXY".into(), "http://127.0.0.1:9999".into())));
        assert_eq!(
            got.iter().filter(|(k, _)| k == "HTTPS_PROXY").count(),
            1,
            "duplicate HTTPS_PROXY keys emitted: {got:?}"
        );
        assert!(got.contains(&("CUSTOM_VAR".into(), "val123".into())));

        let off_map: HashMap<&str, &str> = [("OPENSCIDESK_WSL_PYPI_INDEX", "OFF")]
            .into_iter()
            .collect();
        let off_got = collect_extra_wsl_env_with(|k| off_map.get(k).map(|v| v.to_string()));
        assert_eq!(
            off_got,
            vec![("OPENAI4S_PYPI_INDEX_URL".into(), "off".into())]
        );
    }
}
