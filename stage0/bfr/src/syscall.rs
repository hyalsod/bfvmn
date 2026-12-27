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
    pub(crate) init_reply: Vec<u8>,
}

impl Default for LinuxIo {
    fn default() -> LinuxIo {
        LinuxIo::new(false)
    }
}

impl LinuxIo {
    pub fn new(trace: bool) -> LinuxIo {
        Self::with_args(trace, "", &[])
    }

    pub fn with_args(trace: bool, argv0: &str, guest_args: &[String]) -> LinuxIo {
        let mut args: Vec<&[u8]> = Vec::with_capacity(guest_args.len() + 1);
        args.push(argv0.as_bytes());
        args.extend(guest_args.iter().map(|arg| arg.as_bytes()));
        let mut init_reply = Vec::with_capacity(8 + args.iter().map(|arg| arg.len() + 4).sum::<usize>());
        init_reply.extend_from_slice(b"BFI1");
        init_reply.extend_from_slice(&(args.len() as u32).to_le_bytes());
        for arg in args {
            init_reply.extend_from_slice(&(arg.len() as u32).to_le_bytes());
            init_reply.extend_from_slice(arg);
        }
        LinuxIo {
            trace,
            exited: false,
            exit_status: 0,
            reply: Vec::with_capacity(8 + 2 * SC_MAX_REPLY + 2),
            reply_pos: 0,
            reply_len: 0,
            initialized: true,
            st: Box::new(State::new()),
            init_reply,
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

#[cfg(test)]
mod tests {
    use super::LinuxIo;

    #[test]
    fn startup_reply_contains_length_prefixed_arguments() {
        let io = LinuxIo::with_args(
            false,
            "program.bfc",
            &["-x".to_string(), "two words".to_string()],
        );
        let mut expected = b"BFI1".to_vec();
        expected.extend_from_slice(&3u32.to_le_bytes());
        for arg in [b"program.bfc".as_slice(), b"-x".as_slice(), b"two words".as_slice()] {
            expected.extend_from_slice(&(arg.len() as u32).to_le_bytes());
            expected.extend_from_slice(arg);
        }
        assert_eq!(io.init_reply, expected);
    }
}
