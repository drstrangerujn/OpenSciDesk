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
    use super::WAKE_BYTE;
    use crate::win_util::wide;
    use std::ptr::{null, null_mut};
    use windows_sys::Win32::Foundation::{
        CloseHandle, GetLastError, ERROR_ALREADY_EXISTS, ERROR_PIPE_BUSY, ERROR_PIPE_CONNECTED,
        GENERIC_WRITE, HANDLE, INVALID_HANDLE_VALUE,
    };
    use windows_sys::Win32::Storage::FileSystem::{
        CreateFileW, ReadFile, WriteFile, OPEN_EXISTING, PIPE_ACCESS_INBOUND,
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
            }))
        }
    }

    impl InstanceGuard {
        /// Start a background thread that calls `on_wake` whenever another
        /// launch writes the wake byte to the pipe.
        pub fn start_wake_listener(&self, on_wake: impl Fn() + Send + 'static) {
            let name = wide(&pipe_name(&self.key));
            std::thread::Builder::new()
                .name("openscidesk-wake".into())
                .spawn(move || loop {
                    unsafe {
                        let pipe = CreateNamedPipeW(
                            name.as_ptr(),
                            PIPE_ACCESS_INBOUND,
                            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                            PIPE_UNLIMITED_INSTANCES,
                            0,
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
                                on_wake();
                            }
                            DisconnectNamedPipe(pipe);
                        }
                        CloseHandle(pipe);
                    }
                })
                .ok();
        }
    }

    /// Ask the primary instance to show its window. Returns true on success.
    pub fn notify_existing(key: &str) -> bool {
        let name = wide(&pipe_name(key));
        unsafe {
            AllowSetForegroundWindow(ASFW_ANY);
            let mut sleep_ms = 10u64;
            for _ in 0..8 {
                let handle = CreateFileW(
                    name.as_ptr(),
                    GENERIC_WRITE,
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
                CloseHandle(handle);
                return ok != 0 && written == 1;
            }
            false
        }
    }
}

#[cfg(all(unix, any(target_os = "macos", test)))]
pub use unix_impl::{UnixInstance, UnixRole};

#[cfg(all(unix, any(target_os = "macos", test)))]
mod unix_impl {
    use super::WAKE_BYTE;
    use std::fs::{File, OpenOptions, TryLockError};
    use std::io::{Read, Write};
    use std::os::unix::fs::PermissionsExt;
    use std::os::unix::net::{UnixListener, UnixStream};
    use std::path::{Path, PathBuf};
    use std::time::Duration;

    pub const LOCK_NAME: &str = ".openscidesk.lock";
    pub const SOCKET_NAME: &str = ".openscidesk-wake.sock";

    /// Primary-instance state: holds the advisory lock for its lifetime.
    pub struct UnixInstance {
        _lock: File,
        socket_path: PathBuf,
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
                })),
                Err(TryLockError::WouldBlock) => Ok(UnixRole::Secondary),
                Err(TryLockError::Error(e)) => {
                    Err(format!("cannot lock {}: {e}", lock_path.display()))
                }
            }
        }

        /// Listen for wake bytes from later launches.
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
            std::thread::Builder::new()
                .name("openscidesk-wake".into())
                .spawn(move || {
                    for stream in listener.incoming().flatten() {
                        let mut stream = stream;
                        let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
                        let mut byte = [0u8; 1];
                        if stream.read_exact(&mut byte).is_ok() && byte[0] == WAKE_BYTE {
                            on_wake();
                        }
                    }
                })
                .map(|_| ())
                .map_err(|e| format!("cannot start wake listener: {e}"))
        }

        /// Ask the primary instance for `data_dir` to show its window.
        pub fn notify_existing(data_dir: &Path) -> bool {
            let path = data_dir.join(SOCKET_NAME);
            let mut sleep_ms = 10u64;
            for _ in 0..10 {
                if let Ok(mut stream) = UnixStream::connect(&path) {
                    return stream.write_all(&[WAKE_BYTE]).is_ok();
                }
                std::thread::sleep(Duration::from_millis(sleep_ms));
                sleep_ms = (sleep_ms * 2).min(200);
            }
            false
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
        primary
            .start_wake_listener(move || {
                let _ = tx.send(());
            })
            .unwrap();
        assert!(UnixInstance::notify_existing(tmp.path()));
        rx.recv_timeout(std::time::Duration::from_secs(3)).unwrap();
        drop(primary);
        assert!(matches!(
            UnixInstance::acquire(tmp.path()).unwrap(),
            UnixRole::Primary(_)
        ));
    }
}
