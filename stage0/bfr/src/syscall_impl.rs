//! Host implementation of the Linux RV32 syscall transport (BFSC1/BFSC2).
//!
//! Frames arrive on the BF output stream (`0x1e` + `BFSC2 ...`), are parsed
//! and dispatched here, and replies are written back to the BF input stream.
//! The call list and wire format match `stage2/linux_syscalls.py`; see
//! `../../SYSCALLS.md` for the protocol and supported calls. Buffer limits
//! (`SC_MAX_DATA`, `SC_MAX_FDS`, ...) are defined at the top of this file.

use crate::io::{InBuf, OutBuf};
use crate::syscall::LinuxIo;
use std::cell::RefCell;
use std::io::{self, Write};
use std::rc::Rc;

pub const SC_MAX_DATA: usize = 4096;
pub const SC_MAX_REPLY: usize = SC_MAX_DATA + 136;
const SC_MAX_IO: usize = 4096;
const SC_MAX_PAYLOAD: usize = 8192;
const SC_MAX_IN: usize = 4;
const SC_MAX_FDS: usize = 256;
const SC_FRAME_SIZE: usize = 64 + 2 * SC_MAX_PAYLOAD + SC_MAX_IN + 1;

/* Linux errno values used by the guest ABI. */
const LX_EPERM: i32 = 1;
const LX_ENOENT: i32 = 2;
const LX_EINTR: i32 = 4;
const LX_EIO: i32 = 5;
const LX_EBADF: i32 = 9;
const LX_EAGAIN: i32 = 11;
const LX_ENOMEM: i32 = 12;
const LX_EACCES: i32 = 13;
const LX_EFAULT: i32 = 14;
const LX_EEXIST: i32 = 17;
const LX_ENOTDIR: i32 = 20;
const LX_EISDIR: i32 = 21;
const LX_EINVAL: i32 = 22;
const LX_EMFILE: i32 = 24;
const LX_ENOTTY: i32 = 25;
const LX_ENOSPC: i32 = 28;
const LX_ESPIPE: i32 = 29;
const LX_EPIPE: i32 = 32;
const LX_ERANGE: i32 = 34;
const LX_ENAMETOOLONG: i32 = 36;
const LX_ENOSYS: i32 = 38;
const LX_ENOTEMPTY: i32 = 39;
const LX_ELOOP: i32 = 40;
const LX_EOVERFLOW: i32 = 75;
const LX_ENOTSUP: i32 = 95;

/* Socket errno values (from linux_sockets.h). */
const LX_ENOTSOCK: i32 = 88;
const LX_EDESTADDRREQ: i32 = 89;
const LX_EMSGSIZE: i32 = 90;
const LX_EPROTOTYPE: i32 = 91;
const LX_ENOPROTOOPT: i32 = 92;
const LX_EPROTONOSUPPORT: i32 = 93;
const LX_ESOCKTNOSUPPORT: i32 = 94;
const LX_EAFNOSUPPORT: i32 = 97;
const LX_EADDRINUSE: i32 = 98;
const LX_EADDRNOTAVAIL: i32 = 99;
const LX_ENETDOWN: i32 = 100;
const LX_ENETUNREACH: i32 = 101;
const LX_ENETRESET: i32 = 102;
const LX_ECONNABORTED: i32 = 103;
const LX_ECONNRESET: i32 = 104;
const LX_ENOBUFS: i32 = 105;
const LX_EISCONN: i32 = 106;
const LX_ENOTCONN: i32 = 107;
const LX_ETIMEDOUT: i32 = 110;
const LX_ECONNREFUSED: i32 = 111;
const LX_EHOSTUNREACH: i32 = 113;
const LX_EALREADY: i32 = 114;
const LX_EINPROGRESS: i32 = 115;

const FD_FREE: u8 = 0;
const FD_HOST: u8 = 1;
const FD_STDIN: u8 = 2;
const FD_STDOUT: u8 = 3;
const FD_STDERR: u8 = 4;
const FD_DIR: u8 = 5;
const FD_SOCKET: u8 = 6;

const SC_DT_DIR: u8 = 4;
const SC_DT_REG: u8 = 8;
const SC_DT_LNK: u8 = 10;

const SC_AF_UNIX: i32 = 1;
const SC_AF_INET: i32 = 2;
const SC_AF_INET6: i32 = 10;
const SC_SOCK_NONBLOCK: u32 = 2048;
const SC_SOCK_CLOEXEC: u32 = 524288;

#[derive(Clone)]
pub struct DirEntry {
    ino: u64,
    dtype: u8,
    name: Vec<u8>,
}

pub struct DirState {
    loaded: bool,
    entries: Vec<DirEntry>,
    pos: usize,
    path: Vec<u8>,
}

#[derive(Clone)]
pub struct Fd {
    kind: u8,
    hostfd: i32,
    flags: i32,
    fdflags: i32,
    dir: Option<Rc<RefCell<DirState>>>,
    sock: Option<Rc<RefCell<Socket>>>,
}

impl Fd {
    fn empty() -> Fd {
        Fd {
            kind: FD_FREE,
            hostfd: -1,
            flags: 0,
            fdflags: 0,
            dir: None,
            sock: None,
        }
    }
}

pub struct State {
    frame: Vec<u8>,
    frame_len: usize,
    collecting: bool,
    overflow: bool,
    fds: Vec<Fd>,
    umask_val: u32,
    sockets_initialized: bool,
}

impl State {
    pub fn new() -> State {
        let mut fds = vec![Fd::empty(); SC_MAX_FDS];
        fds[0] = Fd {
            kind: FD_STDIN,
            hostfd: 0,
            flags: 0,
            fdflags: 0,
            dir: None,
            sock: None,
        };
        fds[1] = Fd {
            kind: FD_STDOUT,
            hostfd: 1,
            flags: 1,
            fdflags: 0,
            dir: None,
            sock: None,
        };
        fds[2] = Fd {
            kind: FD_STDERR,
            hostfd: 2,
            flags: 1,
            fdflags: 0,
            dir: None,
            sock: None,
        };
        State {
            frame: Vec::with_capacity(SC_FRAME_SIZE),
            frame_len: 0,
            collecting: false,
            overflow: false,
            fds,
            umask_val: 0o22,
            sockets_initialized: false,
        }
    }

    fn lookup(&self, fd: i32) -> Option<usize> {
        if fd < 0 || fd >= SC_MAX_FDS as i32 {
            return None;
        }
        let i = fd as usize;
        if self.fds[i].kind == FD_FREE {
            None
        } else {
            Some(i)
        }
    }

    fn release(&mut self, idx: usize) {
        let f = &mut self.fds[idx];
        if f.kind == FD_HOST && f.hostfd >= 0 {
            plat::close_fd(f.hostfd);
        }
        f.kind = FD_FREE;
        f.hostfd = -1;
        f.flags = 0;
        f.fdflags = 0;
        f.dir = None;
        f.sock = None;
    }

    fn install(
        &mut self,
        minfd: i32,
        kind: u8,
        hostfd: i32,
        flags: i32,
        dir: Option<Rc<RefCell<DirState>>>,
    ) -> Option<usize> {
        let start = if minfd < 0 { 0 } else { minfd as usize };
        for i in start..SC_MAX_FDS {
            if self.fds[i].kind == FD_FREE {
                self.fds[i] = Fd {
                    kind,
                    hostfd,
                    flags,
                    fdflags: 0,
                    dir,
                    sock: None,
                };
                return Some(i);
            }
        }
        None
    }
}

/* ------------------------------------------------------------------------- */
/* Platform helpers (Windows CRT + Win32 API)                                */
/* ------------------------------------------------------------------------- */

#[cfg(windows)]
mod plat {
    use std::ffi::c_void;
    use std::os::raw::{c_int, c_uint};
    use std::sync::OnceLock;
    use windows_sys::Win32::Foundation::{
        CloseHandle, GetLastError, ERROR_BROKEN_PIPE, FILETIME, HANDLE, INVALID_HANDLE_VALUE,
    };
    use windows_sys::Win32::Globalization::{
        MultiByteToWideChar, WideCharToMultiByte, CP_UTF8, MB_ERR_INVALID_CHARS,
    };
    use windows_sys::Win32::Storage::FileSystem::{
        CreateFileW, CreateHardLinkW, CreateSymbolicLinkW, DeleteFileW, GetFileAttributesW,
        GetFileType, GetFinalPathNameByHandleW, GetFullPathNameW, MoveFileExW, ReadFile,
        RemoveDirectoryW, FILE_ATTRIBUTE_DIRECTORY, FILE_FLAG_BACKUP_SEMANTICS,
        FILE_FLAG_OPEN_REPARSE_POINT, FILE_SHARE_DELETE, FILE_SHARE_READ, FILE_SHARE_WRITE,
        FILE_TYPE_CHAR, FILE_TYPE_PIPE, INVALID_FILE_ATTRIBUTES, MOVEFILE_COPY_ALLOWED,
        MOVEFILE_REPLACE_EXISTING, OPEN_EXISTING, SYMBOLIC_LINK_FLAG_ALLOW_UNPRIVILEGED_CREATE,
    };
    use windows_sys::Win32::System::Console::{
        GetConsoleMode, GetNumberOfConsoleInputEvents, ReadConsoleInputW, INPUT_RECORD, KEY_EVENT,
    };
    use windows_sys::Win32::System::Environment::GetCurrentDirectoryW;
    use windows_sys::Win32::System::IO::DeviceIoControl;
    use windows_sys::Win32::System::LibraryLoader::{GetProcAddress, LoadLibraryA};
    use windows_sys::Win32::System::Performance::{QueryPerformanceCounter, QueryPerformanceFrequency};
    use windows_sys::Win32::System::Pipes::PeekNamedPipe;
    use windows_sys::Win32::System::SystemInformation::{GetSystemTimeAsFileTime, GetTickCount64};
    use windows_sys::Win32::System::Threading::{Sleep, SwitchToThread};

    use super::{LX_EBADF, LX_EINVAL};

    #[repr(C)]
    #[derive(Default, Clone, Copy)]
    pub struct Stat64 {
        pub st_dev: u32,
        pub st_ino: u16,
        pub st_mode: u16,
        pub st_nlink: i16,
        pub st_uid: i16,
        pub st_gid: i16,
        pub st_rdev: u32,
        pub st_size: i64,
        pub st_atime: i64,
        pub st_mtime: i64,
        pub st_ctime: i64,
    }

    unsafe extern "C" {
        #[link_name = "_errno"]
        fn c_errno() -> *mut c_int;
        #[link_name = "_wopen"]
        fn c_wopen(path: *const u16, oflag: c_int, mode: c_int) -> c_int;
        #[link_name = "_wstat64"]
        fn c_wstat64(path: *const u16, st: *mut Stat64) -> c_int;
        #[link_name = "_fstat64"]
        fn c_fstat64(fd: c_int, st: *mut Stat64) -> c_int;
        #[link_name = "_wchmod"]
        fn c_wchmod(path: *const u16, mode: c_int) -> c_int;
        #[link_name = "_wchdir"]
        fn c_wchdir(path: *const u16) -> c_int;
        #[link_name = "_wmkdir"]
        fn c_wmkdir(path: *const u16) -> c_int;
        #[link_name = "_chsize_s"]
        fn c_chsize_s(fd: c_int, size: i64) -> c_int;
        #[link_name = "_close"]
        fn c_close(fd: c_int) -> c_int;
        #[link_name = "_dup"]
        fn c_dup(fd: c_int) -> c_int;
        #[link_name = "_pipe"]
        fn c_pipe(fds: *mut c_int, psize: c_uint, textmode: c_int) -> c_int;
        #[link_name = "_read"]
        fn c_read(fd: c_int, buf: *mut c_void, count: c_uint) -> c_int;
        #[link_name = "_write"]
        fn c_write(fd: c_int, buf: *const c_void, count: c_uint) -> c_int;
        #[link_name = "_lseeki64"]
        fn c_lseeki64(fd: c_int, offset: i64, origin: c_int) -> i64;
        #[link_name = "_commit"]
        fn c_commit(fd: c_int) -> c_int;
        #[link_name = "_getpid"]
        fn c_getpid() -> c_int;
        #[link_name = "_get_osfhandle"]
        fn c_get_osfhandle(fd: c_int) -> isize;
    }

    pub const O_BINARY: c_int = 0x8000;
    pub const O_NOINHERIT: c_int = 0x0080;
    pub const O_RDONLY: c_int = 0;
    pub const O_WRONLY: c_int = 1;
    pub const O_RDWR: c_int = 2;
    pub const O_CREAT: c_int = 0x100;
    pub const O_EXCL: c_int = 0x400;
    pub const O_TRUNC: c_int = 0x200;
    pub const O_APPEND: c_int = 0x8;
    pub const S_IREAD: c_int = 0x100;
    pub const S_IWRITE: c_int = 0x80;

    pub fn errno() -> i32 {
        unsafe { *c_errno() }
    }

    pub fn set_errno(e: i32) {
        unsafe {
            *c_errno() = e;
        }
    }

    fn map_win_error(e: u32) -> i32 {
        use windows_sys::Win32::Foundation::{
            ERROR_ACCESS_DENIED, ERROR_ALREADY_EXISTS, ERROR_DIRECTORY, ERROR_DIR_NOT_EMPTY,
            ERROR_DISK_FULL, ERROR_FILE_EXISTS, ERROR_FILE_NOT_FOUND, ERROR_HANDLE_DISK_FULL,
            ERROR_INVALID_NAME, ERROR_INVALID_PARAMETER, ERROR_PATH_NOT_FOUND,
            ERROR_PRIVILEGE_NOT_HELD, ERROR_SHARING_VIOLATION, ERROR_WRITE_PROTECT,
        };
        match e {
            ERROR_FILE_NOT_FOUND | ERROR_PATH_NOT_FOUND | ERROR_INVALID_NAME => libc::ENOENT,
            ERROR_ACCESS_DENIED | ERROR_PRIVILEGE_NOT_HELD | ERROR_WRITE_PROTECT => libc::EACCES,
            ERROR_ALREADY_EXISTS | ERROR_FILE_EXISTS => libc::EEXIST,
            ERROR_DIRECTORY => libc::ENOTDIR,
            ERROR_DIR_NOT_EMPTY => libc::ENOTEMPTY,
            ERROR_SHARING_VIOLATION => libc::EBUSY,
            ERROR_DISK_FULL | ERROR_HANDLE_DISK_FULL => libc::ENOSPC,
            ERROR_INVALID_PARAMETER => libc::EINVAL,
            _ => libc::EIO,
        }
    }

    /// Sets errno from a Win32 error code and returns -1.
    pub fn win_fail(e: u32) -> i32 {
        set_errno(map_win_error(e));
        -1
    }

    /// Convert UTF-8 bytes to a NUL-terminated UTF-16 buffer.
    pub fn widen(path: &[u8]) -> Option<Vec<u16>> {
        if path.is_empty() {
            return Some(vec![0u16]);
        }
        let n = unsafe {
            MultiByteToWideChar(
                CP_UTF8,
                MB_ERR_INVALID_CHARS,
                path.as_ptr() as *const u8,
                path.len() as i32,
                std::ptr::null_mut(),
                0,
            )
        };
        if n <= 0 {
            set_errno(LX_EINVAL);
            return None;
        }
        let mut w = vec![0u16; n as usize + 1];
        let r = unsafe {
            MultiByteToWideChar(
                CP_UTF8,
                MB_ERR_INVALID_CHARS,
                path.as_ptr() as *const u8,
                path.len() as i32,
                w.as_mut_ptr(),
                n,
            )
        };
        if r <= 0 {
            set_errno(LX_EINVAL);
            return None;
        }
        w[n as usize] = 0;
        Some(w)
    }

    /// Convert UTF-16 code units (without terminator) to UTF-8 bytes.
    pub fn narrow(w: &[u16]) -> Option<Vec<u8>> {
        let mut end = w.len();
        while end > 0 && w[end - 1] == 0 {
            end -= 1;
        }
        if end == 0 {
            return Some(Vec::new());
        }
        let n = unsafe {
            WideCharToMultiByte(
                CP_UTF8,
                0,
                w.as_ptr(),
                end as i32,
                std::ptr::null_mut(),
                0,
                std::ptr::null(),
                std::ptr::null_mut(),
            )
        };
        if n <= 0 {
            set_errno(LX_EINVAL);
            return None;
        }
        let mut s = vec![0u8; n as usize];
        let r = unsafe {
            WideCharToMultiByte(
                CP_UTF8,
                0,
                w.as_ptr(),
                end as i32,
                s.as_mut_ptr() as *mut u8,
                n,
                std::ptr::null(),
                std::ptr::null_mut(),
            )
        };
        if r <= 0 {
            set_errno(LX_EINVAL);
            return None;
        }
        Some(s)
    }

    /// Absolute path in UTF-8 bytes (like GetFullPathNameW + narrow).
    pub fn abs_path(path: &[u8]) -> Option<Vec<u8>> {
        let w = widen(path)?;
        let need = unsafe { GetFullPathNameW(w.as_ptr(), 0, std::ptr::null_mut(), std::ptr::null_mut()) };
        if need == 0 {
            win_fail(unsafe { GetLastError() });
            return None;
        }
        let mut buf = vec![0u16; need as usize];
        let r = unsafe {
            GetFullPathNameW(
                w.as_ptr(),
                need,
                buf.as_mut_ptr(),
                std::ptr::null_mut(),
            )
        };
        if r == 0 {
            win_fail(unsafe { GetLastError() });
            return None;
        }
        narrow(&buf[..r as usize])
    }

    /// 1 = exists (with *isdir set), 0 = does not exist, -1 = error.
    pub fn path_kind(path: &[u8], isdir: &mut i32) -> i32 {
        let w = match widen(path) {
            Some(w) => w,
            None => return -1,
        };
        let a = unsafe { GetFileAttributesW(w.as_ptr()) };
        if a == INVALID_FILE_ATTRIBUTES {
            let e = unsafe { GetLastError() };
            if e == windows_sys::Win32::Foundation::ERROR_FILE_NOT_FOUND
                || e == windows_sys::Win32::Foundation::ERROR_PATH_NOT_FOUND
            {
                *isdir = 0;
                return 0;
            }
            win_fail(e);
            return -1;
        }
        *isdir = if (a & FILE_ATTRIBUTE_DIRECTORY) != 0 { 1 } else { 0 };
        1
    }

    pub fn close_fd(fd: i32) {
        unsafe {
            c_close(fd);
        }
    }

    pub fn dup_fd(fd: i32) -> i32 {
        unsafe { c_dup(fd) }
    }

    pub fn read_fd(fd: i32, buf: &mut [u8]) -> i32 {
        unsafe { c_read(fd, buf.as_mut_ptr() as *mut c_void, buf.len() as c_uint) }
    }

    /// Non-blocking read for a CRT descriptor. Returns `Ok(None)` when a host
    /// read would block, `Ok(Some(0))` at EOF, or the byte count copied into
    /// `buf`. Console input is read as key events so one keypress is returned
    /// immediately; line editing and echo are left to the guest tty.
    pub fn read_fd_nonblock(fd: i32, buf: &mut [u8]) -> Result<Option<usize>, i32> {
        if buf.is_empty() {
            return Ok(Some(0));
        }
        let h = unsafe { c_get_osfhandle(fd) } as HANDLE;
        if h.is_null() || h == INVALID_HANDLE_VALUE {
            return Err(super::LX_EBADF);
        }
        let file_type = unsafe { GetFileType(h) };
        if file_type == FILE_TYPE_PIPE {
            let mut avail: u32 = 0;
            if unsafe {
                PeekNamedPipe(
                    h,
                    std::ptr::null_mut(),
                    0,
                    std::ptr::null_mut(),
                    &mut avail,
                    std::ptr::null_mut(),
                )
            } == 0
            {
                let e = unsafe { GetLastError() };
                if e == ERROR_BROKEN_PIPE {
                    return Ok(Some(0));
                }
                return Err(super::LX_EIO);
            }
            if avail == 0 {
                return Ok(None);
            }
            let want = (avail as usize).min(buf.len()) as u32;
            return read_file_handle(h, buf, want);
        }
        if file_type == FILE_TYPE_CHAR && is_console(h) {
            return read_console(h, buf);
        }
        // Regular files and other character devices (for example NUL) do not
        // block once opened; a zero-byte ReadFile result is EOF.
        read_file_handle(h, buf, buf.len() as u32)
    }

    fn read_file_handle(h: HANDLE, buf: &mut [u8], want: u32) -> Result<Option<usize>, i32> {
        let mut got: u32 = 0;
        if unsafe { ReadFile(h, buf.as_mut_ptr(), want, &mut got, std::ptr::null_mut()) } == 0 {
            let e = unsafe { GetLastError() };
            if e == ERROR_BROKEN_PIPE {
                return Ok(Some(0));
            }
            return Err(super::LX_EIO);
        }
        Ok(Some(got as usize))
    }

    fn is_console(h: HANDLE) -> bool {
        let mut mode: u32 = 0;
        unsafe { GetConsoleMode(h, &mut mode) != 0 }
    }

    fn read_console(h: HANDLE, buf: &mut [u8]) -> Result<Option<usize>, i32> {
        let mut pending: u32 = 0;
        if unsafe { GetNumberOfConsoleInputEvents(h, &mut pending) } == 0 {
            return Err(super::LX_EIO);
        }
        let mut out = 0usize;
        let mut budget = pending;
        while budget > 0 && out < buf.len() {
            let mut rec: INPUT_RECORD = unsafe { std::mem::zeroed() };
            let mut got: u32 = 0;
            if unsafe { ReadConsoleInputW(h, &mut rec, 1, &mut got) } == 0 {
                return Err(super::LX_EIO);
            }
            if got == 0 {
                break;
            }
            budget -= 1;
            if rec.EventType != KEY_EVENT as u16 {
                continue;
            }
            let key = unsafe { rec.Event.KeyEvent };
            if key.bKeyDown == 0 {
                continue;
            }
            let ch = unsafe { key.uChar.UnicodeChar };
            if ch == 0 {
                continue;
            }
            let ch = if ch == b'\r' as u16 { b'\n' as u16 } else { ch };
            if ch < 0x80 {
                buf[out] = ch as u8;
                out += 1;
            } else if let Some(c) = char::from_u32(ch as u32) {
                let mut tmp = [0u8; 4];
                let s = c.encode_utf8(&mut tmp).as_bytes();
                let take = s.len().min(buf.len() - out);
                buf[out..out + take].copy_from_slice(&s[..take]);
                out += take;
            }
        }
        if out == 0 {
            Ok(None)
        } else {
            Ok(Some(out))
        }
    }

    pub fn write_fd(fd: i32, buf: &[u8]) -> i32 {
        unsafe { c_write(fd, buf.as_ptr() as *const c_void, buf.len() as c_uint) }
    }

    pub fn lseek64(fd: i32, off: i64, whence: i32) -> i64 {
        unsafe { c_lseeki64(fd, off, whence) }
    }

    pub fn open_host(path: &[u8], flags: i32, mode: i32) -> i32 {
        let w = match widen(path) {
            Some(w) => w,
            None => return -1,
        };
        let fd = unsafe { c_wopen(w.as_ptr(), flags, mode) };
        fd
    }

    pub fn wstat(path: &[u8], st: &mut Stat64) -> i32 {
        let w = match widen(path) {
            Some(w) => w,
            None => return -1,
        };
        unsafe { c_wstat64(w.as_ptr(), st) }
    }

    pub fn fstat(fd: i32, st: &mut Stat64) -> i32 {
        unsafe { c_fstat64(fd, st) }
    }

    pub fn wchmod(path: &[u8], mode: i32) -> i32 {
        let w = match widen(path) {
            Some(w) => w,
            None => return -1,
        };
        unsafe { c_wchmod(w.as_ptr(), mode) }
    }

    pub fn wchdir(path: &[u8]) -> i32 {
        let w = match widen(path) {
            Some(w) => w,
            None => return -1,
        };
        unsafe { c_wchdir(w.as_ptr()) }
    }

    pub fn wmkdir(path: &[u8]) -> i32 {
        let w = match widen(path) {
            Some(w) => w,
            None => return -1,
        };
        unsafe { c_wmkdir(w.as_ptr()) }
    }

    pub fn chsize_s(fd: i32, len: i64) -> i32 {
        unsafe { c_chsize_s(fd, len) }
    }

    pub fn pipe_raw(fds: &mut [i32; 2]) -> i32 {
        unsafe { c_pipe(fds.as_mut_ptr(), 4096, O_BINARY | O_NOINHERIT) }
    }

    pub fn commit(fd: i32) -> i32 {
        unsafe { c_commit(fd) }
    }

    pub fn getpid() -> i32 {
        unsafe { c_getpid() }
    }

    pub fn current_dir(sz: usize) -> Result<Vec<u8>, i32> {
        let mut wbuf = vec![0u16; sz];
        let n = unsafe { GetCurrentDirectoryW(sz as u32, wbuf.as_mut_ptr()) };
        if n == 0 {
            let e = unsafe { GetLastError() };
            if e == windows_sys::Win32::Foundation::ERROR_INSUFFICIENT_BUFFER {
                return Err(-super::LX_ERANGE);
            }
            win_fail(e);
            return Err(super::sc_err());
        }
        if n as usize >= sz {
            return Err(-super::LX_ERANGE);
        }
        match narrow(&wbuf[..n as usize]) {
            Some(v) => Ok(v),
            None => Err(super::sc_err()),
        }
    }

    pub fn wchmod_mode(mode: u32) -> i32 {
        if (mode & 0o222) != 0 {
            S_IWRITE | S_IREAD
        } else {
            S_IREAD
        }
    }

    pub fn osfhandle_path(fd: i32) -> Option<Vec<u16>> {
        let h = unsafe { c_get_osfhandle(fd) } as HANDLE;
        if h == INVALID_HANDLE_VALUE {
            set_errno(LX_EBADF);
            return None;
        }
        let need = unsafe { GetFinalPathNameByHandleW(h, std::ptr::null_mut(), 0, 0) };
        if need == 0 {
            win_fail(unsafe { GetLastError() });
            return None;
        }
        let mut buf = vec![0u16; need as usize];
        let n = unsafe { GetFinalPathNameByHandleW(h, buf.as_mut_ptr(), need, 0) };
        if n == 0 {
            win_fail(unsafe { GetLastError() });
            return None;
        }
        let n = n as usize;
        let mut out: Vec<u16> = buf[..n].to_vec();
        if out.len() >= 4 && out[0] == b'\\' as u16 && out[1] == b'\\' as u16 && out[2] == b'?' as u16 && out[3] == b'\\' as u16 {
            out.drain(..4);
        }
        out.push(0);
        Some(out)
    }

    pub fn symlink(target: &[u8], link: &[u8]) -> bool {
        let wt = match widen(target) {
            Some(w) => w,
            None => return false,
        };
        let wl = match widen(link) {
            Some(w) => w,
            None => return false,
        };
        let mut rc = unsafe {
            CreateSymbolicLinkW(
                wl.as_ptr(),
                wt.as_ptr(),
                SYMBOLIC_LINK_FLAG_ALLOW_UNPRIVILEGED_CREATE,
            )
        };
        if !rc {
            rc = unsafe { CreateSymbolicLinkW(wl.as_ptr(), wt.as_ptr(), 0) };
        }
        if !rc {
            win_fail(unsafe { GetLastError() });
        }
        rc
    }

    pub fn hardlink(old: &[u8], new: &[u8]) -> bool {
        let wo = match widen(old) {
            Some(w) => w,
            None => return false,
        };
        let wn = match widen(new) {
            Some(w) => w,
            None => return false,
        };
        let rc = unsafe { CreateHardLinkW(wn.as_ptr(), wo.as_ptr(), std::ptr::null()) };
        if rc == 0 {
            win_fail(unsafe { GetLastError() });
        }
        rc != 0
    }

    pub fn remove_dir(path: &[u8]) -> bool {
        let w = match widen(path) {
            Some(w) => w,
            None => return false,
        };
        unsafe { RemoveDirectoryW(w.as_ptr()) != 0 }
    }

    pub fn remove_file(path: &[u8]) -> bool {
        let w = match widen(path) {
            Some(w) => w,
            None => return false,
        };
        unsafe { DeleteFileW(w.as_ptr()) != 0 }
    }

    pub fn move_file(old: &[u8], new: &[u8], noreplace: bool) -> bool {
        let wo = match widen(old) {
            Some(w) => w,
            None => return false,
        };
        let wn = match widen(new) {
            Some(w) => w,
            None => return false,
        };
        let flags = if noreplace {
            MOVEFILE_COPY_ALLOWED
        } else {
            MOVEFILE_REPLACE_EXISTING
        };
        let rc = unsafe { MoveFileExW(wo.as_ptr(), wn.as_ptr(), flags) };
        if rc == 0 {
            win_fail(unsafe { GetLastError() });
        }
        rc != 0
    }

    pub fn readlink(path: &[u8], cap: usize) -> Result<Vec<u8>, i32> {
        let w = match widen(path) {
            Some(w) => w,
            None => return Err(super::sc_err()),
        };
        let h = unsafe {
            CreateFileW(
                w.as_ptr(),
                0,
                FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                std::ptr::null(),
                OPEN_EXISTING,
                FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS,
                std::ptr::null_mut(),
            )
        };
        if h == INVALID_HANDLE_VALUE {
            win_fail(unsafe { GetLastError() });
            return Err(super::sc_err());
        }
        let mut buf = [0u8; 2048];
        let mut got: u32 = 0;
        let ok = unsafe {
            DeviceIoControl(
                h,
                0x000900A8,
                std::ptr::null(),
                0,
                buf.as_mut_ptr() as *mut c_void,
                buf.len() as u32,
                &mut got,
                std::ptr::null_mut(),
            )
        };
        if ok == 0 {
            let e = unsafe { GetLastError() };
            unsafe {
                CloseHandle(h);
            }
            if e == windows_sys::Win32::Foundation::ERROR_NOT_A_REPARSE_POINT {
                return Err(-LX_EINVAL);
            }
            win_fail(e);
            return Err(super::sc_err());
        }
        unsafe {
            CloseHandle(h);
        }
        if got >= 20 {
            let tag = u32::from_le_bytes([buf[0], buf[1], buf[2], buf[3]]);
            if tag == 0xA000000C {
                let suboff = u16::from_le_bytes([buf[8], buf[9]]) as usize;
                let sublen = u16::from_le_bytes([buf[10], buf[11]]) as usize;
                let printoff = u16::from_le_bytes([buf[12], buf[13]]) as usize;
                let printlen = u16::from_le_bytes([buf[14], buf[15]]) as usize;
                let off = if printlen >= 2 { printoff } else { suboff };
                let len = if printlen >= 2 { printlen } else { sublen };
                if 20 + off + len <= got as usize && len >= 2 {
                    let mut wchars = len / 2;
                    if wchars >= 512 {
                        wchars = 511;
                    }
                    let mut wtmp: Vec<u16> = Vec::with_capacity(wchars);
                    for i in 0..wchars {
                        let o = 20 + off + 2 * i;
                        wtmp.push(u16::from_le_bytes([buf[o], buf[o + 1]]));
                    }
                    if printlen < 2
                        && wtmp.len() >= 4
                        && wtmp[0] == b'\\' as u16
                        && wtmp[1] == b'?' as u16
                        && wtmp[2] == b'?' as u16
                        && wtmp[3] == b'\\' as u16
                    {
                        wtmp.drain(..4);
                    }
                    let mut end = wtmp.len();
                    while end > 0 && wtmp[end - 1] == 0 {
                        end -= 1;
                    }
                    let u = match narrow(&wtmp[..end]) {
                        Some(u) => u,
                        None => return Err(super::sc_err()),
                    };
                    let nout = u.len().min(cap);
                    return Ok(u[..nout].to_vec());
                }
            }
        }
        Err(-LX_EINVAL)
    }

    pub fn now_realtime() -> (i64, i32) {
        let mut ft = FILETIME {
            dwLowDateTime: 0,
            dwHighDateTime: 0,
        };
        unsafe {
            GetSystemTimeAsFileTime(&mut ft);
        }
        let ticks = (((ft.dwHighDateTime as u64) << 32) | ft.dwLowDateTime as u64)
            .wrapping_sub(116444736000000000u64);
        (
            (ticks / 10000000u64) as i64,
            ((ticks % 10000000u64) * 100u64) as i32,
        )
    }

    pub fn now_monotonic() -> (i64, i32) {
        let mut ticks: i64 = 0;
        let mut freq: i64 = 0;
        let ok = unsafe {
            QueryPerformanceFrequency(&mut freq) != 0 && QueryPerformanceCounter(&mut ticks) != 0
        };
        if ok && freq != 0 {
            let sec = ticks / freq;
            let nsec = ((ticks % freq) as f64 * 1000000000.0 / freq as f64) as i32;
            (sec, nsec)
        } else {
            let ms = unsafe { GetTickCount64() };
            ((ms / 1000) as i64, ((ms % 1000) * 1000000) as i32)
        }
    }

    pub fn sleep_ms(ms: u64) {
        let mut left = ms;
        while left > 0x7fff_ffffu64 {
            unsafe {
                Sleep(0x7fff_ffff);
            }
            left -= 0x7fff_ffffu64;
        }
        if left > 0 {
            unsafe {
                Sleep(left as u32);
            }
        }
    }

    pub fn sched_yield() {
        unsafe {
            SwitchToThread();
        }
    }

    pub fn random_fill(buf: &mut [u8]) -> bool {
        type GenFn = unsafe extern "system" fn(*mut c_void, u32) -> u8;
        static FN: OnceLock<Option<GenFn>> = OnceLock::new();
        let f = *FN.get_or_init(|| unsafe {
            let m = LoadLibraryA(c"advapi32.dll".as_ptr() as *const u8);
            if m.is_null() {
                return None;
            }
            let p = GetProcAddress(m, c"SystemFunction036".as_ptr() as *const u8);
            match p {
                Some(fp) => Some(std::mem::transmute::<
                    unsafe extern "system" fn() -> isize,
                    GenFn,
                >(fp)),
                None => None,
            }
        });
        match f {
            Some(func) => unsafe { func(buf.as_mut_ptr() as *mut c_void, buf.len() as u32) != 0 },
            None => false,
        }
    }

}

/// Map a host errno to a Linux errno.
fn linux_errno(e: i32) -> i32 {
    let ep = |v: i32| e == v;
    if ep(libc::EPERM) {
        LX_EPERM
    } else if ep(libc::ENOENT) {
        LX_ENOENT
    } else if ep(libc::EINTR) {
        LX_EINTR
    } else if ep(libc::EIO) {
        LX_EIO
    } else if ep(libc::EBADF) {
        LX_EBADF
    } else if ep(libc::ENOMEM) {
        LX_ENOMEM
    } else if ep(libc::EACCES) {
        LX_EACCES
    } else if ep(libc::EEXIST) {
        LX_EEXIST
    } else if ep(libc::ENOTDIR) {
        LX_ENOTDIR
    } else if ep(libc::EISDIR) {
        LX_EISDIR
    } else if ep(libc::EINVAL) {
        LX_EINVAL
    } else if ep(libc::EMFILE) {
        LX_EMFILE
    } else if ep(libc::ENOSPC) {
        LX_ENOSPC
    } else if ep(libc::EPIPE) {
        LX_EPIPE
    } else if ep(libc::EAGAIN) {
        LX_EAGAIN
    } else if ep(libc::ERANGE) {
        LX_ERANGE
    } else if ep(libc::ENAMETOOLONG) {
        LX_ENAMETOOLONG
    } else if ep(libc::ENOTTY) {
        LX_ENOTTY
    } else if ep(libc::ESPIPE) {
        LX_ESPIPE
    } else if ep(libc::ENOTEMPTY) {
        LX_ENOTEMPTY
    } else if ep(libc::ELOOP) {
        LX_ELOOP
    } else if ep(libc::EOVERFLOW) {
        LX_EOVERFLOW
    } else if ep(libc::ENOTSUP) {
        LX_ENOTSUP
    } else if ep(libc::ENOSYS) {
        LX_ENOSYS
    } else {
        LX_EIO
    }
}

/// Convert the current host errno to a negative Linux errno.
fn sc_err() -> i32 {
    -linux_errno(plat::errno())
}

fn sc_hex_digit(c: u8) -> i32 {
    if c.is_ascii_digit() {
        (c - b'0') as i32
    } else if (b'a'..=b'f').contains(&c) {
        (c - b'a') as i32 + 10
    } else if (b'A'..=b'F').contains(&c) {
        (c - b'A') as i32 + 10
    } else {
        -1
    }
}

fn sc_hex_bytes(p: &[u8], out: &mut [u8]) -> i32 {
    for i in 0..out.len() {
        let a = sc_hex_digit(p[2 * i]);
        let b = sc_hex_digit(p[2 * i + 1]);
        if a < 0 || b < 0 {
            return -1;
        }
        out[i] = (a * 16 + b) as u8;
    }
    0
}

fn sc_u32(p: &[u8], ok: &mut bool) -> u32 {
    if p.len() < 8 {
        *ok = false;
        return 0;
    }
    let mut b = [0u8; 4];
    if sc_hex_bytes(&p[..8], &mut b) != 0 {
        *ok = false;
        return 0;
    }
    u32::from_le_bytes(b)
}

fn put_u32le(p: &mut [u8], v: u32) {
    p[0..4].copy_from_slice(&v.to_le_bytes());
}

fn put_u64le(p: &mut [u8], v: u64) {
    p[0..8].copy_from_slice(&v.to_le_bytes());
}

fn get_u32le(p: &[u8]) -> u32 {
    u32::from_le_bytes([p[0], p[1], p[2], p[3]])
}

fn sc_ob_write(ob: &mut OutBuf, data: &[u8]) -> io::Result<()> {
    ob.write_bytes(data)
}

/* ------------------------------------------------------------------------- */
/* Paths and directories                                                     */
/* ------------------------------------------------------------------------- */

fn sc_dir_new(path: &[u8]) -> Option<Rc<RefCell<DirState>>> {
    if path.is_empty() {
        plat::set_errno(LX_ENOENT);
        return None;
    }
    let abs = match plat::abs_path(path) {
        Some(a) => a,
        None => return None,
    };
    Some(Rc::new(RefCell::new(DirState {
        loaded: false,
        entries: Vec::new(),
        pos: 0,
        path: abs,
    })))
}

fn sc_dir_add(d: &mut DirState, name: &[u8], dtype: u8, ino: u64) {
    d.entries.push(DirEntry {
        ino,
        dtype,
        name: name.to_vec(),
    });
}

fn sc_dir_load(d: &mut DirState) -> i32 {
    if d.loaded {
        return 0;
    }
    sc_dir_add(d, b".", SC_DT_DIR, 1);
    sc_dir_add(d, b"..", SC_DT_DIR, 1);
    let base = match plat::widen(&d.path) {
        Some(w) => w,
        None => return -1,
    };
    let mut pat: Vec<u16> = Vec::with_capacity(base.len() + 2);
    pat.extend_from_slice(&base[..base.len() - 1]);
    pat.push(b'\\' as u16);
    pat.push(b'*' as u16);
    pat.push(0);
    let mut fd: WindowsFindData = zero_find_data();
    let h = unsafe {
        windows_sys::Win32::Storage::FileSystem::FindFirstFileW(pat.as_ptr(), &mut fd)
    };
    if h == windows_sys::Win32::Foundation::INVALID_HANDLE_VALUE {
        let e = unsafe { windows_sys::Win32::Foundation::GetLastError() };
        if e != windows_sys::Win32::Foundation::ERROR_FILE_NOT_FOUND {
            plat::win_fail(e);
            return -1;
        }
        d.loaded = true;
        return 0;
    }
    loop {
        let name_w = &fd.cFileName;
        let mut nlen = 0usize;
        while nlen < name_w.len() && name_w[nlen] != 0 {
            nlen += 1;
        }
        let name = &name_w[..nlen];
        let is_dot = (nlen == 1 && name[0] == b'.' as u16)
            || (nlen == 2 && name[0] == b'.' as u16 && name[1] == b'.' as u16);
        if !is_dot {
            let name_b = match plat::narrow(name) {
                Some(v) => v,
                None => {
                    unsafe {
                        windows_sys::Win32::Storage::FileSystem::FindClose(h);
                    }
                    return -1;
                }
            };
            let dtype = if (fd.dwFileAttributes
                & windows_sys::Win32::Storage::FileSystem::FILE_ATTRIBUTE_DIRECTORY)
                != 0
            {
                SC_DT_DIR
            } else if (fd.dwFileAttributes
                & windows_sys::Win32::Storage::FileSystem::FILE_ATTRIBUTE_REPARSE_POINT)
                != 0
            {
                SC_DT_LNK
            } else {
                SC_DT_REG
            };
            sc_dir_add(d, &name_b, dtype, 1);
        }
        let more = unsafe {
            windows_sys::Win32::Storage::FileSystem::FindNextFileW(h, &mut fd)
        };
        if more == 0 {
            break;
        }
    }
    unsafe {
        windows_sys::Win32::Storage::FileSystem::FindClose(h);
    }
    d.loaded = true;
    0
}

#[cfg(windows)]
type WindowsFindData = windows_sys::Win32::Storage::FileSystem::WIN32_FIND_DATAW;

#[cfg(windows)]
fn zero_find_data() -> WindowsFindData {
    unsafe { std::mem::zeroed() }
}

/// Resolve a relative path; returns 0 on success or a negative Linux errno on failure.
fn sc_resolve_path(st: &State, dirfd: i32, path: &[u8], out: &mut Vec<u8>) -> i32 {
    let plen = path.len();
    let absolute = !path.is_empty()
        && (path[0] == b'/' as u8
            || path[0] == b'\\' as u8
            || (path.len() >= 2
                && ((path[0] >= b'A' && path[0] <= b'Z') || (path[0] >= b'a' && path[0] <= b'z'))
                && path[1] == b':' as u8));
    if absolute || dirfd == -100 {
        if plen >= SC_MAX_IO {
            return -LX_ENAMETOOLONG;
        }
        *out = path.to_vec();
        return 0;
    }
    if dirfd < 0 || dirfd >= SC_MAX_FDS as i32 || st.fds[dirfd as usize].kind == FD_FREE {
        return -LX_EBADF;
    }
    let f = &st.fds[dirfd as usize];
    if f.kind != FD_DIR {
        return -LX_ENOTDIR;
    }
    let d = match &f.dir {
        Some(d) => d.borrow(),
        None => return -LX_ENOTDIR,
    };
    let base = &d.path;
    let blen = base.len();
    if blen + 1 + plen >= SC_MAX_IO {
        return -LX_ENAMETOOLONG;
    }
    out.clear();
    out.extend_from_slice(base);
    if blen > 0 && base[blen - 1] != b'/' as u8 && base[blen - 1] != b'\\' as u8 {
        out.push(b'/');
    }
    out.extend_from_slice(path);
    0
}

/* ------------------------------------------------------------------------- */
/* Request helpers                                                           */
/* ------------------------------------------------------------------------- */

struct ScReq {
    nr: u32,
    a0: u32,
    a1: u32,
    a2: u32,
    a3: u32,
    a4: u32,
    a5: u32,
    in_blobs: Vec<Vec<u8>>,
    legacy: bool,
}

impl ScReq {
    fn req_in(&self, idx: usize) -> Option<&[u8]> {
        if idx < self.in_blobs.len() {
            Some(&self.in_blobs[idx])
        } else if idx == 0 && self.in_blobs.is_empty() {
            Some(&[])
        } else {
            None
        }
    }

    fn req_path(&self, idx: usize) -> Result<&[u8], i32> {
        match self.req_in(idx) {
            Some(p) => {
                if p.contains(&0) {
                    Err(-LX_EINVAL)
                } else {
                    Ok(p)
                }
            }
            None => Err(-LX_EINVAL),
        }
    }

    fn req_mem(&self, idx: usize) -> Result<&[u8], i32> {
        match self.req_in(idx) {
            Some(p) => {
                if p.len() > SC_MAX_DATA {
                    Err(-LX_EINVAL)
                } else {
                    Ok(p)
                }
            }
            None => Err(-LX_EINVAL),
        }
    }
}

/* ------------------------------------------------------------------------- */
/* stat64                                                                    */
/* ------------------------------------------------------------------------- */

fn sc_fill_stat64(
    out: &mut [u8],
    dev: u64,
    ino: u64,
    mode: u32,
    nlink: u32,
    uid: u32,
    gid: u32,
    rdev: u64,
    size: i64,
    blksize: i32,
    blocks: i64,
    atime: i64,
    ansec: u32,
    mtime: i64,
    mnsec: u32,
    ctime: i64,
    cnsec: u32,
) {
    for b in out[..104].iter_mut() {
        *b = 0;
    }
    put_u64le(&mut out[0..], dev);
    put_u64le(&mut out[8..], ino);
    put_u32le(&mut out[16..], mode);
    put_u32le(&mut out[20..], nlink);
    put_u32le(&mut out[24..], uid);
    put_u32le(&mut out[28..], gid);
    put_u64le(&mut out[32..], rdev);
    put_u64le(&mut out[40..], 0);
    put_u64le(&mut out[48..], size as u64);
    put_u32le(&mut out[56..], blksize as u32);
    put_u32le(&mut out[60..], 0);
    put_u64le(&mut out[64..], blocks as u64);
    put_u32le(&mut out[72..], (atime as i32) as u32);
    put_u32le(&mut out[76..], ansec);
    put_u32le(&mut out[80..], (mtime as i32) as u32);
    put_u32le(&mut out[84..], mnsec);
    put_u32le(&mut out[88..], (ctime as i32) as u32);
    put_u32le(&mut out[92..], cnsec);
    put_u32le(&mut out[96..], 0);
    put_u32le(&mut out[100..], 0);
}

fn sc_stat_path(path: &[u8], _follow: bool, out: &mut [u8]) -> i32 {
    let mut st = plat::Stat64::default();
    if plat::wstat(path, &mut st) != 0 {
        return sc_err();
    }
    if st.st_size < 0 {
        return -LX_EOVERFLOW;
    }
    sc_fill_stat64(
        out,
        st.st_dev as u64,
        st.st_ino as u64,
        st.st_mode as u32,
        if st.st_nlink != 0 { st.st_nlink as u32 } else { 1 },
        0,
        0,
        st.st_rdev as u64,
        st.st_size,
        4096,
        (st.st_size + 511) / 512,
        st.st_atime,
        0,
        st.st_mtime,
        0,
        st.st_ctime,
        0,
    );
    0
}

fn sc_stat_fd(st: &State, fd: i32, out: &mut [u8]) -> i32 {
    let idx = match st.lookup(fd) {
        Some(i) => i,
        None => return -LX_EBADF,
    };
    let f = &st.fds[idx];
    if f.kind == FD_DIR {
        if let Some(d) = &f.dir {
            let path = d.borrow().path.clone();
            return sc_stat_path(&path, true, out);
        }
    }
    if f.kind == FD_SOCKET {
        sc_fill_stat64(out, 0, 0, 0o140000 | 0o777, 1, 0, 0, 0, 0, 4096, 0, 0, 0, 0, 0, 0, 0);
        return 0;
    }
    let mut s = plat::Stat64::default();
    if plat::fstat(f.hostfd, &mut s) != 0 {
        return sc_err();
    }
    sc_fill_stat64(
        out,
        s.st_dev as u64,
        s.st_ino as u64,
        s.st_mode as u32,
        if s.st_nlink != 0 { s.st_nlink as u32 } else { 1 },
        0,
        0,
        s.st_rdev as u64,
        s.st_size,
        4096,
        (s.st_size + 511) / 512,
        s.st_atime,
        0,
        s.st_mtime,
        0,
        s.st_ctime,
        0,
    );
    0
}

/* ------------------------------------------------------------------------- */
/* open / read / write / directories                                         */
/* ------------------------------------------------------------------------- */

const OPEN_ALLOWED: u32 = 3 | 64 | 128 | 256 | 512 | 1024 | 2048 | 32768 | 65536 | 131072 | 524288;

fn sc_open_host(path: &[u8], flags: u32, mode: u32) -> i32 {
    if (flags & !OPEN_ALLOWED) != 0 || (flags & 3) == 3 {
        plat::set_errno(LX_EINVAL);
        return -1;
    }
    let mut f = match flags & 3 {
        1 => plat::O_WRONLY,
        2 => plat::O_RDWR,
        _ => plat::O_RDONLY,
    };
    if flags & 64 != 0 {
        f |= plat::O_CREAT;
    }
    if flags & 128 != 0 {
        f |= plat::O_EXCL;
    }
    if flags & 512 != 0 {
        f |= plat::O_TRUNC;
    }
    if flags & 1024 != 0 {
        f |= plat::O_APPEND;
    }
    f |= plat::O_BINARY | plat::O_NOINHERIT;
    let fmode = plat::S_IREAD | if (mode & 0o222) != 0 { plat::S_IWRITE } else { 0 };
    plat::open_host(path, f, fmode)
}

fn sc_do_openat(st: &mut State, dirfd: i32, path: &[u8], flags: u32, mode: u32) -> i32 {
    if (flags & !OPEN_ALLOWED) != 0 || (flags & 3) == 3 {
        return -LX_EINVAL;
    }
    if path.is_empty() {
        return -LX_ENOENT;
    }
    let mut resolved = Vec::new();
    let r = sc_resolve_path(st, dirfd, path, &mut resolved);
    if r < 0 {
        return r;
    }
    let mut isdir = 0i32;
    let exists = plat::path_kind(&resolved, &mut isdir);
    if exists < 0 {
        return sc_err();
    }
    if exists == 1 && isdir != 0 {
        if (flags & 3) != 0 || (flags & 64) != 0 || (flags & 512) != 0 {
            return -LX_EISDIR;
        }
        let d = match sc_dir_new(&resolved) {
            Some(d) => d,
            None => return sc_err(),
        };
        let slot = st.install(0, FD_DIR, -1, flags as i32, Some(d));
        let slot = match slot {
            Some(s) => s,
            None => return -LX_EMFILE,
        };
        st.fds[slot].fdflags = if (flags & 524288) != 0 { 1 } else { 0 };
        return slot as i32;
    }
    if (flags & 65536) != 0 {
        return if exists == 1 { -LX_ENOTDIR } else { -LX_ENOENT };
    }
    let hfd = sc_open_host(&resolved, flags, mode);
    if hfd < 0 {
        return sc_err();
    }
    let slot = match st.install(0, FD_HOST, hfd, flags as i32, None) {
        Some(s) => s,
        None => {
            plat::close_fd(hfd);
            return -LX_EMFILE;
        }
    };
    st.fds[slot].fdflags = if (flags & 524288) != 0 { 1 } else { 0 };
    slot as i32
}

fn sc_do_read(
    st: &mut State,
    ob: &mut OutBuf,
    input: &mut InBuf,
    fd: i32,
    count: usize,
    data: &mut [u8],
    at_offset: bool,
    offset: i64,
) -> (i32, usize) {
    let idx = match st.lookup(fd) {
        Some(i) => i,
        None => return (-LX_EBADF, 0),
    };
    let count = count.min(SC_MAX_DATA);
    let kind = st.fds[idx].kind;
    if kind == FD_DIR {
        return (-LX_EISDIR, 0);
    }
    if kind == FD_SOCKET {
        if at_offset {
            return (-LX_ESPIPE, 0);
        }
        let sock = st.fds[idx].sock.as_ref().unwrap().clone();
        let res = sc_sock_rw(&sock, &mut data[..count], false);
        if res >= 0 {
            return (res, res as usize);
        }
        return (res, 0);
    }
    let n: i32;
    if kind == FD_HOST {
        let hfd = st.fds[idx].hostfd;
        if at_offset {
            let saved = plat::lseek64(hfd, 0, 1 /* SEEK_CUR */);
            if saved < 0 {
                return (sc_err(), 0);
            }
            if plat::lseek64(hfd, offset, 0 /* SEEK_SET */) < 0 {
                return (sc_err(), 0);
            }
            n = plat::read_fd(hfd, &mut data[..count]);
            plat::lseek64(hfd, saved, 0);
        } else if (st.fds[idx].flags & 2048) != 0 {
            match plat::read_fd_nonblock(hfd, &mut data[..count]) {
                Ok(Some(got)) => return (got as i32, got),
                Ok(None) => return (-LX_EAGAIN, 0),
                Err(e) => return (e, 0),
            }
        } else {
            n = plat::read_fd(hfd, &mut data[..count]);
        }
    } else if kind == FD_STDIN {
        if at_offset {
            return (-LX_ESPIPE, 0);
        }
        if ob.flush().is_err() {
            return (-LX_EIO, 0);
        }
        if (st.fds[idx].flags & 2048) != 0 && input.is_stdin() {
            match plat::read_fd_nonblock(0, &mut data[..count]) {
                Ok(Some(got)) => return (got as i32, got),
                Ok(None) => return (-LX_EAGAIN, 0),
                Err(e) => return (e, 0),
            }
        }
        match input.read_direct(&mut data[..count]) {
            Ok(got) => return (got as i32, got),
            Err(e) => {
                plat::set_errno(e.raw_os_error().unwrap_or(LX_EIO));
                return (sc_err(), 0);
            }
        }
    } else {
        return (-LX_EBADF, 0);
    }
    if n < 0 {
        return (sc_err(), 0);
    }
    (n, n as usize)
}

fn sc_do_write(
    st: &mut State,
    ob: &mut OutBuf,
    fd: i32,
    data: &[u8],
    at_offset: bool,
    offset: i64,
) -> i32 {
    let idx = match st.lookup(fd) {
        Some(i) => i,
        None => return -LX_EBADF,
    };
    let count = data.len().min(SC_MAX_DATA);
    let kind = st.fds[idx].kind;
    if kind == FD_DIR {
        return -LX_EBADF;
    }
    if kind == FD_SOCKET {
        if at_offset {
            return -LX_ESPIPE;
        }
        let sock = st.fds[idx].sock.as_ref().unwrap().clone();
        let mut tmp = data[..count].to_vec();
        return sc_sock_rw(&sock, &mut tmp, true);
    }
    if kind == FD_STDOUT {
        if at_offset {
            return -LX_ESPIPE;
        }
        if sc_ob_write(ob, &data[..count]).is_err() {
            return -LX_EIO;
        }
        return count as i32;
    }
    if kind == FD_STDERR {
        if at_offset {
            return -LX_ESPIPE;
        }
        if ob.flush().is_err() {
            return -LX_EIO;
        }
        let mut se = std::io::stderr();
        if se.write_all(&data[..count]).is_err() || se.flush().is_err() {
            return -LX_EIO;
        }
        return count as i32;
    }
    if kind == FD_STDIN {
        return -LX_EBADF;
    }
    if kind != FD_HOST {
        return -LX_EBADF;
    }
    let hfd = st.fds[idx].hostfd;
    let flags = st.fds[idx].flags;
    let n: i32;
    if at_offset {
        let saved = plat::lseek64(hfd, 0, 1);
        if saved < 0 {
            return sc_err();
        }
        if plat::lseek64(hfd, offset, 0) < 0 {
            return sc_err();
        }
        n = plat::write_fd(hfd, &data[..count]);
        plat::lseek64(hfd, saved, 0);
    } else {
        if (flags & 1024) != 0 {
            plat::lseek64(hfd, 0, 2 /* SEEK_END */);
        }
        n = plat::write_fd(hfd, &data[..count]);
    }
    if n < 0 {
        return sc_err();
    }
    n
}

fn sc_dup_to_slot(st: &mut State, src_idx: usize, slot: usize, cloexec: bool) -> i32 {
    let src_kind = st.fds[src_idx].kind;
    let src_flags = st.fds[src_idx].flags;
    let src_hostfd = st.fds[src_idx].hostfd;
    let mut newfd: i32 = -1;
    if src_kind == FD_HOST {
        newfd = plat::dup_fd(src_hostfd);
        if newfd < 0 {
            return -linux_errno(plat::errno());
        }
    }
    let dir = if src_kind == FD_DIR {
        st.fds[src_idx].dir.clone()
    } else {
        None
    };
    let sock = if src_kind == FD_SOCKET {
        st.fds[src_idx].sock.clone()
    } else {
        None
    };
    if st.fds[slot].kind != FD_FREE {
        st.release(slot);
    }
    st.fds[slot] = Fd {
        kind: src_kind,
        hostfd: if src_kind == FD_HOST { newfd } else { src_hostfd },
        flags: src_flags,
        fdflags: if cloexec { 1 } else { 0 },
        dir,
        sock,
    };
    slot as i32
}

fn sc_do_dup(st: &mut State, oldfd: i32, minfd: i32, cloexec: bool) -> i32 {
    let src_idx = match st.lookup(oldfd) {
        Some(i) => i,
        None => return -LX_EBADF,
    };
    let start = if minfd < 0 { 0 } else { minfd as usize };
    let mut slot = start;
    while slot < SC_MAX_FDS && st.fds[slot].kind != FD_FREE {
        slot += 1;
    }
    if slot >= SC_MAX_FDS {
        return -LX_EMFILE;
    }
    let newfd = sc_dup_to_slot(st, src_idx, slot, cloexec);
    if newfd < 0 {
        return newfd;
    }
    slot as i32
}

fn sc_do_dup3(st: &mut State, oldfd: i32, newfd: i32, flags: u32) -> i32 {
    if (flags & !524288) != 0 {
        return -LX_EINVAL;
    }
    if oldfd == newfd {
        return -LX_EINVAL;
    }
    if newfd < 0 || newfd >= SC_MAX_FDS as i32 {
        return -LX_EBADF;
    }
    let src_idx = match st.lookup(oldfd) {
        Some(i) => i,
        None => return -LX_EBADF,
    };
    let mut copy = st.fds[src_idx].clone();
    if copy.kind == FD_HOST {
        let h = plat::dup_fd(copy.hostfd);
        if h < 0 {
            return sc_err();
        }
        copy.hostfd = h;
    }
    let nslot = newfd as usize;
    if st.fds[nslot].kind != FD_FREE {
        st.release(nslot);
    }
    copy.fdflags = if (flags & 524288) != 0 { 1 } else { 0 };
    st.fds[nslot] = copy;
    newfd
}

fn sc_do_getdents(st: &mut State, fd: i32, count: usize) -> (i32, Vec<u8>) {
    let idx = match st.lookup(fd) {
        Some(i) => i,
        None => return (-LX_EBADF, Vec::new()),
    };
    if st.fds[idx].kind != FD_DIR || st.fds[idx].dir.is_none() {
        return (-LX_ENOTDIR, Vec::new());
    }
    if count == 0 {
        return (-LX_EINVAL, Vec::new());
    }
    let count = count.min(SC_MAX_DATA);
    let d = st.fds[idx].dir.as_ref().unwrap().clone();
    let mut dm = d.borrow_mut();
    if sc_dir_load(&mut dm) != 0 {
        return (sc_err(), Vec::new());
    }
    let mut out = vec![0u8; count];
    let mut used = 0usize;
    while dm.pos < dm.entries.len() {
        let e_ino = dm.entries[dm.pos].ino;
        let e_type = dm.entries[dm.pos].dtype;
        let e_name = dm.entries[dm.pos].name.clone();
        let nlen = e_name.len();
        let reclen = (19 + nlen + 1 + 7) & !7usize;
        if reclen > count - used {
            break;
        }
        let p = &mut out[used..used + reclen];
        let ino = if e_ino != 0 { e_ino } else { (dm.pos + 1) as u64 };
        put_u64le(p, ino);
        put_u64le(&mut p[8..], (dm.pos + 1) as u64);
        p[16] = (reclen & 255) as u8;
        p[17] = ((reclen >> 8) & 255) as u8;
        p[18] = e_type;
        p[19..19 + nlen].copy_from_slice(&e_name);
        p[19 + nlen] = 0;
        used += reclen;
        dm.pos += 1;
    }
    if used == 0 && dm.pos < dm.entries.len() {
        return (-LX_EINVAL, Vec::new());
    }
    out.truncate(used);
    (used as i32, out)
}

fn sc_do_llseek(st: &State, fd: i32, hi: u32, lo: u32, whence: i32) -> (i32, Option<u64>) {
    let idx = match st.lookup(fd) {
        Some(i) => i,
        None => return (-LX_EBADF, None),
    };
    if st.fds[idx].kind != FD_HOST {
        return (-LX_ESPIPE, None);
    }
    let off = (((hi as u64) << 32) | lo as u64) as i64;
    let res = plat::lseek64(st.fds[idx].hostfd, off, whence);
    if res < 0 {
        return (sc_err(), None);
    }
    (0, Some(res as u64))
}

fn sc_do_fcntl(st: &mut State, fd: i32, cmd: i32, arg: i64) -> i32 {
    let idx = match st.lookup(fd) {
        Some(i) => i,
        None => return -LX_EBADF,
    };
    match cmd {
        0 | 1030 => {
            if arg < 0 || arg >= SC_MAX_FDS as i64 {
                return -LX_EINVAL;
            }
            sc_do_dup(st, fd, arg as i32, cmd == 1030)
        }
        1 => st.fds[idx].fdflags,
        2 => {
            st.fds[idx].fdflags = (arg & 1) as i32;
            0
        }
        3 => {
            if st.fds[idx].kind == FD_SOCKET {
                st.fds[idx].sock.as_ref().unwrap().borrow().flags
            } else {
                st.fds[idx].flags
            }
        }
        4 => {
            if st.fds[idx].kind == FD_SOCKET {
                let sock = st.fds[idx].sock.as_ref().unwrap().clone();
                let native = sock.borrow().native;
                let err = sc_sock_nonblock(native, (arg & 2048) != 0);
                if err < 0 {
                    return err;
                }
                let mut sb = sock.borrow_mut();
                sb.flags = (sb.flags & !(1024 | 2048)) | (arg as i32 & (1024 | 2048));
            }
            st.fds[idx].flags = (st.fds[idx].flags & !(1024 | 2048)) | (arg as i32 & (1024 | 2048));
            0
        }
        _ => -LX_EINVAL,
    }
}

fn sc_do_pipe2(st: &mut State, flags: u32, out: &mut [u8]) -> i32 {
    if (flags & !(524288 | 2048)) != 0 {
        return -LX_EINVAL;
    }
    let mut fds = [0i32; 2];
    if plat::pipe_raw(&mut fds) != 0 {
        return sc_err();
    }
    let r1 = match st.install(0, FD_HOST, fds[0], 0, None) {
        Some(s) => s,
        None => {
            plat::close_fd(fds[0]);
            plat::close_fd(fds[1]);
            return -LX_EMFILE;
        }
    };
    let r2 = match st.install(0, FD_HOST, fds[1], 1 | (flags & 2048) as i32, None) {
        Some(s) => s,
        None => {
            st.release(r1);
            plat::close_fd(fds[1]);
            return -LX_EMFILE;
        }
    };
    if (flags & 524288) != 0 {
        st.fds[r1].fdflags = 1;
        st.fds[r2].fdflags = 1;
    }
    put_u32le(&mut out[0..], r1 as u32);
    put_u32le(&mut out[4..], r2 as u32);
    0
}

fn sc_do_chmod(
    st: &mut State,
    dirfd: i32,
    path: Option<&[u8]>,
    mode: u32,
    byfd: bool,
    flags: i32,
) -> i32 {
    if byfd {
        let idx = match st.lookup(dirfd) {
            Some(i) => i,
            None => return -LX_EBADF,
        };
        let kind = st.fds[idx].kind;
        if kind == FD_DIR && st.fds[idx].dir.is_some() {
            if flags != 0 {
                return -LX_EINVAL;
            }
            let m = mode & 0o7777;
            let p = st.fds[idx].dir.as_ref().unwrap().borrow().path.clone();
            if plat::wchmod(&p, plat::wchmod_mode(m)) != 0 {
                return sc_err();
            }
            return 0;
        }
        if kind != FD_HOST || flags != 0 {
            return -LX_EINVAL;
        }
        let m = mode & 0o7777;
        let w = match plat::osfhandle_path(st.fds[idx].hostfd) {
            Some(w) => w,
            None => return sc_err(),
        };
        let rc = unsafe { c_wchmod_raw(w.as_ptr(), plat::wchmod_mode(m)) };
        if rc != 0 {
            return sc_err();
        }
        return 0;
    }
    if (flags & !1) != 0 {
        return -LX_EINVAL;
    }
    let path = path.unwrap_or(&[]);
    if path.is_empty() {
        return -LX_ENOENT;
    }
    let mut resolved = Vec::new();
    let r = sc_resolve_path(st, dirfd, path, &mut resolved);
    if r < 0 {
        return r;
    }
    let m = mode & 0o7777;
    if plat::wchmod(&resolved, plat::wchmod_mode(m)) != 0 {
        return sc_err();
    }
    0
}

#[cfg(windows)]
unsafe extern "C" {
    #[link_name = "_wchmod"]
    fn c_wchmod_raw(path: *const u16, mode: std::os::raw::c_int) -> std::os::raw::c_int;
}

/* ------------------------------------------------------------------------- */
/* Dispatcher                                                                */
/* ------------------------------------------------------------------------- */

fn dispatch(
    ls: &mut LinuxIo,
    ob: &mut OutBuf,
    input: &mut InBuf,
    r: &ScReq,
    out: &mut [u8],
    outlen: &mut usize,
    has_out: &mut bool,
) -> i32 {
    *has_out = false;
    *outlen = 0;

    if (198..=212).contains(&r.nr) || r.nr == 242 {
        return sc_sock_dispatch(ls, r, out, outlen, has_out);
    }

    match r.nr {
        56 => {
            let path = match r.req_path(0) {
                Ok(p) => p,
                Err(e) => return e,
            };
            sc_do_openat(&mut ls.st, r.a0 as i32, path, r.a2, r.a3)
        }
        57 => {
            let fd = r.a0 as i32;
            match ls.st.lookup(fd) {
                Some(i) => {
                    ls.st.release(i);
                    0
                }
                None => -LX_EBADF,
            }
        }
        63 => {
            let mut data = vec![0u8; SC_MAX_REPLY];
            let (res, got) = sc_do_read(
                &mut ls.st,
                ob,
                input,
                r.a0 as i32,
                r.a2 as usize,
                &mut data,
                false,
                0,
            );
            if res >= 0 {
                *has_out = true;
                *outlen = got;
                out[..got].copy_from_slice(&data[..got]);
            }
            res
        }
        64 => {
            let p = match r.req_mem(0) {
                Ok(p) => p,
                Err(e) => return e,
            };
            if r.legacy && p.len() != r.a2 as usize {
                return -LX_EINVAL;
            }
            sc_do_write(&mut ls.st, ob, r.a0 as i32, p, false, 0)
        }
        62 => {
            let (res, val) = sc_do_llseek(&ls.st, r.a0 as i32, r.a1, r.a2, r.a4 as i32);
            if res == 0 {
                *has_out = true;
                *outlen = 8;
                put_u64le(out, val.unwrap_or(0));
            }
            res
        }
        67 => {
            let off = (((r.a4 as u64) << 32) | r.a3 as u64) as i64;
            let mut data = vec![0u8; SC_MAX_REPLY];
            let (res, got) = sc_do_read(
                &mut ls.st,
                ob,
                input,
                r.a0 as i32,
                r.a2 as usize,
                &mut data,
                true,
                off,
            );
            if res >= 0 {
                *has_out = true;
                *outlen = got;
                out[..got].copy_from_slice(&data[..got]);
            }
            res
        }
        68 => {
            let p = match r.req_mem(0) {
                Ok(p) => p,
                Err(e) => return e,
            };
            let off = (((r.a4 as u64) << 32) | r.a3 as u64) as i64;
            sc_do_write(&mut ls.st, ob, r.a0 as i32, p, true, off)
        }
        80 => {
            let res = sc_stat_fd(&ls.st, r.a0 as i32, out);
            if res == 0 {
                *has_out = true;
                *outlen = 104;
            }
            res
        }
        79 => {
            let path = match r.req_path(0) {
                Ok(p) => p,
                Err(e) => return e,
            };
            let res;
            if path.is_empty() && (r.a3 & 0x1000) != 0 {
                res = sc_stat_fd(&ls.st, r.a0 as i32, out);
            } else {
                if path.is_empty() {
                    return -LX_ENOENT;
                }
                let mut resolved = Vec::new();
                let v = sc_resolve_path(&ls.st, r.a0 as i32, path, &mut resolved);
                if v < 0 {
                    return v;
                }
                res = sc_stat_path(&resolved, (r.a3 & 0x100) == 0, out);
            }
            if res == 0 {
                *has_out = true;
                *outlen = 104;
            }
            res
        }
        17 => {
            let sz = r.a1;
            if sz == 0 {
                return -LX_EINVAL;
            }
            let sz = sz.min(SC_MAX_DATA as u32) as usize;
            let cwd = match plat::current_dir(sz) {
                Ok(v) => v,
                Err(e) => return e,
            };
            let len = cwd.len();
            if len + 1 > sz {
                return -LX_ERANGE;
            }
            out[..len].copy_from_slice(&cwd);
            out[len] = 0;
            *has_out = true;
            *outlen = len + 1;
            (len + 1) as i32
        }
        49 => {
            let path = match r.req_path(0) {
                Ok(p) => p,
                Err(e) => return e,
            };
            let mut resolved = Vec::new();
            let v = sc_resolve_path(&ls.st, -100, path, &mut resolved);
            if v < 0 {
                return v;
            }
            if plat::wchdir(&resolved) != 0 {
                return sc_err();
            }
            0
        }
        50 => {
            let idx = match ls.st.lookup(r.a0 as i32) {
                Some(i) => i,
                None => return -LX_EBADF,
            };
            if ls.st.fds[idx].kind != FD_DIR || ls.st.fds[idx].dir.is_none() {
                return -LX_ENOTDIR;
            }
            let p = ls.st.fds[idx].dir.as_ref().unwrap().borrow().path.clone();
            if plat::wchdir(&p) != 0 {
                return sc_err();
            }
            0
        }
        34 => {
            let path = match r.req_path(0) {
                Ok(p) => p,
                Err(e) => return e,
            };
            if path.is_empty() {
                return -LX_ENOENT;
            }
            let mut resolved = Vec::new();
            let v = sc_resolve_path(&ls.st, r.a0 as i32, path, &mut resolved);
            if v < 0 {
                return v;
            }
            if plat::wmkdir(&resolved) != 0 {
                return sc_err();
            }
            0
        }
        35 => {
            let path = match r.req_path(0) {
                Ok(p) => p,
                Err(e) => return e,
            };
            if (r.a2 & !0x200) != 0 {
                return -LX_EINVAL;
            }
            if path.is_empty() {
                return -LX_ENOENT;
            }
            let mut resolved = Vec::new();
            let v = sc_resolve_path(&ls.st, r.a0 as i32, path, &mut resolved);
            if v < 0 {
                return v;
            }
            let is_dir = (r.a2 & 0x200) != 0;
            let ok = if is_dir {
                plat::remove_dir(&resolved)
            } else {
                plat::remove_file(&resolved)
            };
            if !ok {
                let e = unsafe { windows_sys::Win32::Foundation::GetLastError() };
                if !is_dir && e == windows_sys::Win32::Foundation::ERROR_ACCESS_DENIED {
                    let mut d = 0i32;
                    if plat::path_kind(&resolved, &mut d) > 0 && d != 0 {
                        return -LX_EISDIR;
                    }
                }
                plat::win_fail(e);
                return sc_err();
            }
            0
        }
        38 | 276 => {
            let oldp = match r.req_path(0) {
                Ok(p) => p,
                Err(e) => return e,
            };
            let newp = match r.req_path(1) {
                Ok(p) => p,
                Err(e) => return e,
            };
            if r.nr == 276 && r.a4 != 0 && (r.a4 & !1) != 0 {
                return -LX_EINVAL;
            }
            if oldp.is_empty() || newp.is_empty() {
                return -LX_ENOENT;
            }
            let mut oldr = Vec::new();
            let mut newr = Vec::new();
            let v = sc_resolve_path(&ls.st, r.a0 as i32, oldp, &mut oldr);
            if v < 0 {
                return v;
            }
            let v2 = sc_resolve_path(&ls.st, r.a2 as i32, newp, &mut newr);
            if v2 < 0 {
                return v2;
            }
            let noreplace = r.nr == 276 && (r.a4 & 1) != 0;
            if noreplace {
                let mut d = 0i32;
                if plat::path_kind(&newr, &mut d) > 0 {
                    return -LX_EEXIST;
                }
            }
            if !plat::move_file(&oldr, &newr, noreplace) {
                return sc_err();
            }
            0
        }
        36 => {
            let target = match r.req_path(0) {
                Ok(p) => p,
                Err(e) => return e,
            };
            let linkp = match r.req_path(1) {
                Ok(p) => p,
                Err(e) => return e,
            };
            if linkp.is_empty() {
                return -LX_ENOENT;
            }
            let mut resolved = Vec::new();
            let v = sc_resolve_path(&ls.st, r.a1 as i32, linkp, &mut resolved);
            if v < 0 {
                return v;
            }
            if !plat::symlink(target, &resolved) {
                return sc_err();
            }
            0
        }
        37 => {
            if (r.a4 & !0x400) != 0 {
                return -LX_EINVAL;
            }
            let oldp = match r.req_path(0) {
                Ok(p) => p,
                Err(e) => return e,
            };
            let newp = match r.req_path(1) {
                Ok(p) => p,
                Err(e) => return e,
            };
            if oldp.is_empty() || newp.is_empty() {
                return -LX_ENOENT;
            }
            let mut oldr = Vec::new();
            let mut newr = Vec::new();
            let v = sc_resolve_path(&ls.st, r.a0 as i32, oldp, &mut oldr);
            if v < 0 {
                return v;
            }
            let v = sc_resolve_path(&ls.st, r.a2 as i32, newp, &mut newr);
            if v < 0 {
                return v;
            }
            if !plat::hardlink(&oldr, &newr) {
                return sc_err();
            }
            0
        }
        78 => {
            let path = match r.req_path(0) {
                Ok(p) => p,
                Err(e) => return e,
            };
            let cap = r.a3.min(SC_MAX_DATA as u32) as usize;
            if cap == 0 {
                return -LX_EINVAL;
            }
            if path.is_empty() {
                return -LX_ENOENT;
            }
            let mut resolved = Vec::new();
            let v = sc_resolve_path(&ls.st, r.a0 as i32, path, &mut resolved);
            if v < 0 {
                return v;
            }
            match plat::readlink(&resolved, cap) {
                Ok(u) => {
                    let n = u.len();
                    out[..n].copy_from_slice(&u);
                    *has_out = true;
                    *outlen = n;
                    n as i32
                }
                Err(e) => e,
            }
        }
        23 => sc_do_dup(&mut ls.st, r.a0 as i32, 0, false),
        24 => sc_do_dup3(&mut ls.st, r.a0 as i32, r.a1 as i32, r.a2),
        25 => sc_do_fcntl(&mut ls.st, r.a0 as i32, r.a1 as i32, (r.a2 as i32) as i64),
        59 => {
            let res = sc_do_pipe2(&mut ls.st, r.a1, out);
            if res == 0 {
                *has_out = true;
                *outlen = 8;
            }
            res
        }
        61 => {
            let (res, data) = sc_do_getdents(&mut ls.st, r.a0 as i32, r.a2 as usize);
            if res >= 0 {
                let n = data.len();
                out[..n].copy_from_slice(&data);
                *has_out = true;
                *outlen = n;
            }
            res
        }
        81 => 0,
        82 | 83 => {
            let idx = match ls.st.lookup(r.a0 as i32) {
                Some(i) => i,
                None => return -LX_EBADF,
            };
            let kind = ls.st.fds[idx].kind;
            if kind == FD_DIR {
                return 0;
            }
            if kind != FD_HOST {
                return -LX_EINVAL;
            }
            if plat::commit(ls.st.fds[idx].hostfd) != 0 {
                return sc_err();
            }
            0
        }
        45 => {
            let path = match r.req_path(0) {
                Ok(p) => p,
                Err(e) => return e,
            };
            let len = (((r.a2 as u64) << 32) | r.a1 as u64) as i64;
            if path.is_empty() {
                return -LX_ENOENT;
            }
            let mut resolved = Vec::new();
            let v = sc_resolve_path(&ls.st, -100, path, &mut resolved);
            if v < 0 {
                return v;
            }
            let w = match plat::widen(&resolved) {
                Some(w) => w,
                None => return sc_err(),
            };
            let fd = unsafe {
                c_wopen_raw(w.as_ptr(), plat::O_RDWR | plat::O_BINARY, plat::S_IREAD | plat::S_IWRITE)
            };
            if fd < 0 {
                return sc_err();
            }
            if plat::chsize_s(fd, len) != 0 {
                let e = plat::errno();
                plat::close_fd(fd);
                plat::set_errno(e);
                return sc_err();
            }
            plat::close_fd(fd);
            0
        }
        46 => {
            let idx = match ls.st.lookup(r.a0 as i32) {
                Some(i) => i,
                None => return -LX_EBADF,
            };
            let len = (((r.a2 as u64) << 32) | r.a1 as u64) as i64;
            if ls.st.fds[idx].kind != FD_HOST {
                return -LX_EINVAL;
            }
            if plat::chsize_s(ls.st.fds[idx].hostfd, len) != 0 {
                return sc_err();
            }
            0
        }
        52 => sc_do_chmod(&mut ls.st, r.a0 as i32, None, r.a1, true, 0),
        53 | 452 => {
            let path = match r.req_path(0) {
                Ok(p) => p,
                Err(e) => return e,
            };
            let flags = if r.nr == 452 { r.a3 as i32 } else { 0 };
            sc_do_chmod(&mut ls.st, r.a0 as i32, Some(path), r.a2, false, flags)
        }
        55 => {
            let idx = match ls.st.lookup(r.a0 as i32) {
                Some(i) => i,
                None => return -LX_EBADF,
            };
            if r.a1 == 0xffffffff && r.a2 == 0xffffffff {
                return 0;
            }
            let _ = idx;
            -LX_ENOSYS
        }
        54 => {
            let path = match r.req_path(0) {
                Ok(p) => p,
                Err(e) => return e,
            };
            if (r.a4 & !(0x100 | 0x1000)) != 0 {
                return -LX_EINVAL;
            }
            if r.a2 == 0xffffffff && r.a3 == 0xffffffff && (path.is_empty() || (r.a4 & 0x1000) != 0) {
                return 0;
            }
            if path.is_empty() {
                return -LX_ENOENT;
            }
            let mut resolved = Vec::new();
            let v = sc_resolve_path(&ls.st, r.a0 as i32, path, &mut resolved);
            if v < 0 {
                return v;
            }
            if r.a2 == 0xffffffff && r.a3 == 0xffffffff {
                return 0;
            }
            -LX_ENOSYS
        }
        29 => {
            if ls.st.lookup(r.a0 as i32).is_none() {
                return -LX_EBADF;
            }
            -LX_ENOTTY
        }
        166 => {
            let old = ls.st.umask_val;
            ls.st.umask_val = r.a0 & 0o777;
            old as i32
        }
        48 | 439 => {
            let path = match r.req_path(0) {
                Ok(p) => p,
                Err(e) => return e,
            };
            let flags = if r.nr == 439 { r.a3 } else { 0 };
            if (flags & !(0x1000 | 0x200 | 0x100)) != 0 {
                return -LX_EINVAL;
            }
            let mut resolved = Vec::new();
            if path.is_empty() {
                if (flags & 0x1000) == 0 {
                    return -LX_ENOENT;
                }
            } else {
                let v = sc_resolve_path(&ls.st, r.a0 as i32, path, &mut resolved);
                if v < 0 {
                    return v;
                }
            }
            if path.is_empty() || (flags & 0x1000) != 0 {
                if ls.st.lookup(r.a0 as i32).is_none() {
                    return -LX_EBADF;
                }
                if (flags & 0x1000) == 0 {
                    return -LX_ENOENT;
                }
                return 0;
            }
            let mut isdir = 0i32;
            let ex = plat::path_kind(&resolved, &mut isdir);
            if ex < 0 {
                return sc_err();
            }
            if ex == 0 {
                return -LX_ENOENT;
            }
            if (r.a2 & 2) != 0 {
                if let Some(w) = plat::widen(&resolved) {
                    let a = unsafe {
                        windows_sys::Win32::Storage::FileSystem::GetFileAttributesW(w.as_ptr())
                    };
                    if a != windows_sys::Win32::Storage::FileSystem::INVALID_FILE_ATTRIBUTES
                        && (a & windows_sys::Win32::Storage::FileSystem::FILE_ATTRIBUTE_READONLY)
                            != 0
                    {
                        return -LX_EACCES;
                    }
                }
            }
            0
        }
        101 => {
            let p = match r.req_mem(0) {
                Ok(p) => p,
                Err(e) => return e,
            };
            if p.len() != 8 {
                return -LX_EINVAL;
            }
            let sec = get_u32le(&p[0..4]) as i32 as i64;
            let nsec = get_u32le(&p[4..8]) as i32 as i64;
            if sec < 0 || nsec < 0 || nsec >= 1_000_000_000 {
                return -LX_EINVAL;
            }
            let ms = sec as u64 * 1000 + (nsec as u64 + 999999) / 1000000;
            if ms > 0 {
                plat::sleep_ms(ms);
            }
            0
        }
        113 | 114 => {
            let clk = r.a0;
            let (mut sec, mut nsec) = if clk == 0 || clk == 5 || clk == 8 {
                plat::now_realtime()
            } else if clk == 1 || clk == 4 || clk == 6 || clk == 7 || clk == 9 {
                plat::now_monotonic()
            } else {
                return -LX_EINVAL;
            };
            if r.nr == 114 {
                sec = 0;
                nsec = if clk == 6 { 1000000 } else { 1 };
            }
            if r.nr == 114 && r.a1 == 0 {
                return 0;
            }
            put_u32le(&mut out[0..], (sec as i32) as u32);
            put_u32le(&mut out[4..], (nsec as i32) as u32);
            *has_out = true;
            *outlen = 8;
            0
        }
        169 => {
            let (sec, nsec) = plat::now_realtime();
            put_u32le(&mut out[0..], (sec as i32) as u32);
            put_u32le(&mut out[4..], ((nsec / 1000) as i32) as u32);
            *has_out = true;
            *outlen = 8;
            0
        }
        160 => {
            for b in out[..390].iter_mut() {
                *b = 0;
            }
            let mut put = |o: usize, s: &[u8]| {
                for (i, &c) in s.iter().enumerate() {
                    out[o + i] = c;
                }
            };
            put(0, b"Linux");
            put(65, b"bfvmn");
            put(130, b"6.6.0-bfvmn");
            put(195, b"#1 bfvmn");
            put(260, b"riscv32");
            put(325, b"(none)");
            *has_out = true;
            *outlen = 390;
            0
        }
        278 => {
            let n = r.a1.min(SC_MAX_DATA as u32) as usize;
            if (r.a2 & !7) != 0 {
                return -LX_EINVAL;
            }
            if n > 0 && !plat::random_fill(&mut out[..n]) {
                return -LX_EIO;
            }
            *has_out = true;
            *outlen = n;
            n as i32
        }
        172 => plat::getpid(),
        173 => 0,
        174 | 175 | 176 | 177 => 0,
        178 => plat::getpid(),
        96 => plat::getpid(),
        124 => {
            plat::sched_yield();
            0
        }
        _ => -LX_ENOSYS,
    }
}

#[cfg(windows)]
unsafe extern "C" {
    #[link_name = "_wopen"]
    fn c_wopen_raw(
        path: *const u16,
        oflag: std::os::raw::c_int,
        mode: std::os::raw::c_int,
    ) -> std::os::raw::c_int;
}

/* ------------------------------------------------------------------------- */
/* Transport                                                                 */
/* ------------------------------------------------------------------------- */

fn sc_name(nr: u32) -> &'static str {
    match nr {
        17 => "getcwd",
        23 => "dup",
        24 => "dup3",
        25 => "fcntl",
        29 => "ioctl",
        34 => "mkdirat",
        35 => "unlinkat",
        36 => "symlinkat",
        37 => "linkat",
        38 => "renameat",
        45 => "truncate",
        46 => "ftruncate",
        48 => "faccessat",
        49 => "chdir",
        50 => "fchdir",
        52 => "fchmod",
        53 => "fchmodat",
        54 => "fchownat",
        55 => "fchown",
        56 => "openat",
        57 => "close",
        59 => "pipe2",
        61 => "getdents64",
        62 => "llseek",
        63 => "read",
        64 => "write",
        67 => "pread64",
        68 => "pwrite64",
        78 => "readlinkat",
        79 => "newfstatat",
        80 => "fstat",
        81 => "sync",
        82 => "fsync",
        83 => "fdatasync",
        93 => "exit",
        94 => "exit_group",
        96 => "set_tid_address",
        101 => "nanosleep",
        113 => "clock_gettime",
        114 => "clock_getres",
        124 => "sched_yield",
        160 => "uname",
        166 => "umask",
        169 => "gettimeofday",
        172 => "getpid",
        173 => "getppid",
        174 => "getuid",
        175 => "geteuid",
        176 => "getgid",
        177 => "getegid",
        178 => "gettid",
        198 => "socket",
        199 => "socketpair",
        200 => "bind",
        201 => "listen",
        202 => "accept",
        203 => "connect",
        204 => "getsockname",
        205 => "getpeername",
        206 => "sendto",
        207 => "recvfrom",
        208 => "setsockopt",
        209 => "getsockopt",
        210 => "shutdown",
        211 => "sendmsg",
        212 => "recvmsg",
        242 => "accept4",
        276 => "renameat2",
        278 => "getrandom",
        439 => "faccessat2",
        452 => "fchmodat2",
        _ => "unknown",
    }
}

fn trace_frame(ls: &LinuxIo) {
    let mut line: Vec<u8> = Vec::with_capacity(ls.st.frame_len * 2 + 64);
    line.extend_from_slice(b"[bfr:syscall] > ");
    for &c in &ls.st.frame[..ls.st.frame_len] {
        if c == b'\\' {
            line.extend_from_slice(b"\\\\");
        } else if (32..=126).contains(&c) {
            line.push(c);
        } else {
            let hex = b"0123456789abcdef";
            line.extend_from_slice(&[b'\\', b'x', hex[(c >> 4) as usize], hex[(c & 15) as usize]]);
        }
    }
    if ls.st.overflow {
        line.extend_from_slice(b" [truncated]");
    }
    line.extend_from_slice(b"\\n\n");
    let mut se = std::io::stderr();
    let _ = se.write_all(&line);
    let _ = se.flush();
}

fn trace_quoted(out: &mut Vec<u8>, bytes: &[u8]) {
    let hex = b"0123456789abcdef";
    out.push(b'"');
    for &c in bytes {
        if c == b'\\' || c == b'"' {
            out.push(b'\\');
            out.push(c);
        } else if (32..=126).contains(&c) {
            out.push(c);
        } else {
            out.extend_from_slice(&[b'\\', b'x', hex[(c >> 4) as usize], hex[(c & 15) as usize]]);
        }
    }
    out.push(b'"');
}

fn trace_text(s: &str) {
    let mut se = std::io::stderr();
    let _ = se.write_all(s.as_bytes());
    let _ = se.flush();
}

fn sc_reply_hex_result(reply: &mut [u8], value: i32) {
    let v = value as u32;
    let hex = b"0123456789abcdef";
    for i in 0..8 {
        reply[i] = hex[((v >> (4 * (7 - i))) & 15) as usize];
    }
}

fn sc_reply1(ls: &mut LinuxIo, value: i32, data: Option<&[u8]>) {
    let n = data.map(|d| d.len()).unwrap_or(0);
    let mut buf = vec![0u8; 8 + 2 * n];
    sc_reply_hex_result(&mut buf, value);
    if let Some(d) = data {
        let hex = b"0123456789abcdef";
        for (i, &b) in d.iter().enumerate() {
            buf[8 + 2 * i] = hex[(b >> 4) as usize];
            buf[9 + 2 * i] = hex[(b & 15) as usize];
        }
    }
    ls.reply = buf;
    ls.reply_pos = 0;
    ls.reply_len = 8 + 2 * n;
    if ls.trace {
        let mut line = format!("[bfr:syscall] < result={} wire=", value).into_bytes();
        line.extend_from_slice(&ls.reply[..ls.reply_len]);
        line.push(b'\n');
        let mut se = std::io::stderr();
        let _ = se.write_all(&line);
        let _ = se.flush();
    }
}

fn sc_reply2(ls: &mut LinuxIo, value: i32, data: Option<&[u8]>) {
    let mut buf = vec![0u8; 8];
    sc_reply_hex_result(&mut buf, value);
    if let Some(d) = data {
        buf.push(b':');
        let hex = b"0123456789abcdef";
        for &b in d {
            buf.push(hex[(b >> 4) as usize]);
            buf.push(hex[(b & 15) as usize]);
        }
    }
    ls.reply_len = buf.len();
    ls.reply = buf;
    ls.reply_pos = 0;
    if ls.trace {
        let mut line = format!("[bfr:syscall] < result={} wire=", value).into_bytes();
        line.extend_from_slice(&ls.reply[..ls.reply_len]);
        line.push(b'\n');
        let mut se = std::io::stderr();
        let _ = se.write_all(&line);
        let _ = se.flush();
    }
}

fn sc_reply_init(ls: &mut LinuxIo) {
    ls.reply = ls.init_reply.clone();
    ls.reply_pos = 0;
    ls.reply_len = ls.reply.len();
    if ls.trace {
        let mut line = b"[bfr:syscall] < BFSC_INIT".to_vec();
        let r = &ls.init_reply;
        if r.len() >= 8 && &r[..4] == b"BFI1" {
            let argc = u32::from_le_bytes([r[4], r[5], r[6], r[7]]);
            line.extend_from_slice(format!(" argc={}", argc).as_bytes());
            let mut pos = 8usize;
            let mut shown = 0u32;
            for i in 0..argc {
                if pos + 4 > r.len() {
                    break;
                }
                let len = u32::from_le_bytes([r[pos], r[pos + 1], r[pos + 2], r[pos + 3]]) as usize;
                pos += 4;
                if pos + len > r.len() {
                    break;
                }
                line.extend_from_slice(if i == 0 { b" argv=[" } else { b", " });
                trace_quoted(&mut line, &r[pos..pos + len]);
                pos += len;
                shown += 1;
            }
            if shown > 0 {
                line.push(b']');
            }
        }
        line.extend_from_slice(format!(" reply_bytes={} wire=", ls.reply_len).as_bytes());
        let hex = b"0123456789abcdef";
        for &b in &ls.reply {
            line.push(hex[(b >> 4) as usize]);
            line.push(hex[(b & 15) as usize]);
        }
        line.push(b'\n');
        let mut se = std::io::stderr();
        let _ = se.write_all(&line);
        let _ = se.flush();
    }
}

fn sc_do_exit(ls: &mut LinuxIo, status: u32) {
    ls.exited = true;
    ls.exit_status = (status & 255) as i32;
    ls.reply_len = 0;
    ls.reply_pos = 0;
    if ls.trace {
        trace_text(&format!(
            "[bfr:syscall] < exit status={} (no reply)\n",
            ls.exit_status
        ));
    }
}

fn sc_execute(ls: &mut LinuxIo, ob: &mut OutBuf, input: &mut InBuf) {
    let mut out = vec![0u8; SC_MAX_REPLY + 1];
    let mut outlen = 0usize;
    let mut has_out = false;

    if ls.st.overflow {
        sc_reply1(ls, -LX_EINVAL, None);
        return;
    }
    let frame_len = ls.st.frame_len;
    if frame_len == 10 && &ls.st.frame[..10] == b"\x1eBFSC_INIT" {
        if ls.trace {
            trace_text("[bfr:syscall]   BFSC_INIT\n");
        }
        sc_reply_init(ls);
        return;
    }
    if frame_len >= 64 && &ls.st.frame[..7] == b"\x1eBFSC2 " {
        if ls.st.frame[63] != b':' {
            sc_reply2(ls, -LX_EINVAL, None);
            return;
        }
        let mut ok = true;
        let f = &ls.st.frame;
        let nr = sc_u32(&f[7..], &mut ok);
        let a0 = sc_u32(&f[15..], &mut ok);
        let a1 = sc_u32(&f[23..], &mut ok);
        let a2 = sc_u32(&f[31..], &mut ok);
        let a3 = sc_u32(&f[39..], &mut ok);
        let a4 = sc_u32(&f[47..], &mut ok);
        let a5 = sc_u32(&f[55..], &mut ok);
        if !ok {
            sc_reply2(ls, -LX_EINVAL, None);
            return;
        }
        if ls.trace {
            trace_text(&format!(
                "[bfr:syscall]   {} nr={} a0=0x{:08x} a1=0x{:08x} a2=0x{:08x} a3=0x{:08x} a4=0x{:08x} a5=0x{:08x}\n",
                sc_name(nr), nr, a0, a1, a2, a3, a4, a5
            ));
        }
        if (nr == 93 || nr == 94) && frame_len != 64 {
            sc_reply2(ls, -LX_EINVAL, None);
            return;
        }
        let rest_len = frame_len - 64;
        let data_size = SC_MAX_PAYLOAD + SC_MAX_IN + 1;
        let mut blobs: Vec<Vec<u8>> = Vec::new();
        let mut used = 0usize;
        let mut pos = 0usize;
        let mut seg = 0usize;
        let mut err = false;
        while rest_len > 0 && pos < rest_len {
            let start = pos;
            while pos < rest_len && f[64 + pos] != b':' {
                pos += 1;
            }
            let slen = pos - start;
            if (slen & 1) != 0
                || slen / 2 > SC_MAX_DATA
                || seg >= SC_MAX_IN
                || used + slen / 2 + 1 > data_size
            {
                err = true;
                break;
            }
            let mut blob = vec![0u8; slen / 2];
            if sc_hex_bytes(&f[64 + start..64 + pos], &mut blob) != 0 {
                err = true;
                break;
            }
            used += blob.len() + 1;
            blobs.push(blob);
            seg += 1;
            if pos >= rest_len {
                break;
            }
            pos += 1; // skip ':'
            if pos == rest_len {
                if seg >= SC_MAX_IN || used + 1 > data_size {
                    err = true;
                    break;
                }
                blobs.push(Vec::new());
                seg += 1;
                break;
            }
        }
        if err {
            sc_reply2(ls, -LX_EINVAL, None);
            return;
        }
        let req = ScReq {
            nr,
            a0,
            a1,
            a2,
            a3,
            a4,
            a5,
            in_blobs: blobs,
            legacy: false,
        };
        if nr == 93 || nr == 94 {
            if seg != 0 {
                sc_reply2(ls, -LX_EINVAL, None);
                return;
            }
            sc_do_exit(ls, req.a0);
            return;
        }
        let result = dispatch(ls, ob, input, &req, &mut out, &mut outlen, &mut has_out);
        let data = if has_out && result >= 0 {
            Some(&out[..outlen])
        } else {
            None
        };
        sc_reply2(ls, result, data);
        return;
    }

    /* ---- BFSC1 (legacy) ---- */
    if frame_len < 40 || &ls.st.frame[..7] != b"\x1eBFSC1 " || ls.st.frame[39] != b':' {
        sc_reply1(ls, -LX_EINVAL, None);
        return;
    }
    let f = &ls.st.frame;
    let mut ok = true;
    let nr = sc_u32(&f[7..], &mut ok);
    let a0 = sc_u32(&f[15..], &mut ok);
    let a2 = sc_u32(&f[23..], &mut ok);
    let a3 = sc_u32(&f[31..], &mut ok);
    if !ok || ((frame_len - 40) & 1) != 0 {
        sc_reply1(ls, -LX_EINVAL, None);
        return;
    }
    let payload = frame_len - 40;
    let plen = payload / 2;
    if plen > SC_MAX_DATA {
        sc_reply1(ls, -LX_EINVAL, None);
        return;
    }
    let mut data = vec![0u8; plen];
    if sc_hex_bytes(&f[40..], &mut data) != 0 {
        sc_reply1(ls, -LX_EINVAL, None);
        return;
    }
    if ls.trace {
        trace_text(&format!(
            "[bfr:syscall]   {} nr={} a0=0x{:08x} a2=0x{:08x} a3=0x{:08x} payload_bytes={}\n",
            sc_name(nr), nr, a0, a2, a3, plen
        ));
    }
    if nr == 93 || nr == 94 {
        if plen != 0 {
            sc_reply1(ls, -LX_EINVAL, None);
            return;
        }
        sc_do_exit(ls, a0);
        return;
    }
    let mut blobs: Vec<Vec<u8>> = Vec::new();
    if nr == 56 {
        if data.contains(&0) {
            sc_reply1(ls, -LX_EINVAL, None);
            return;
        }
        blobs.push(data);
    } else if nr == 57 || nr == 172 {
        if plen != 0 {
            sc_reply1(ls, -LX_EINVAL, None);
            return;
        }
    } else if nr == 63 {
        if plen != 0 || a2 > SC_MAX_DATA as u32 {
            sc_reply1(ls, -LX_EINVAL, None);
            return;
        }
    } else if nr == 64 {
        if plen as u32 != a2 || a2 > SC_MAX_DATA as u32 {
            sc_reply1(ls, -LX_EINVAL, None);
            return;
        }
        blobs.push(data);
    }
    let req = ScReq {
        nr,
        a0,
        a1: 0,
        a2,
        a3,
        a4: 0,
        a5: 0,
        in_blobs: blobs,
        legacy: true,
    };
    let result = dispatch(ls, ob, input, &req, &mut out, &mut outlen, &mut has_out);
    let data_out = if nr == 63 && result > 0 {
        Some(&out[..outlen])
    } else {
        None
    };
    sc_reply1(ls, result, data_out);
}

pub fn out_byte(ls: &mut LinuxIo, ob: &mut OutBuf, input: &mut InBuf, b: u8) -> io::Result<()> {
    if !ls.st.collecting {
        if b != 0x1e {
            return sc_ob_write(ob, &[b]);
        }
        ls.st.collecting = true;
        ls.st.frame_len = 0;
        ls.st.overflow = false;
        ls.st.frame.clear();
    }
    if ls.st.frame_len < SC_FRAME_SIZE {
        ls.st.frame.push(b);
        ls.st.frame_len += 1;
    } else {
        ls.st.overflow = true;
    }
    if b == b'\n' {
        if !ls.st.overflow && ls.st.frame_len > 0 {
            ls.st.frame_len -= 1;
        }
        if ls.trace {
            trace_frame(ls);
        }
        sc_execute(ls, ob, input);
        ls.st.collecting = false;
    }
    Ok(())
}

pub fn close(ls: &mut LinuxIo) {
    for i in 0..SC_MAX_FDS {
        if ls.st.fds[i].kind != FD_FREE {
            ls.st.release(i);
        }
    }
    if ls.st.sockets_initialized {
        unsafe {
            windows_sys::Win32::Networking::WinSock::WSACleanup();
        }
        ls.st.sockets_initialized = false;
    }
}

/* ------------------------------------------------------------------------- */
/* Sockets                                                                   */
/* ------------------------------------------------------------------------- */

#[repr(C, align(8))]
#[derive(Clone, Copy)]
struct SockStorage {
    data: [u8; 128],
}

impl SockStorage {
    fn zero() -> SockStorage {
        SockStorage { data: [0u8; 128] }
    }
}

pub struct Socket {
    native: usize,
    family: i32,
    flags: i32,
}

impl Drop for Socket {
    fn drop(&mut self) {
        socks::close_native(self.native);
    }
}

fn sc_sock_rw(sock: &Rc<RefCell<Socket>>, buf: &mut [u8], writing: bool) -> i32 {
    socks::rw(sock, buf, writing)
}

fn sc_sock_nonblock(native: usize, enabled: bool) -> i32 {
    socks::nonblock(native, enabled)
}

fn sc_sock_dispatch(
    ls: &mut LinuxIo,
    r: &ScReq,
    out: &mut [u8],
    outlen: &mut usize,
    has_out: &mut bool,
) -> i32 {
    socks::dispatch(ls, r, out, outlen, has_out)
}

#[cfg(windows)]
mod socks {
    use super::*;
    use windows_sys::Win32::Networking::WinSock::{
        accept, bind, closesocket, connect, getpeername, getsockname, getsockopt, ioctlsocket,
        listen, recv, recvfrom, send, sendto, setsockopt, shutdown, socket, WSABUF,
        WSAGetLastError, WSADATA, WSARecvFrom, WSAStartup, AF_INET, AF_INET6, AF_UNSPEC, FIONBIO,
        INVALID_SOCKET, IPPROTO_IPV6, IPPROTO_TCP, IPV6_V6ONLY, MSG_DONTROUTE, MSG_OOB, MSG_PEEK,
        MSG_WAITALL, SOCKADDR, SOCK_DGRAM, SOCK_STREAM, SOCKET_ERROR, SOL_SOCKET,
        SO_ACCEPTCONN, SO_BROADCAST, SO_DEBUG, SO_DONTROUTE, SO_ERROR, SO_KEEPALIVE, SO_LINGER,
        SO_OOBINLINE, SO_RCVBUF, SO_RCVLOWAT, SO_RCVTIMEO, SO_REUSEADDR, SO_SNDBUF, SO_SNDLOWAT,
        SO_SNDTIMEO, SO_TYPE, TCP_NODELAY, WSAEACCES, WSAEADDRINUSE, WSAEADDRNOTAVAIL, WSAEAFNOSUPPORT,
        WSAEALREADY, WSAEBADF, WSAECONNABORTED, WSAECONNREFUSED, WSAECONNRESET, WSAEDESTADDRREQ,
        WSAEFAULT, WSAEHOSTUNREACH, WSAEINPROGRESS, WSAEINTR, WSAEINVAL, WSAEISCONN, WSAEMFILE,
        WSAEMSGSIZE, WSAENETDOWN, WSAENETRESET, WSAENETUNREACH, WSAENOBUFS, WSAENOPROTOOPT,
        WSAENOTCONN, WSAENOTSOCK, WSAEOPNOTSUPP, WSAEPROTONOSUPPORT, WSAEPROTOTYPE, WSAESHUTDOWN,
        WSAESOCKTNOSUPPORT, WSAETIMEDOUT, WSAEWOULDBLOCK,
    };

    const HOST_AF_INET: u16 = AF_INET;
    const HOST_AF_INET6: u16 = AF_INET6;
    const HOST_AF_UNSPEC: u16 = AF_UNSPEC;

    pub fn close_native(native: usize) {
        unsafe {
            closesocket(native);
        }
    }

    fn error_code(e: i32) -> i32 {
        match e {
            WSAEINTR => LX_EINTR,
            WSAEOPNOTSUPP => LX_ENOTSUP,
            WSAESHUTDOWN => LX_EPIPE,
            WSAENOBUFS => LX_ENOBUFS,
            WSAENETRESET => LX_ENETRESET,
            WSAEACCES => LX_EACCES,
            WSAEBADF => LX_EBADF,
            WSAEFAULT => LX_EFAULT,
            WSAEINVAL => LX_EINVAL,
            WSAEMFILE => LX_EMFILE,
            WSAEWOULDBLOCK => LX_EAGAIN,
            WSAENOTSOCK => LX_ENOTSOCK,
            WSAEDESTADDRREQ => LX_EDESTADDRREQ,
            WSAEMSGSIZE => LX_EMSGSIZE,
            WSAEPROTOTYPE => LX_EPROTOTYPE,
            WSAENOPROTOOPT => LX_ENOPROTOOPT,
            WSAEPROTONOSUPPORT => LX_EPROTONOSUPPORT,
            WSAESOCKTNOSUPPORT => LX_ESOCKTNOSUPPORT,
            WSAEAFNOSUPPORT => LX_EAFNOSUPPORT,
            WSAEADDRINUSE => LX_EADDRINUSE,
            WSAEADDRNOTAVAIL => LX_EADDRNOTAVAIL,
            WSAENETDOWN => LX_ENETDOWN,
            WSAENETUNREACH => LX_ENETUNREACH,
            WSAECONNABORTED => LX_ECONNABORTED,
            WSAECONNRESET => LX_ECONNRESET,
            WSAEISCONN => LX_EISCONN,
            WSAENOTCONN => LX_ENOTCONN,
            WSAETIMEDOUT => LX_ETIMEDOUT,
            WSAECONNREFUSED => LX_ECONNREFUSED,
            WSAEHOSTUNREACH => LX_EHOSTUNREACH,
            WSAEALREADY => LX_EALREADY,
            WSAEINPROGRESS => LX_EINPROGRESS,
            _ => LX_EIO,
        }
    }

    fn sock_error() -> i32 {
        -error_code(unsafe { WSAGetLastError() })
    }

    fn init(ls: &mut LinuxIo) -> i32 {
        if ls.st.sockets_initialized {
            return 0;
        }
        let mut data: WSADATA = unsafe { std::mem::zeroed() };
        let e = unsafe { WSAStartup(0x0202, &mut data) };
        if e != 0 {
            return -error_code(e);
        }
        ls.st.sockets_initialized = true;
        0
    }

    pub fn nonblock(native: usize, enabled: bool) -> i32 {
        let mut v: u32 = if enabled { 1 } else { 0 };
        if unsafe { ioctlsocket(native, FIONBIO, &mut v) } == 0 {
            0
        } else {
            sock_error()
        }
    }

    fn family_of(f: i32) -> i32 {
        if f == SC_AF_INET {
            HOST_AF_INET as i32
        } else if f == SC_AF_INET6 {
            HOST_AF_INET6 as i32
        } else {
            -1
        }
    }

    fn sock_type(t: u32, native: &mut i32) -> i32 {
        if (t & !(255 | SC_SOCK_NONBLOCK | SC_SOCK_CLOEXEC)) != 0 {
            return -LX_EINVAL;
        }
        match t & 255 {
            1 => {
                *native = SOCK_STREAM;
                0
            }
            2 => {
                *native = SOCK_DGRAM;
                0
            }
            _ => -LX_ESOCKTNOSUPPORT,
        }
    }

    fn install(ls: &mut LinuxIo, native: usize, family: i32, t: u32) -> i32 {
        if (t & SC_SOCK_NONBLOCK) != 0 {
            let err = nonblock(native, true);
            if err < 0 {
                close_native(native);
                return err;
            }
        }
        let slot = match ls.st.install(0, FD_SOCKET, -1, 2 | (t & SC_SOCK_NONBLOCK) as i32, None) {
            Some(s) => s,
            None => {
                close_native(native);
                return -LX_EMFILE;
            }
        };
        let sock = Rc::new(RefCell::new(Socket {
            native,
            family,
            flags: 2 | (t & SC_SOCK_NONBLOCK) as i32,
        }));
        ls.st.fds[slot].sock = Some(sock);
        ls.st.fds[slot].fdflags = if (t & SC_SOCK_CLOEXEC) != 0 { 1 } else { 0 };
        slot as i32
    }

    fn lookup(ls: &LinuxIo, fd: u32) -> Result<Rc<RefCell<Socket>>, i32> {
        let idx = match ls.st.lookup(fd as i32) {
            Some(i) => i,
            None => return Err(-LX_EBADF),
        };
        if ls.st.fds[idx].kind != FD_SOCKET || ls.st.fds[idx].sock.is_none() {
            return Err(-LX_ENOTSOCK);
        }
        Ok(ls.st.fds[idx].sock.as_ref().unwrap().clone())
    }

    fn addr_in(p: &[u8], n: usize, storage: &mut SockStorage, len: &mut i32) -> i32 {
        *storage = SockStorage::zero();
        if n < 2 || n > 128 {
            return -LX_EINVAL;
        }
        let family = (p[0] as u32) | ((p[1] as u32) << 8);
        if family == SC_AF_INET as u32 {
            if n < 16 {
                return -LX_EINVAL;
            }
            storage.data[0..2].copy_from_slice(&HOST_AF_INET.to_le_bytes());
            storage.data[2..4].copy_from_slice(&p[2..4]);
            storage.data[4..8].copy_from_slice(&p[4..8]);
            *len = 16;
        } else if family == SC_AF_INET6 as u32 {
            if n < 28 {
                return -LX_EINVAL;
            }
            storage.data[0..2].copy_from_slice(&HOST_AF_INET6.to_le_bytes());
            storage.data[2..4].copy_from_slice(&p[2..4]);
            storage.data[4..8].copy_from_slice(&p[4..8]);
            storage.data[8..24].copy_from_slice(&p[8..24]);
            storage.data[24..28].copy_from_slice(&p[24..28]);
            *len = 28;
        } else if family == 0 {
            storage.data[0..2].copy_from_slice(&HOST_AF_UNSPEC.to_le_bytes());
            *len = 16;
        } else {
            return -LX_EAFNOSUPPORT;
        }
        0
    }

    fn addr_out(sock_family: i32, storage: &SockStorage, len: i32, out: &mut [u8; 128]) -> usize {
        *out = [0u8; 128];
        if sock_family == SC_AF_UNIX {
            out[0] = SC_AF_UNIX as u8;
            return 2;
        }
        let family = u16::from_le_bytes([storage.data[0], storage.data[1]]);
        if family == HOST_AF_INET && len >= 16 {
            out[0] = SC_AF_INET as u8;
            out[2..4].copy_from_slice(&storage.data[2..4]);
            out[4..8].copy_from_slice(&storage.data[4..8]);
            return 16;
        }
        if family == HOST_AF_INET6 && len >= 28 {
            out[0] = SC_AF_INET6 as u8;
            out[2..4].copy_from_slice(&storage.data[2..4]);
            out[4..8].copy_from_slice(&storage.data[4..8]);
            out[8..24].copy_from_slice(&storage.data[8..24]);
            out[24..28].copy_from_slice(&storage.data[24..28]);
            return 28;
        }
        0
    }

    fn msgflags(flags: u32, native: &mut i32) -> i32 {
        let mut used: u32 = 0;
        *native = 0;
        if (flags & 1) != 0 {
            *native |= MSG_OOB;
            used |= 1;
        }
        if (flags & 2) != 0 {
            *native |= MSG_PEEK;
            used |= 2;
        }
        if (flags & 4) != 0 {
            *native |= MSG_DONTROUTE;
            used |= 4;
        }
        if (flags & 256) != 0 {
            *native |= MSG_WAITALL;
            used |= 256;
        }
        // Windows has no MSG_NOSIGNAL: accept the flag but do not pass it to the host.
        used |= flags & 16384;
        if flags == used {
            0
        } else {
            -LX_EINVAL
        }
    }

    pub fn rw(sock: &Rc<RefCell<Socket>>, buf: &mut [u8], writing: bool) -> i32 {
        let n = buf.len();
        if !writing && n == 0 {
            return 0;
        }
        let mut flags = 0;
        msgflags(0, &mut flags);
        let native = sock.borrow().native;
        let result = if writing {
            unsafe { send(native, buf.as_ptr(), n as i32, flags) }
        } else {
            unsafe { recv(native, buf.as_mut_ptr(), n as i32, flags) }
        };
        if result < 0 {
            sock_error()
        } else {
            result
        }
    }

    fn blob<'a>(r: &'a ScReq, idx: usize, expected: usize) -> Result<&'a [u8], i32> {
        if expected == 0 && idx >= r.in_blobs.len() {
            return Ok(&[]);
        }
        if idx >= r.in_blobs.len() || r.in_blobs[idx].len() != expected {
            return Err(-LX_EINVAL);
        }
        Ok(&r.in_blobs[idx])
    }

    fn length(r: &ScReq, has_addr: bool, limit: u32) -> Result<u32, i32> {
        if !has_addr {
            return Ok(0);
        }
        let p = blob(r, 0, 4)?;
        let mut cap = get_u32le(p);
        if cap > limit {
            cap = limit;
        }
        Ok(cap)
    }

    fn pack(out: &mut [u8], data: &[u8], actual: usize, cap: u32) -> usize {
        let n = actual.min(cap as usize);
        put_u32le(&mut out[0..], actual as u32);
        if n > 0 {
            out[4..4 + n].copy_from_slice(&data[..n]);
        }
        4 + n
    }

    fn option(
        level: i32,
        opt: i32,
        hostlevel: &mut i32,
        hostopt: &mut i32,
        kind: &mut i32,
    ) -> i32 {
        *kind = 0;
        if level == 1 {
            *hostlevel = SOL_SOCKET;
            match opt {
                1 => *hostopt = SO_DEBUG,
                2 => *hostopt = SO_REUSEADDR,
                3 => *hostopt = SO_TYPE,
                4 => *hostopt = SO_ERROR,
                5 => *hostopt = SO_DONTROUTE,
                6 => *hostopt = SO_BROADCAST,
                7 => *hostopt = SO_SNDBUF,
                8 => *hostopt = SO_RCVBUF,
                9 => *hostopt = SO_KEEPALIVE,
                10 => *hostopt = SO_OOBINLINE,
                13 => {
                    *hostopt = SO_LINGER;
                    *kind = 1;
                }
                18 => *hostopt = SO_RCVLOWAT,
                19 => *hostopt = SO_SNDLOWAT,
                20 => {
                    *hostopt = SO_RCVTIMEO;
                    *kind = 2;
                }
                21 => {
                    *hostopt = SO_SNDTIMEO;
                    *kind = 2;
                }
                30 => *hostopt = SO_ACCEPTCONN,
                _ => return -LX_ENOPROTOOPT,
            }
        } else if level == 6 && opt == 1 {
            *hostlevel = IPPROTO_TCP;
            *hostopt = TCP_NODELAY;
        } else if level == 41 && opt == 26 {
            *hostlevel = IPPROTO_IPV6;
            *hostopt = IPV6_V6ONLY;
        } else {
            return -LX_ENOPROTOOPT;
        }
        0
    }

    #[repr(C)]
    struct Linger {
        onoff: u16,
        linger: u16,
    }

    fn opt(
        sock: &Rc<RefCell<Socket>>,
        r: &ScReq,
        out: &mut [u8],
        outlen: &mut usize,
        has_out: &mut bool,
    ) -> i32 {
        let setting = r.nr == 208;
        let mut level = 0;
        let mut optname = 0;
        let mut kind = 0;
        let err = option(r.a1 as i32, r.a2 as i32, &mut level, &mut optname, &mut kind);
        if err < 0 {
            return err;
        }
        let native = sock.borrow().native;
        if setting {
            let cap = r.a4;
            if cap > SC_MAX_DATA as u32 {
                return -LX_EINVAL;
            }
            let p = match blob(r, 0, cap as usize) {
                Ok(p) => p,
                Err(e) => return e,
            };
            if cap < if kind != 0 { 8 } else { 4 } {
                return -LX_EINVAL;
            }
            if kind == 1 {
                let v = Linger {
                    onoff: get_u32le(&p[0..4]) as u16,
                    linger: get_u32le(&p[4..8]) as u16,
                };
                let rc = unsafe {
                    setsockopt(
                        native,
                        level,
                        optname,
                        &v as *const Linger as *const u8,
                        std::mem::size_of::<Linger>() as i32,
                    )
                };
                return if rc < 0 { sock_error() } else { 0 };
            }
            if kind == 2 {
                let v: u32 = get_u32le(&p[0..4])
                    .wrapping_mul(1000)
                    .wrapping_add(get_u32le(&p[4..8]) / 1000);
                let rc = unsafe {
                    setsockopt(native, level, optname, &v as *const u32 as *const u8, 4)
                };
                return if rc < 0 { sock_error() } else { 0 };
            }
            let v: i32 = get_u32le(&p[0..4]) as i32;
            let rc = unsafe {
                setsockopt(native, level, optname, &v as *const i32 as *const u8, 4)
            };
            return if rc < 0 { sock_error() } else { 0 };
        }
        let cap = match length(r, r.a3 != 0, SC_MAX_DATA as u32) {
            Ok(c) => c,
            Err(e) => return e,
        };
        let mut value = [0u8; 8];
        let mut n: i32;
        if kind == 1 {
            let mut v = Linger { onoff: 0, linger: 0 };
            let mut len = std::mem::size_of::<Linger>() as i32;
            let rc = unsafe {
                getsockopt(
                    native,
                    level,
                    optname,
                    &mut v as *mut Linger as *mut u8,
                    &mut len,
                )
            };
            if rc < 0 {
                return sock_error();
            }
            put_u32le(&mut value[0..4], v.onoff as u32);
            put_u32le(&mut value[4..8], v.linger as u32);
            n = 8;
        } else if kind == 2 {
            let mut v: u32 = 0;
            let mut len: i32 = 4;
            let rc = unsafe {
                getsockopt(
                    native,
                    level,
                    optname,
                    &mut v as *mut u32 as *mut u8,
                    &mut len,
                )
            };
            if rc < 0 {
                return sock_error();
            }
            put_u32le(&mut value[0..4], v / 1000);
            put_u32le(&mut value[4..8], (v % 1000) * 1000);
            n = 8;
        } else {
            let mut v: i32 = 0;
            let mut len: i32 = 4;
            let rc = unsafe {
                getsockopt(
                    native,
                    level,
                    optname,
                    &mut v as *mut i32 as *mut u8,
                    &mut len,
                )
            };
            if rc < 0 {
                return sock_error();
            }
            if r.a1 == 1 && r.a2 == 4 && v != 0 {
                v = error_code(v);
            }
            put_u32le(&mut value[0..4], v as u32);
            n = 4;
        }
        if n as u32 > cap {
            n = cap as i32;
        }
        *outlen = pack(out, &value, n as usize, cap);
        *has_out = true;
        0
    }

    fn result_flags(flags: i32) -> u32 {
        let mut result = 0u32;
        if (flags & MSG_OOB) != 0 {
            result |= 1;
        }
        result
    }

    fn msg(
        sock: &Rc<RefCell<Socket>>,
        r: &ScReq,
        out: &mut [u8],
        outlen: &mut usize,
        has_out: &mut bool,
    ) -> i32 {
        let count = r.a3;
        let cap = r.a4;
        if count > SC_MAX_DATA as u32 || cap > 128 || r.a5 > 1 {
            return -LX_EINVAL;
        }
        let mask = if r.nr == 212 { !0x40000000u32 } else { !0u32 };
        let mut flags = 0;
        let err = msgflags(r.a2 & mask, &mut flags);
        if err < 0 {
            return err;
        }
        let native = sock.borrow().native;
        if r.nr == 211 {
            let name = match blob(r, 0, cap as usize) {
                Ok(p) => p,
                Err(e) => return e,
            };
            let data = match blob(r, 1, count as usize) {
                Ok(p) => p,
                Err(e) => return e,
            };
            let got;
            if r.a5 != 0 {
                let mut addr = SockStorage::zero();
                let mut addrlen: i32 = 128;
                let e = addr_in(name, cap as usize, &mut addr, &mut addrlen);
                if e < 0 {
                    return e;
                }
                got = unsafe {
                    sendto(
                        native,
                        data.as_ptr(),
                        count as i32,
                        flags,
                        addr.data.as_ptr() as *const SOCKADDR,
                        addrlen,
                    )
                };
            } else {
                got = unsafe { send(native, data.as_ptr(), count as i32, flags) };
            }
            return if got < 0 { sock_error() } else { got };
        }
        let mut data = vec![0u8; count as usize];
        let mut addr = SockStorage::zero();
        let mut addrlen: i32 = 128;
        let mut received: u32 = 0;
        let mut native_flags: u32 = flags as u32;
        let buf = WSABUF {
            len: count,
            buf: data.as_mut_ptr(),
        };
        let got0 = unsafe {
            WSARecvFrom(
                native,
                &buf,
                1,
                &mut received,
                &mut native_flags,
                if r.a5 != 0 {
                    addr.data.as_mut_ptr() as *mut SOCKADDR
                } else {
                    std::ptr::null_mut()
                },
                if r.a5 != 0 {
                    &mut addrlen
                } else {
                    std::ptr::null_mut()
                },
                std::ptr::null_mut(),
                None,
            )
        };
        let mut rflags: u32 = 0;
        if got0 == SOCKET_ERROR {
            if unsafe { WSAGetLastError() } != WSAEMSGSIZE {
                return sock_error();
            }
            rflags |= 32;
            // Windows does not fill in the source address on WSAEMSGSIZE; fill it
            // from the peer/local address to keep the C host's family/addrlen semantics.
            if r.a5 != 0 {
                let mut tmp = SockStorage::zero();
                let mut tmplen: i32 = 128;
                let rc = unsafe {
                    getpeername(
                        native,
                        tmp.data.as_mut_ptr() as *mut SOCKADDR,
                        &mut tmplen,
                    )
                };
                let rc = if rc == 0 {
                    0
                } else {
                    tmplen = 128;
                    unsafe {
                        getsockname(
                            native,
                            tmp.data.as_mut_ptr() as *mut SOCKADDR,
                            &mut tmplen,
                        )
                    }
                };
                if rc == 0 {
                    addr = tmp;
                    addrlen = tmplen;
                }
            }
        }
        let got = received as i32;
        rflags |= result_flags(native_flags as i32);
        let mut raw = [0u8; 128];
        let actual = if r.a5 != 0 {
            addr_out(sock.borrow().family, &addr, addrlen, &mut raw)
        } else {
            0
        };
        let copied = actual.min(cap as usize);
        put_u32le(&mut out[0..], actual as u32);
        put_u32le(&mut out[4..8], rflags);
        if copied > 0 {
            out[8..8 + copied].copy_from_slice(&raw[..copied]);
        }
        let n = (got.max(0) as usize).min(count as usize);
        if n > 0 {
            out[8 + copied..8 + copied + n].copy_from_slice(&data[..n]);
        }
        *outlen = 8 + copied + n;
        *has_out = true;
        got
    }

    fn pair_native(t: i32, pair: &mut [usize; 2]) -> i32 {
        let mut a: usize = INVALID_SOCKET;
        let mut b: usize = INVALID_SOCKET;
        let mut x = SockStorage::zero();
        x.data[0..2].copy_from_slice(&HOST_AF_INET.to_le_bytes());
        x.data[4..8].copy_from_slice(&[127, 0, 0, 1]);
        let mut n: i32 = 16;
        let mut failed = false;
        let listener: usize = unsafe { socket(HOST_AF_INET as i32, t, 0) };
        unsafe {
            if listener == INVALID_SOCKET
                || bind(listener, x.data.as_ptr() as *const SOCKADDR, 16) < 0
                || getsockname(listener, x.data.as_mut_ptr() as *mut SOCKADDR, &mut n) < 0
            {
                failed = true;
            }
            if !failed && t == SOCK_STREAM && listen(listener, 1) < 0 {
                failed = true;
            }
            if !failed {
                a = socket(HOST_AF_INET as i32, t, 0);
                if a == INVALID_SOCKET
                    || connect(a, x.data.as_ptr() as *const SOCKADDR, 16) < 0
                {
                    failed = true;
                }
            }
            if !failed {
                if t == SOCK_STREAM {
                    b = accept(listener, std::ptr::null_mut(), std::ptr::null_mut());
                    if b == INVALID_SOCKET {
                        failed = true;
                    } else {
                        closesocket(listener);
                    }
                } else {
                    let mut y = SockStorage::zero();
                    let mut yn: i32 = 16;
                    if getsockname(a, y.data.as_mut_ptr() as *mut SOCKADDR, &mut yn) < 0
                        || connect(listener, y.data.as_ptr() as *const SOCKADDR, 16) < 0
                    {
                        failed = true;
                    } else {
                        b = listener;
                    }
                }
            }
        }
        if failed {
            let err = error_code(unsafe { WSAGetLastError() });
            unsafe {
                if listener != INVALID_SOCKET && b != listener {
                    closesocket(listener);
                }
                if a != INVALID_SOCKET {
                    closesocket(a);
                }
                if b != INVALID_SOCKET && b != listener {
                    closesocket(b);
                }
            }
            return -err;
        }
        pair[0] = a;
        pair[1] = b;
        0
    }

    pub fn dispatch(
        ls: &mut LinuxIo,
        r: &ScReq,
        out: &mut [u8],
        outlen: &mut usize,
        has_out: &mut bool,
    ) -> i32 {
        if r.nr == 198 || r.nr == 199 {
            let guest_type = r.a1;
            let err = init(ls);
            if err < 0 {
                return err;
            }
            let mut t = 0;
            let err = sock_type(guest_type, &mut t);
            if err < 0 {
                return err;
            }
            let fam = family_of(r.a0 as i32);
            if r.nr == 198 {
                if fam < 0 {
                    return -LX_EAFNOSUPPORT;
                }
                let native = unsafe { socket(fam, t, r.a2 as i32) };
                if native == INVALID_SOCKET {
                    return sock_error();
                }
                return install(ls, native, r.a0 as i32, guest_type);
            }
            if r.a0 != SC_AF_UNIX as u32 {
                return -LX_ENOTSUP;
            }
            if r.a2 != 0 {
                return -LX_EPROTONOSUPPORT;
            }
            let mut pair = [INVALID_SOCKET; 2];
            let err = pair_native(t, &mut pair);
            if err < 0 {
                return err;
            }
            let first = install(ls, pair[0], SC_AF_UNIX, guest_type);
            if first < 0 {
                close_native(pair[1]);
                return first;
            }
            let second = install(ls, pair[1], SC_AF_UNIX, guest_type);
            if second < 0 {
                ls.st.release(first as usize);
                return second;
            }
            put_u32le(&mut out[0..], first as u32);
            put_u32le(&mut out[4..], second as u32);
            *outlen = 8;
            *has_out = true;
            return 0;
        }
        let sock = match lookup(ls, r.a0) {
            Ok(s) => s,
            Err(e) => return e,
        };
        let native = sock.borrow().native;
        match r.nr {
            200 | 203 => {
                if r.a2 > 128 {
                    return -LX_EINVAL;
                }
                let p = match blob(r, 0, r.a2 as usize) {
                    Ok(p) => p,
                    Err(e) => return e,
                };
                let mut addr = SockStorage::zero();
                let mut addrlen: i32 = 128;
                let err = addr_in(p, r.a2 as usize, &mut addr, &mut addrlen);
                if err < 0 {
                    return err;
                }
                let rc = if r.nr == 200 {
                    unsafe { bind(native, addr.data.as_ptr() as *const SOCKADDR, addrlen) }
                } else {
                    unsafe { connect(native, addr.data.as_ptr() as *const SOCKADDR, addrlen) }
                };
                if rc < 0 {
                    return sock_error();
                }
                0
            }
            201 => {
                if unsafe { listen(native, r.a1 as i32) } < 0 {
                    sock_error()
                } else {
                    0
                }
            }
            202 | 242 => {
                let aflags = if r.nr == 242 { r.a3 } else { 0 };
                let mut raw = [0u8; 128];
                if (aflags & !(SC_SOCK_NONBLOCK | SC_SOCK_CLOEXEC)) != 0 {
                    return -LX_EINVAL;
                }
                let cap = match length(r, r.a1 != 0, 128) {
                    Ok(c) => c,
                    Err(e) => return e,
                };
                let mut addr = SockStorage::zero();
                let mut addrlen: i32 = 128;
                let accepted = unsafe {
                    accept(
                        native,
                        if r.a1 != 0 {
                            addr.data.as_mut_ptr() as *mut SOCKADDR
                        } else {
                            std::ptr::null_mut()
                        },
                        if r.a1 != 0 {
                            &mut addrlen
                        } else {
                            std::ptr::null_mut()
                        },
                    )
                };
                if accepted == INVALID_SOCKET {
                    return sock_error();
                }
                let err = nonblock(accepted, (aflags & SC_SOCK_NONBLOCK) != 0);
                if err < 0 {
                    close_native(accepted);
                    return err;
                }
                let family = sock.borrow().family;
                let actual = if r.a1 != 0 {
                    addr_out(family, &addr, addrlen, &mut raw)
                } else {
                    0
                };
                let newfd = install(ls, accepted, family, aflags);
                if newfd < 0 {
                    return newfd;
                }
                *outlen = pack(out, &raw, actual, cap);
                *has_out = true;
                newfd
            }
            204 | 205 => {
                let cap = match length(r, true, 128) {
                    Ok(c) => c,
                    Err(e) => return e,
                };
                let mut addr = SockStorage::zero();
                let mut addrlen: i32 = 128;
                let rc = if r.nr == 204 {
                    unsafe { getsockname(native, addr.data.as_mut_ptr() as *mut SOCKADDR, &mut addrlen) }
                } else {
                    unsafe { getpeername(native, addr.data.as_mut_ptr() as *mut SOCKADDR, &mut addrlen) }
                };
                if rc < 0 {
                    return sock_error();
                }
                let mut raw = [0u8; 128];
                let actual = addr_out(sock.borrow().family, &addr, addrlen, &mut raw);
                *outlen = pack(out, &raw, actual, cap);
                *has_out = true;
                0
            }
            206 => {
                let n = r.a2.min(SC_MAX_DATA as u32);
                let mut flags = 0;
                let err = msgflags(r.a3, &mut flags);
                if err < 0 {
                    return err;
                }
                let p = match blob(r, 0, n as usize) {
                    Ok(p) => p,
                    Err(e) => return e,
                };
                let sent;
                if r.a4 != 0 {
                    if r.a5 > 128 {
                        return -LX_EINVAL;
                    }
                    let raw = match blob(r, 1, r.a5 as usize) {
                        Ok(p) => p,
                        Err(e) => return e,
                    };
                    let mut addr = SockStorage::zero();
                    let mut addrlen: i32 = 128;
                    let err = addr_in(raw, r.a5 as usize, &mut addr, &mut addrlen);
                    if err < 0 {
                        return err;
                    }
                    sent = unsafe {
                        sendto(
                            native,
                            p.as_ptr(),
                            n as i32,
                            flags,
                            addr.data.as_ptr() as *const SOCKADDR,
                            addrlen,
                        )
                    };
                } else {
                    sent = unsafe { send(native, p.as_ptr(), n as i32, flags) };
                }
                return if sent < 0 { sock_error() } else { sent };
            }
            207 => {
                let mut raw = [0u8; 128];
                let mut n = r.a2.min(SC_MAX_DATA as u32) as usize;
                let mut flags = 0;
                let err = msgflags(r.a3, &mut flags);
                if err < 0 {
                    return err;
                }
                let cap = match length(r, r.a4 != 0, 128) {
                    Ok(c) => c,
                    Err(e) => return e,
                };
                let mut data = vec![0u8; n];
                let mut addr = SockStorage::zero();
                let mut addrlen: i32 = 128;
                let got = unsafe {
                    recvfrom(
                        native,
                        data.as_mut_ptr(),
                        n as i32,
                        flags,
                        if r.a4 != 0 {
                            addr.data.as_mut_ptr() as *mut SOCKADDR
                        } else {
                            std::ptr::null_mut()
                        },
                        if r.a4 != 0 {
                            &mut addrlen
                        } else {
                            std::ptr::null_mut()
                        },
                    )
                };
                if got < 0 {
                    return sock_error();
                }
                let actual = if r.a4 != 0 {
                    addr_out(sock.borrow().family, &addr, addrlen, &mut raw)
                } else {
                    0
                };
                *outlen = pack(out, &raw, actual, cap);
                if n > got as usize {
                    n = got as usize;
                }
                if n > 0 {
                    out[*outlen..*outlen + n].copy_from_slice(&data[..n]);
                }
                *outlen += n;
                *has_out = true;
                got
            }
            208 | 209 => opt(&sock, r, out, outlen, has_out),
            210 => {
                if r.a1 > 2 {
                    return -LX_EINVAL;
                }
                if unsafe { shutdown(native, r.a1 as i32) } < 0 {
                    sock_error()
                } else {
                    0
                }
            }
            211 | 212 => msg(&sock, r, out, outlen, has_out),
            _ => -LX_ENOSYS,
        }
    }
}

#[cfg(not(windows))]
mod socks {
    use super::*;
    pub fn close_native(_native: usize) {}
    pub fn nonblock(_native: usize, _enabled: bool) -> i32 {
        -LX_ENOSYS
    }
    pub fn rw(_sock: &Rc<RefCell<Socket>>, _buf: &mut [u8], _writing: bool) -> i32 {
        -LX_ENOSYS
    }
    pub fn dispatch(
        _ls: &mut LinuxIo,
        _r: &ScReq,
        _out: &mut [u8],
        _outlen: &mut usize,
        _has_out: &mut bool,
    ) -> i32 {
        -LX_ENOSYS
    }
}
