//! Single-instance guard and "wake the existing window" signalling.
//!
//! * Windows: named mutex `Local\OpenSciDesk-<key>` plus a named pipe
//!   `\\.\pipe\OpenSciDesk-<key>` that receives wake bytes.
//! * macOS: an advisory lock file plus a Unix domain socket under the data
//!   directory (`.openscidesk-wake.sock`).

#[cfg(any(target_os = "windows", test))]
use sha2::{Digest, Sha256};
#[cfg(any(target_os = "windows", test))]
use std::path::Path;

/// Byte a secondary launch sends to wake the primary instance.
pub const WAKE_BYTE: u8 = 1;
/// Reply sent when the primary accepted the wake and is showing its window.
pub const REPLY_SHOWN: u8 = b'S';
/// Reply sent when the primary is already shutting down so the secondary can take over.
pub const REPLY_QUITTING: u8 = b'Q';

/// Outcome of notifying an existing primary instance.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NotifyOutcome {
    Shown,
    Quitting,
    Failed,
}

/// Interpret the optional single-byte reply from a primary instance.
/// Missing/unknown reply keeps compatibility with older single-byte launchers.
pub fn parse_wake_reply(reply: Option<u8>) -> NotifyOutcome {
    match reply {
        Some(REPLY_QUITTING) => NotifyOutcome::Quitting,
        _ => NotifyOutcome::Shown,
    }
}

/// Normalize a root directory for instance-key hashing: strip verbatim
/// prefixes, unify separators, drop trailing separators and upper-case.
#[cfg(any(target_os = "windows", test))]
pub fn normalize_root(root_dir: &Path) -> String {
    let canonical = root_dir
        .canonicalize()
        .unwrap_or_else(|_| root_dir.to_path_buf());
    let stripped = crate::config::strip_verbatim_prefix(&canonical);
    let mut text = stripped.to_string_lossy().replace('/', "\\");
    while text.len() > 1 && text.ends_with('\\') {
        text.pop();
    }
    text.to_uppercase()
}

/// Testable variant of [`build_instance_key`] with an explicit user name.
#[cfg(any(target_os = "windows", test))]
pub fn build_instance_key_for_user(root_dir: &Path, user: Option<&str>) -> String {
    let mut material = normalize_root(root_dir);
    if let Some(user) = user.map(str::trim).filter(|u| !u.is_empty()) {
        material.push('|');
        material.push_str(&user.to_uppercase());
    }
    let digest = Sha256::digest(material.as_bytes());
    hex::encode_upper(digest)[..24].to_string()
}

/// Stable per-install, per-user key: first 24 upper-case hex chars of the
/// SHA-256 of the normalized root path (plus user name when known).
#[cfg(target_os = "windows")]
pub fn build_instance_key(root_dir: &Path) -> String {
    let user = crate::config::env_first(&["USERNAME", "USER"]);
    build_instance_key_for_user(root_dir, user.as_deref())
}

#[cfg(target_os = "windows")]
pub use windows_impl::*;

#[cfg(target_os = "windows")]
mod windows_impl {
    use super::{parse_wake_reply, NotifyOutcome, REPLY_QUITTING, REPLY_SHOWN, WAKE_BYTE};
    use crate::win_util::wide;
    use std::ptr::{null, null_mut};
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;
    use std::time::{Duration, Instant};
    use windows_sys::Win32::Foundation::{
        CloseHandle, GetLastError, ERROR_ALREADY_EXISTS, ERROR_PIPE_BUSY, ERROR_PIPE_CONNECTED,
        GENERIC_READ, GENERIC_WRITE, HANDLE, INVALID_HANDLE_VALUE,
    };
    use windows_sys::Win32::Storage::FileSystem::{
        CreateFileW, FlushFileBuffers, ReadFile, WriteFile, OPEN_EXISTING, PIPE_ACCESS_DUPLEX,
    };
    use windows_sys::Win32::System::Pipes::{
        ConnectNamedPipe, CreateNamedPipeW, DisconnectNamedPipe, WaitNamedPipeW,
        PIPE_READMODE_BYTE, PIPE_REJECT_REMOTE_CLIENTS, PIPE_TYPE_BYTE,
        PIPE_UNLIMITED_INSTANCES, PIPE_WAIT,
    };
    use windows_sys::Win32::System::Threading::CreateMutexW;
    use windows_sys::Win32::UI::WindowsAndMessaging::{AllowSetForegroundWindow, ASFW_ANY};

    pub fn mutex_name(key: &str) -> String {
        format!("Local\\OpenSciDesk-{key}")
    }

    pub fn pipe_name(key: &str) -> String {
        format!("\\\\.\\pipe\\OpenSciDesk-{key}")
    }

    /// Owns the named mutex for the lifetime of the primary instance.
    pub struct InstanceGuard {
        mutex: HANDLE,
        key: String,
        quitting: Arc<AtomicBool>,
    }

    impl Drop for InstanceGuard {
        fn drop(&mut self) {
            unsafe {
                CloseHandle(self.mutex);
            }
        }
    }

    pub enum InstanceRole {
        Primary(InstanceGuard),
        Secondary,
    }

    /// Try to become the primary instance.
    pub fn acquire(key: &str) -> Result<InstanceRole, String> {
        let name = wide(&mutex_name(key));
        unsafe {
            let handle = CreateMutexW(null(), 0, name.as_ptr());
            if handle.is_null() {
                return Err(format!("CreateMutexW failed: {}", GetLastError()));
            }
            if GetLastError() == ERROR_ALREADY_EXISTS {
                CloseHandle(handle);
                return Ok(InstanceRole::Secondary);
            }
            Ok(InstanceRole::Primary(InstanceGuard {
                mutex: handle,
                key: key.to_string(),
                quitting: Arc::new(AtomicBool::new(false)),
            }))
        }
    }

    /// Retry acquiring the instance mutex after a quitting primary released/is releasing it.
    pub fn acquire_after_quitting(key: &str, timeout: Duration) -> Result<InstanceRole, String> {
        let deadline = Instant::now() + timeout;
        loop {
            match acquire(key) {
                Ok(InstanceRole::Secondary) if Instant::now() < deadline => {
                    std::thread::sleep(Duration::from_millis(100));
                }
                other => return other,
            }
        }
    }

    impl InstanceGuard {
        pub fn quitting_flag(&self) -> Arc<AtomicBool> {
            self.quitting.clone()
        }

        /// Start a background thread that calls `on_wake` whenever another
        /// launch writes the wake byte to the pipe, replying with `S` (shown)
        /// or `Q` (quitting).
        pub fn start_wake_listener(&self, on_wake: impl Fn() + Send + 'static) {
            let name = wide(&pipe_name(&self.key));
            let quitting = self.quitting.clone();
            std::thread::Builder::new()
                .name("openscidesk-wake".into())
                .spawn(move || loop {
                    unsafe {
                        let pipe = CreateNamedPipeW(
                            name.as_ptr(),
                            PIPE_ACCESS_DUPLEX,
                            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                            PIPE_UNLIMITED_INSTANCES,
                            64,
                            64,
                            0,
                            null(),
                        );
                        if pipe == INVALID_HANDLE_VALUE {
                            std::thread::sleep(std::time::Duration::from_secs(1));
                            continue;
                        }
                        let connected = ConnectNamedPipe(pipe, null_mut()) != 0
                            || GetLastError() == ERROR_PIPE_CONNECTED;
                        if connected {
                            let mut byte = [0u8; 1];
                            let mut read = 0u32;
                            let ok = ReadFile(pipe, byte.as_mut_ptr(), 1, &mut read, null_mut());
                            if ok != 0 && read == 1 && byte[0] == WAKE_BYTE {
                                let reply = if quitting.load(Ordering::SeqCst) {
                                    [REPLY_QUITTING]
                                } else {
                                    on_wake();
                                    [REPLY_SHOWN]
                                };
                                let mut written = 0u32;
                                let _ = WriteFile(pipe, reply.as_ptr(), 1, &mut written, null_mut());
                                let _ = FlushFileBuffers(pipe);
                            }
                            DisconnectNamedPipe(pipe);
                        }
                        CloseHandle(pipe);
                    }
                })
                .ok();
        }
    }

    /// Ask the primary instance to show its window.
    pub fn notify_existing(key: &str) -> NotifyOutcome {
        let name = wide(&pipe_name(key));
        unsafe {
            AllowSetForegroundWindow(ASFW_ANY);
            let mut sleep_ms = 10u64;
            for _ in 0..8 {
                let handle = CreateFileW(
                    name.as_ptr(),
                    GENERIC_READ | GENERIC_WRITE,
                    0,
                    null(),
                    OPEN_EXISTING,
                    0,
                    null_mut(),
                );
                if handle == INVALID_HANDLE_VALUE {
                    if GetLastError() == ERROR_PIPE_BUSY {
                        WaitNamedPipeW(name.as_ptr(), 1000);
                        continue;
                    }
                    std::thread::sleep(std::time::Duration::from_millis(sleep_ms));
                    sleep_ms = (sleep_ms * 2).min(200);
                    continue;
                }
                let byte = [WAKE_BYTE];
                let mut written = 0u32;
                let ok = WriteFile(handle, byte.as_ptr(), 1, &mut written, null_mut());
                if ok == 0 || written != 1 {
                    CloseHandle(handle);
                    return NotifyOutcome::Failed;
                }
                let mut reply = [0u8; 1];
                let mut read = 0u32;
                let got = ReadFile(handle, reply.as_mut_ptr(), 1, &mut read, null_mut());
                CloseHandle(handle);
                return parse_wake_reply((got != 0 && read == 1).then_some(reply[0]));
            }
            NotifyOutcome::Failed
        }
    }
}

#[cfg(all(unix, any(target_os = "macos", test)))]
pub use unix_impl::{UnixInstance, UnixRole};

#[cfg(all(unix, any(target_os = "macos", test)))]
mod unix_impl {
    use super::{parse_wake_reply, NotifyOutcome, REPLY_QUITTING, REPLY_SHOWN, WAKE_BYTE};
    use std::fs::{File, OpenOptions, TryLockError};
    use std::io::{Read, Write};
    use std::os::unix::fs::PermissionsExt;
    use std::os::unix::net::{UnixListener, UnixStream};
    use std::path::{Path, PathBuf};
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;
    use std::time::{Duration, Instant};

    pub const LOCK_NAME: &str = ".openscidesk.lock";
    pub const SOCKET_NAME: &str = ".openscidesk-wake.sock";

    /// Primary-instance state: holds the advisory lock for its lifetime.
    pub struct UnixInstance {
        _lock: File,
        socket_path: PathBuf,
        quitting: Arc<AtomicBool>,
    }

    pub enum UnixRole {
        Primary(UnixInstance),
        Secondary,
    }

    impl UnixInstance {
        /// Try to become the primary instance for `data_dir`.
        pub fn acquire(data_dir: &Path) -> Result<UnixRole, String> {
            std::fs::create_dir_all(data_dir)
                .map_err(|e| format!("cannot create {}: {e}", data_dir.display()))?;
            let lock_path = data_dir.join(LOCK_NAME);
            let lock = OpenOptions::new()
                .create(true)
                .truncate(false)
                .write(true)
                .open(&lock_path)
                .map_err(|e| format!("cannot open {}: {e}", lock_path.display()))?;
            match lock.try_lock() {
                Ok(()) => Ok(UnixRole::Primary(UnixInstance {
                    _lock: lock,
                    socket_path: data_dir.join(SOCKET_NAME),
                    quitting: Arc::new(AtomicBool::new(false)),
                })),
                Err(TryLockError::WouldBlock) => Ok(UnixRole::Secondary),
                Err(TryLockError::Error(e)) => {
                    Err(format!("cannot lock {}: {e}", lock_path.display()))
                }
            }
        }

        /// Retry acquiring the instance lock after a quitting primary replied `Q`.
        pub fn acquire_after_quitting(data_dir: &Path, timeout: Duration) -> Result<UnixRole, String> {
            let deadline = Instant::now() + timeout;
            loop {
                match Self::acquire(data_dir) {
                    Ok(UnixRole::Secondary) if Instant::now() < deadline => {
                        std::thread::sleep(Duration::from_millis(100));
                    }
                    other => return other,
                }
            }
        }

        pub fn quitting_flag(&self) -> Arc<AtomicBool> {
            self.quitting.clone()
        }

        /// Listen for wake bytes from later launches, replying `S` (shown) or `Q` (quitting).
        pub fn start_wake_listener(
            &self,
            on_wake: impl Fn() + Send + 'static,
        ) -> Result<(), String> {
            let _ = std::fs::remove_file(&self.socket_path);
            let listener = UnixListener::bind(&self.socket_path)
                .map_err(|e| format!("cannot bind {}: {e}", self.socket_path.display()))?;
            let _ = std::fs::set_permissions(
                &self.socket_path,
                std::fs::Permissions::from_mode(0o600),
            );
            let quitting = self.quitting.clone();
            std::thread::Builder::new()
                .name("openscidesk-wake".into())
                .spawn(move || {
                    for stream in listener.incoming().flatten() {
                        let mut stream = stream;
                        let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
                        let _ = stream.set_write_timeout(Some(Duration::from_secs(2)));
                        let mut byte = [0u8; 1];
                        if stream.read_exact(&mut byte).is_ok() && byte[0] == WAKE_BYTE {
                            let reply = if quitting.load(Ordering::SeqCst) {
                                [REPLY_QUITTING]
                            } else {
                                on_wake();
                                [REPLY_SHOWN]
                            };
                            let _ = stream.write_all(&reply);
                        }
                    }
                })
                .map(|_| ())
                .map_err(|e| format!("cannot start wake listener: {e}"))
        }

        /// Ask the primary instance for `data_dir` to show its window.
        pub fn notify_existing(data_dir: &Path) -> NotifyOutcome {
            let path = data_dir.join(SOCKET_NAME);
            let mut sleep_ms = 10u64;
            for _ in 0..10 {
                if let Ok(mut stream) = UnixStream::connect(&path) {
                    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
                    let _ = stream.set_write_timeout(Some(Duration::from_secs(2)));
                    if stream.write_all(&[WAKE_BYTE]).is_err() {
                        return NotifyOutcome::Failed;
                    }
                    let mut reply = [0u8; 1];
                    let got = stream.read_exact(&mut reply).ok().map(|()| reply[0]);
                    return parse_wake_reply(got);
                }
                std::thread::sleep(Duration::from_millis(sleep_ms));
                sleep_ms = (sleep_ms * 2).min(200);
            }
            NotifyOutcome::Failed
        }
    }

    impl Drop for UnixInstance {
        fn drop(&mut self) {
            let _ = std::fs::remove_file(&self.socket_path);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::manifest::test_support::TempDir;

    #[test]
    fn key_is_24_upper_hex_and_stable() {
        let tmp = TempDir::new("key");
        let a = build_instance_key_for_user(tmp.path(), Some("alice"));
        assert_eq!(a.len(), 24);
        assert!(a.chars().all(|c| c.is_ascii_digit() || ('A'..='F').contains(&c)));
        assert_eq!(a, build_instance_key_for_user(tmp.path(), Some("ALICE")));
        assert_ne!(a, build_instance_key_for_user(tmp.path(), Some("bob")));
        assert_ne!(a, build_instance_key_for_user(tmp.path(), None));
    }

    #[test]
    fn key_ignores_trailing_separator_and_case_of_path() {
        let raw = Path::new("/nonexistent/OpenSciDesk");
        let with_slash = Path::new("/nonexistent/OpenSciDesk/");
        let lower = Path::new("/nonexistent/openscidesk");
        let key = build_instance_key_for_user(raw, None);
        assert_eq!(key, build_instance_key_for_user(with_slash, None));
        assert_eq!(key, build_instance_key_for_user(lower, None));
        assert_eq!(normalize_root(raw), "\\NONEXISTENT\\OPENSCIDESK");
    }

    #[cfg(unix)]
    #[test]
    fn unix_lock_and_wake_roundtrip() {
        let tmp = TempDir::new("wake");
        let primary = match UnixInstance::acquire(tmp.path()).unwrap() {
            UnixRole::Primary(p) => p,
            UnixRole::Secondary => panic!("first acquire must be primary"),
        };
        assert!(matches!(
            UnixInstance::acquire(tmp.path()).unwrap(),
            UnixRole::Secondary
        ));
        let (tx, rx) = std::sync::mpsc::channel();
        let quitting = primary.quitting_flag();
        primary
            .start_wake_listener(move || {
                let _ = tx.send(());
            })
            .unwrap();
        assert_eq!(UnixInstance::notify_existing(tmp.path()), NotifyOutcome::Shown);
        rx.recv_timeout(std::time::Duration::from_secs(3)).unwrap();

        quitting.store(true, std::sync::atomic::Ordering::SeqCst);
        assert_eq!(UnixInstance::notify_existing(tmp.path()), NotifyOutcome::Quitting);
        assert!(rx.try_recv().is_err());

        drop(primary);
        assert!(matches!(
            UnixInstance::acquire_after_quitting(tmp.path(), std::time::Duration::from_secs(1)).unwrap(),
            UnixRole::Primary(_)
        ));
    }

    #[test]
    fn wake_reply_parser_handles_legacy_and_quitting() {
        assert_eq!(parse_wake_reply(Some(REPLY_QUITTING)), NotifyOutcome::Quitting);
        assert_eq!(parse_wake_reply(Some(REPLY_SHOWN)), NotifyOutcome::Shown);
        assert_eq!(parse_wake_reply(None), NotifyOutcome::Shown);
        assert_eq!(parse_wake_reply(Some(b'?')), NotifyOutcome::Shown);
    }
}
