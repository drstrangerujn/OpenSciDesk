//! Windows-only helpers: UTF-16 conversion, absolute `wsl.exe` path and
//! kill-on-close Job Objects.

use std::path::PathBuf;

/// NUL-terminated UTF-16 string for Win32 APIs.
pub fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain(std::iter::once(0)).collect()
}

/// Absolute `%SystemRoot%\System32\wsl.exe`, avoiding PATH/cwd search.
pub fn wsl_exe() -> PathBuf {
    let root = std::env::var("SystemRoot")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| r"C:\Windows".to_string());
    PathBuf::from(root).join("System32").join("wsl.exe")
}

/// Job Object that kills all assigned processes when the handle is closed
/// (including when the launcher crashes or is terminated).
pub struct JobHandle {
    handle: windows_sys::Win32::Foundation::HANDLE,
}

// Win32 handles are thread-safe to move and share.
unsafe impl Send for JobHandle {}
unsafe impl Sync for JobHandle {}

impl JobHandle {
    pub fn new_kill_on_close() -> Option<Self> {
        use windows_sys::Win32::Foundation::CloseHandle;
        use windows_sys::Win32::System::JobObjects::{
            CreateJobObjectW, JobObjectExtendedLimitInformation, SetInformationJobObject,
            JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        };
        unsafe {
            let handle = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if handle.is_null() {
                return None;
            }
            let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok = SetInformationJobObject(
                handle,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const core::ffi::c_void,
                std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            );
            if ok == 0 {
                CloseHandle(handle);
                return None;
            }
            Some(Self { handle })
        }
    }

    pub fn assign_child(&self, child: &std::process::Child) -> Result<(), String> {
        use std::os::windows::io::AsRawHandle;
        use windows_sys::Win32::Foundation::GetLastError;
        use windows_sys::Win32::System::JobObjects::AssignProcessToJobObject;
        let ok = unsafe {
            AssignProcessToJobObject(self.handle, child.as_raw_handle() as _)
        };
        if ok == 0 {
            Err(format!("AssignProcessToJobObject failed: {}", unsafe {
                GetLastError()
            }))
        } else {
            Ok(())
        }
    }
}

impl Drop for JobHandle {
    fn drop(&mut self) {
        unsafe {
            windows_sys::Win32::Foundation::CloseHandle(self.handle);
        }
    }
}
