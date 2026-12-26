//! Linux RV32 syscall transport (BFSC1/BFSC2). The host engine is implemented
//! in `syscall_impl.rs`; this module exposes the interface used by backends.

use crate::io::{InBuf, OutBuf};
use crate::syscall_impl::{State, SC_MAX_REPLY};
use std::io;

pub struct LinuxIo {
    pub trace: bool,
    pub exited: bool,
    pub exit_status: i32,
    pub reply: Vec<u8>,
    pub reply_pos: usize,
    pub reply_len: usize,
    pub initialized: bool,
    pub(crate) st: Box<State>,
}

impl Default for LinuxIo {
    fn default() -> LinuxIo {
        LinuxIo::new(false)
    }
}

impl LinuxIo {
    pub fn new(trace: bool) -> LinuxIo {
        LinuxIo {
            trace,
            exited: false,
            exit_status: 0,
            reply: Vec::with_capacity(8 + 2 * SC_MAX_REPLY + 2),
            reply_pos: 0,
            reply_len: 0,
            initialized: true,
            st: Box::new(State::new()),
        }
    }

    #[inline]
    pub fn take_reply(&mut self) -> Option<u8> {
        if self.reply_pos < self.reply_len {
            let b = self.reply[self.reply_pos];
            self.reply_pos += 1;
            Some(b)
        } else {
            None
        }
    }

    pub fn out_byte(&mut self, ob: &mut OutBuf, input: &mut InBuf, b: u8) -> io::Result<()> {
        crate::syscall_impl::out_byte(self, ob, input, b)
    }

    pub fn close(&mut self) {
        crate::syscall_impl::close(self);
    }
}
