//! Cross-process non-blocking exclusive file lock matching `ima/actions/acting_lock.py`.

use std::fs::{File, OpenOptions};
use std::io::{Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};

#[cfg(windows)]
use std::os::windows::io::AsRawHandle;

#[cfg(windows)]
fn try_lock_exclusive_byte(file: &File) -> bool {
    use windows_sys::Win32::Storage::FileSystem::{
        LockFileEx, LOCKFILE_EXCLUSIVE_LOCK, LOCKFILE_FAIL_IMMEDIATELY,
    };
    use windows_sys::Win32::System::IO::OVERLAPPED;

    let mut ov: OVERLAPPED = unsafe { std::mem::zeroed() };
    let ok = unsafe {
        LockFileEx(
            file.as_raw_handle() as _,
            LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY,
            0,
            1,
            0,
            &mut ov,
        )
    };
    ok != 0
}

#[cfg(windows)]
fn unlock_exclusive_byte(file: &File) {
    use windows_sys::Win32::Storage::FileSystem::UnlockFileEx;
    use windows_sys::Win32::System::IO::OVERLAPPED;

    let mut ov: OVERLAPPED = unsafe { std::mem::zeroed() };
    unsafe {
        UnlockFileEx(file.as_raw_handle() as _, 0, 1, 0, &mut ov);
    }
}

#[cfg(not(windows))]
fn try_lock_exclusive_byte(_file: &File) -> bool {
    true
}

#[cfg(not(windows))]
fn unlock_exclusive_byte(_file: &File) {}

pub struct ActingLock {
    path: PathBuf,
    held: Mutex<Option<File>>,
}

impl ActingLock {
    pub fn new(path: impl Into<PathBuf>) -> Self {
        Self {
            path: path.into(),
            held: Mutex::new(None),
        }
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn is_held(&self) -> bool {
        self.held.lock().unwrap_or_else(|e| e.into_inner()).is_some()
    }

    pub fn acquire(&self) -> bool {
        let mut guard = self.held.lock().unwrap_or_else(|e| e.into_inner());
        if guard.is_some() {
            return true;
        }
        if let Some(parent) = self.path.parent() {
            if !parent.as_os_str().is_empty() {
                let _ = std::fs::create_dir_all(parent);
            }
        }
        let mut file = match OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(&self.path)
        {
            Ok(f) => f,
            Err(_) => return false,
        };
        if !try_lock_exclusive_byte(&file) {
            return false;
        }
        let ts = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0);
        let payload = format!("{} {:.6}\n", std::process::id(), ts);
        let _ = file.seek(SeekFrom::Start(0));
        let _ = file.write_all(payload.as_bytes());
        let _ = file.set_len(payload.len() as u64);
        let _ = file.flush();
        *guard = Some(file);
        true
    }

    pub fn release(&self) {
        let file = self.held.lock().unwrap_or_else(|e| e.into_inner()).take();
        if let Some(f) = file {
            unlock_exclusive_byte(&f);
            drop(f);
        }
    }
}

impl Drop for ActingLock {
    fn drop(&mut self) {
        self.release();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn acting_lock_contention_and_idempotent_release() {
        let path = std::env::temp_dir().join(format!(
            "ima_acting_lock_{}_{}.lock",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let a = ActingLock::new(&path);
        let b = ActingLock::new(&path);
        assert!(a.acquire());
        assert!(a.is_held());
        assert!(a.acquire()); // re-entrant on same instance
        #[cfg(windows)]
        assert!(!b.acquire());
        a.release();
        a.release(); // idempotent
        assert!(!a.is_held());
        assert!(b.acquire());
        b.release();
        let _ = std::fs::remove_file(&path);
    }
}
