//! Small process helpers: bounded command execution with captured output and
//! graceful child termination. Pure std, shared by every platform.

use std::io::{self, Read};
use std::process::{Child, ChildStdin, Command, ExitStatus, Stdio};
#[cfg(all(test, unix))]
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc;
use std::thread;
use std::time::Duration;
#[cfg(not(target_os = "windows"))]
use std::time::Instant;

/// Windows `CREATE_NO_WINDOW` process creation flag.
#[cfg(target_os = "windows")]
pub const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// Captured result of a bounded command run.
#[derive(Debug, Clone, Default)]
pub struct CmdOutput {
    /// Exit code, `None` when killed by a signal or after a timeout.
    pub code: Option<i32>,
    pub stdout: Vec<u8>,
    #[cfg_attr(not(any(target_os = "windows", test)), allow(dead_code))]
    pub stderr: Vec<u8>,
    pub timed_out: bool,
}

impl CmdOutput {
    pub fn success(&self) -> bool {
        !self.timed_out && self.code == Some(0)
    }

    #[cfg_attr(target_os = "windows", allow(dead_code))]
    pub fn stdout_lossy(&self) -> String {
        String::from_utf8_lossy(&self.stdout).trim().to_string()
    }

    #[cfg(all(test, unix))]
    pub fn stderr_lossy(&self) -> String {
        String::from_utf8_lossy(&self.stderr).trim().to_string()
    }
}

/// Build a command that never flashes a console window on Windows.
#[cfg(target_os = "windows")]
pub fn hidden_command(program: impl AsRef<std::ffi::OsStr>) -> Command {
    #[allow(unused_mut)]
    let mut cmd = Command::new(program);
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    cmd
}

const MAX_CAPTURED_BYTES: usize = 2 * 1024 * 1024;

fn spawn_reader<R: Read + Send + 'static>(mut reader: R) -> mpsc::Receiver<Vec<u8>> {
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let mut out = Vec::new();
        let mut chunk = [0u8; 8192];
        loop {
            match reader.read(&mut chunk) {
                Ok(0) | Err(_) => break,
                Ok(n) => {
                    if out.len() < MAX_CAPTURED_BYTES {
                        let take = n.min(MAX_CAPTURED_BYTES - out.len());
                        out.extend_from_slice(&chunk[..take]);
                    }
                }
            }
        }
        let _ = tx.send(out);
    });
    rx
}

/// Run `cmd` with captured stdout/stderr, killing its process tree after `timeout`.
pub fn run_with_timeout(cmd: &mut Command, timeout: Duration) -> io::Result<CmdOutput> {
    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
    let mut child = cmd.spawn()?;
    #[cfg(unix)]
    let pgid = child.id() as i32;
    #[cfg(target_os = "windows")]
    let _job = crate::win_util::JobHandle::new_kill_on_close().and_then(|job| {
        job.assign_child(&child).ok()?;
        Some(job)
    });
    let out_rx = child.stdout.take().map(spawn_reader);
    let err_rx = child.stderr.take().map(spawn_reader);

    let (status, timed_out) = match wait_timeout(&mut child, timeout) {
        Some(status) => (Some(status), false),
        None => {
            #[cfg(unix)]
            {
                let _ = killpg_signal(pgid, libc::SIGKILL);
            }
            let _ = child.kill();
            let _ = child.wait();
            (None, true)
        }
    };

    // Grandchildren may keep the pipes open; never block forever on them.
    let collect = |rx: Option<mpsc::Receiver<Vec<u8>>>| {
        rx.and_then(|rx| rx.recv_timeout(Duration::from_secs(2)).ok())
            .unwrap_or_default()
    };
    Ok(CmdOutput {
        code: status.and_then(|s| s.code()),
        stdout: collect(out_rx),
        stderr: collect(err_rx),
        timed_out,
    })
}

/// Wait for `child` up to `timeout`, returning its status if it exited.
/// Uses `WaitForSingleObject` on Windows (zero polling) and exponential
/// backoff (`1ms -> 25ms`) on Unix.
pub fn wait_timeout(child: &mut Child, timeout: Duration) -> Option<ExitStatus> {
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::io::AsRawHandle;
        use windows_sys::Win32::System::Threading::WaitForSingleObject;
        let ms = timeout.as_millis().min(u32::MAX as u128 - 1) as u32;
        let _ = unsafe { WaitForSingleObject(child.as_raw_handle() as _, ms) };
        child.try_wait().ok().flatten()
    }
    #[cfg(not(target_os = "windows"))]
    {
        let deadline = Instant::now() + timeout;
        let mut sleep = Duration::from_millis(1);
        loop {
            match child.try_wait() {
                Ok(Some(status)) => return Some(status),
                Ok(None) => {
                    let now = Instant::now();
                    if now >= deadline {
                        return None;
                    }
                    thread::sleep(sleep.min(deadline.saturating_duration_since(now)));
                    sleep = (sleep * 2).min(Duration::from_millis(25));
                }
                Err(_) => return None,
            }
        }
    }
}

/// A spawned child with a lifeline stdin pipe and (on Windows) a kill-on-close
/// job object, so the server cannot outlive the launcher.
pub struct ManagedChild {
    pub child: Child,
    lifeline: Option<ChildStdin>,
    #[cfg(unix)]
    pgid: Option<i32>,
    #[cfg(target_os = "windows")]
    _job: Option<crate::win_util::JobHandle>,
}

impl ManagedChild {
    pub fn id(&self) -> u32 {
        self.child.id()
    }

    pub fn try_wait(&mut self) -> io::Result<Option<ExitStatus>> {
        self.child.try_wait()
    }

    /// Close the write end of the child's stdin lifeline (EOF).
    pub fn close_lifeline(&mut self) {
        self.lifeline.take();
    }

    #[cfg(any(unix, target_os = "windows"))]
    #[allow(dead_code)]
    pub fn kill(&mut self) -> io::Result<()> {
        self.child.kill()
    }

    #[cfg(target_os = "windows")]
    #[allow(dead_code)]
    pub fn wait(&mut self) -> io::Result<ExitStatus> {
        self.child.wait()
    }

    #[cfg(any(target_os = "linux", target_os = "windows", test))]
    pub fn wait_timeout(&mut self, timeout: Duration) -> Option<ExitStatus> {
        wait_timeout(&mut self.child, timeout)
    }

    /// Close the lifeline, SIGTERM the process group, wait `grace`, then
    /// SIGKILL the saved process group (including survivors after the leader exits).
    pub fn terminate(&mut self, grace: Duration) -> Option<ExitStatus> {
        #[cfg(unix)]
        let saved_pgid = self.pgid.take();
        if let Ok(Some(status)) = self.child.try_wait() {
            #[cfg(unix)]
            if let Some(pgid) = saved_pgid {
                let _ = killpg_signal(pgid, libc::SIGKILL);
            }
            return Some(status);
        }
        self.close_lifeline();
        #[cfg(unix)]
        {
            let term_sent = match saved_pgid {
                Some(pgid) => killpg_signal(pgid, libc::SIGTERM),
                None => send_sigterm(self.child.id()),
            };
            if term_sent {
                if let Some(status) = wait_timeout(&mut self.child, grace) {
                    if let Some(pgid) = saved_pgid {
                        let _ = killpg_signal(pgid, libc::SIGKILL);
                    }
                    return Some(status);
                }
            }
        }
        #[cfg(not(unix))]
        {
            if let Some(status) = wait_timeout(&mut self.child, grace) {
                return Some(status);
            }
        }
        #[cfg(unix)]
        {
            match saved_pgid {
                Some(pgid) => {
                    let _ = killpg_signal(pgid, libc::SIGKILL);
                }
                None => {
                    let _ = send_sigkill(self.child.id());
                }
            }
        }
        let _ = self.child.kill();
        self.child.wait().ok()
    }
}

impl Drop for ManagedChild {
    fn drop(&mut self) {
        self.close_lifeline();
        if matches!(self.child.try_wait(), Ok(None)) {
            let _ = self.terminate(Duration::from_millis(200));
        }
    }
}

/// Spawn `cmd` with a lifeline stdin pipe. On Unix the child gets its own
/// process group; on Windows it is attached to a kill-on-close Job Object.
pub fn spawn_managed(cmd: &mut Command) -> io::Result<ManagedChild> {
    cmd.stdin(Stdio::piped());
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
    let mut child = cmd.spawn()?;
    let lifeline = child.stdin.take();
    #[cfg(unix)]
    let pgid = Some(child.id() as i32);
    #[cfg(target_os = "windows")]
    let job = crate::win_util::JobHandle::new_kill_on_close().and_then(|job| {
        job.assign_child(&child).ok()?;
        Some(job)
    });
    Ok(ManagedChild {
        child,
        lifeline,
        #[cfg(unix)]
        pgid,
        #[cfg(target_os = "windows")]
        _job: job,
    })
}

/// Guard for late spawns after shutdown has begun.
#[cfg(all(test, unix))]
pub fn spawn_if_running<T>(shutting_down: &AtomicBool, spawn: impl FnOnce() -> T) -> Option<T> {
    if shutting_down.load(Ordering::SeqCst) {
        None
    } else {
        Some(spawn())
    }
}

#[cfg(unix)]
fn killpg_signal(pgid: i32, signal: i32) -> bool {
    if pgid <= 0 {
        return false;
    }
    unsafe { libc::kill(-pgid, signal) == 0 }
}

#[cfg(unix)]
fn signal_pid_or_group(pid: u32, signal: i32) -> bool {
    let pid = pid as i32;
    if pid <= 0 {
        return false;
    }
    unsafe {
        let pgid = libc::getpgid(pid);
        if pgid > 0 && pgid == pid {
            libc::kill(-pgid, signal) == 0
        } else {
            libc::kill(pid, signal) == 0
        }
    }
}

/// Send SIGTERM to a process (or its process group when it leads one).
#[cfg(unix)]
pub fn send_sigterm(pid: u32) -> bool {
    signal_pid_or_group(pid, libc::SIGTERM)
}

/// Send SIGKILL to a process (or its process group when it leads one).
#[cfg(unix)]
#[cfg_attr(not(test), allow(dead_code))]
pub fn send_sigkill(pid: u32) -> bool {
    signal_pid_or_group(pid, libc::SIGKILL)
}

/// Terminate a managed child: SIGTERM, wait `grace`, then SIGKILL (Unix);
/// immediate kill elsewhere. Returns the final exit status when known.
#[cfg(all(test, unix))]
pub fn terminate_child(child: &mut Child, grace: Duration) -> Option<ExitStatus> {
    if let Ok(Some(status)) = child.try_wait() {
        return Some(status);
    }
    #[cfg(unix)]
    {
        if send_sigterm(child.id()) {
            if let Some(status) = wait_timeout(child, grace) {
                return Some(status);
            }
        }
        let _ = send_sigkill(child.id());
    }
    #[cfg(not(unix))]
    let _ = grace;
    let _ = child.kill();
    child.wait().ok()
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;

    #[test]
    fn captures_output_and_exit_code() {
        let out = run_with_timeout(
            Command::new("sh").args(["-c", "echo hi; echo err >&2; exit 3"]),
            Duration::from_secs(10),
        )
        .unwrap();
        assert_eq!(out.code, Some(3));
        assert_eq!(out.stdout_lossy(), "hi");
        assert_eq!(out.stderr_lossy(), "err");
        assert!(!out.success());
        assert!(!out.timed_out);
    }

    #[test]
    fn kills_on_timeout() {
        let start = Instant::now();
        let out = run_with_timeout(
            Command::new("sh").args(["-c", "sleep 30"]),
            Duration::from_millis(300),
        )
        .unwrap();
        assert!(out.timed_out);
        assert!(!out.success());
        assert!(start.elapsed() < Duration::from_secs(10));
    }

    #[test]
    fn terminate_sends_sigterm_first() {
        let mut child = Command::new("sh")
            .args(["-c", "trap 'exit 7' TERM; while :; do sleep 0.05; done"])
            .spawn()
            .unwrap();
        thread::sleep(Duration::from_millis(200));
        let status = terminate_child(&mut child, Duration::from_secs(3)).unwrap();
        assert_eq!(status.code(), Some(7));
    }

    #[test]
    fn lifeline_eof_terminates_child() {
        let mut cmd = Command::new("sh");
        cmd.args(["-c", "cat >/dev/null; exit 9"]);
        let mut child = spawn_managed(&mut cmd).unwrap();
        child.close_lifeline();
        let status = child
            .wait_timeout(Duration::from_secs(2))
            .expect("child should exit on stdin EOF");
        assert_eq!(status.code(), Some(9));
    }

    #[test]
    fn terminate_group_kills_grandchildren() {
        use std::io::BufRead;
        use std::io::BufReader;
        let mut cmd = Command::new("sh");
        cmd.args(["-c", "sleep 30 & echo $!; wait"])
            .stdout(Stdio::piped());
        let mut child = spawn_managed(&mut cmd).unwrap();
        let stdout = child.child.stdout.take().unwrap();
        let mut reader = BufReader::new(stdout);
        let mut line = String::new();
        reader.read_line(&mut line).unwrap();
        let grandchild: i32 = line.trim().parse().unwrap();
        assert!(grandchild > 0);
        let _ = child.terminate(Duration::from_millis(500));
        let deadline = Instant::now() + Duration::from_secs(3);
        loop {
            let alive = unsafe { libc::kill(grandchild, 0) == 0 };
            if !alive {
                break;
            }
            if Instant::now() >= deadline {
                panic!("grandchild {grandchild} survived group termination");
            }
            thread::sleep(Duration::from_millis(50));
        }
    }

    #[test]
    fn terminate_kills_sigterm_ignoring_group_members_after_leader_exits() {
        use std::io::BufRead;
        use std::io::BufReader;
        let mut cmd = Command::new("sh");
        cmd.args([
            "-c",
            "sh -c 'trap \"\" TERM; sleep 30' & echo $!; trap 'exit 0' TERM; while :; do sleep 0.05; done",
        ])
        .stdout(Stdio::piped());
        let mut child = spawn_managed(&mut cmd).unwrap();
        let stdout = child.child.stdout.take().unwrap();
        let mut reader = BufReader::new(stdout);
        let mut line = String::new();
        reader.read_line(&mut line).unwrap();
        let grandchild: i32 = line.trim().parse().unwrap();
        assert!(grandchild > 0);
        let status = child.terminate(Duration::from_secs(2)).unwrap();
        assert_eq!(status.code(), Some(0));
        let deadline = Instant::now() + Duration::from_secs(3);
        while unsafe { libc::kill(grandchild, 0) == 0 } {
            if Instant::now() >= deadline {
                panic!("grandchild {grandchild} ignoring SIGTERM survived leader exit");
            }
            thread::sleep(Duration::from_millis(25));
        }
    }

    #[test]
    fn shutdown_flag_prevents_late_spawn() {
        let flag = AtomicBool::new(true);
        let called = AtomicBool::new(false);
        let result = spawn_if_running(&flag, || {
            called.store(true, Ordering::SeqCst);
            42
        });
        assert_eq!(result, None);
        assert!(!called.load(Ordering::SeqCst));
        let flag = AtomicBool::new(false);
        assert_eq!(spawn_if_running(&flag, || 7), Some(7));
    }

    #[test]
    fn run_with_timeout_kills_grandchildren_without_pipe_hang() {
        let start = Instant::now();
        let out = run_with_timeout(
            Command::new("sh").args(["-c", "sleep 30 & echo $!; wait"]),
            Duration::from_millis(200),
        )
        .unwrap();
        assert!(out.timed_out);
        assert!(start.elapsed() < Duration::from_secs(1), "took {:?}", start.elapsed());
        let grandchild: i32 = out.stdout_lossy().lines().next().unwrap().trim().parse().unwrap();
        let deadline = Instant::now() + Duration::from_secs(2);
        while unsafe { libc::kill(grandchild, 0) == 0 } {
            assert!(Instant::now() < deadline, "grandchild {grandchild} survived timeout");
            thread::sleep(Duration::from_millis(20));
        }
    }

    #[test]
    fn dropping_managed_child_terminates_and_reaps() {
        let mut cmd = Command::new("sh");
        cmd.args(["-c", "sleep 30"]);
        let child = spawn_managed(&mut cmd).unwrap();
        let pid = child.id() as i32;
        drop(child);
        let deadline = Instant::now() + Duration::from_secs(2);
        while unsafe { libc::kill(pid, 0) == 0 } {
            assert!(Instant::now() < deadline, "dropped child {pid} still alive");
            thread::sleep(Duration::from_millis(20));
        }
    }
}
