//! Buffered input and output for `,` and `.`.
//!
//! Input is read on demand from a file or stdin; EOF yields 0 as required by
//! Brainfuck semantics. Output is buffered (64 KiB) and flushed at exit or when
//! the buffer fills. `OutBuf::is_stdout` records whether output is going to
//! stdout or to an explicit `-o` file.

use std::fs::File;
use std::io::{self, Read, Write};

pub const IO_BUF_SIZE: usize = 1 << 16;

pub struct OutBuf {
    file: Box<dyn Write>,
    buf: Vec<u8>,
    pub len: usize,
    pub total: u64,
    pub is_stdout: bool,
}

impl OutBuf {
    pub fn new(path: Option<&str>) -> io::Result<OutBuf> {
        let (file, is_stdout): (Box<dyn Write>, bool) = match path {
            Some(p) => (
                Box::new(File::create(p)?),
                false,
            ),
            None => (Box::new(io::stdout()), true),
        };
        Ok(OutBuf {
            file,
            buf: vec![0u8; IO_BUF_SIZE],
            len: 0,
            total: 0,
            is_stdout,
        })
    }

    #[inline(always)]
    pub fn push_byte(&mut self, b: u8) -> io::Result<()> {
        if self.len == IO_BUF_SIZE {
            self.flush_buf()?;
        }
        self.buf[self.len] = b;
        self.len += 1;
        self.total += 1;
        Ok(())
    }

    pub fn write_bytes(&mut self, data: &[u8]) -> io::Result<()> {
        let mut rest = data;
        while !rest.is_empty() {
            if self.len == IO_BUF_SIZE {
                self.flush_buf()?;
            }
            let room = IO_BUF_SIZE - self.len;
            let take = rest.len().min(room);
            self.buf[self.len..self.len + take].copy_from_slice(&rest[..take]);
            self.len += take;
            self.total += take as u64;
            rest = &rest[take..];
        }
        Ok(())
    }

    pub fn flush_buf(&mut self) -> io::Result<()> {
        if self.len != 0 {
            self.file.write_all(&self.buf[..self.len])?;
            self.len = 0;
        }
        // io::stdout() is line-buffered; flush so pending output is visible
        // before blocking on input or at explicit flush points.
        self.file.flush()
    }

    pub fn flush(&mut self) -> io::Result<()> {
        self.flush_buf()?;
        self.file.flush()
    }
}

fn read_into(file: &mut Option<File>, dst: &mut [u8]) -> io::Result<usize> {
    if let Some(f) = file.as_mut() {
        f.read(dst)
    } else {
        io::stdin().read(dst)
    }
}

pub struct InBuf {
    file: Option<File>,
    is_stdin: bool,
    buf: Vec<u8>,
    pos: usize,
    len: usize,
    eof: bool,
    buffered: bool,
}

impl InBuf {
    pub fn new(path: Option<&str>, buffered: bool) -> io::Result<InBuf> {
        let (file, is_stdin) = match path {
            Some(p) => (Some(File::open(p)?), false),
            None => (None, true),
        };
        Ok(InBuf {
            file,
            is_stdin,
            buf: vec![0u8; IO_BUF_SIZE],
            pos: 0,
            len: 0,
            eof: false,
            buffered,
        })
    }


    #[inline]
    pub fn getc(&mut self) -> i32 {
        if self.buffered {
            if self.pos < self.len {
                let b = self.buf[self.pos];
                self.pos += 1;
                return b as i32;
            }
            if self.eof {
                return -1;
            }
            loop {
                match read_into(&mut self.file, &mut self.buf) {
                    Ok(0) => {
                        self.eof = true;
                        return -1;
                    }
                    Ok(n) => {
                        self.len = n;
                        self.pos = 1;
                        return self.buf[0] as i32;
                    }
                    Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                    Err(_) => {
                        self.eof = true;
                        return -1;
                    }
                }
            }
        }
        let mut b = [0u8; 1];
        loop {
            match read_into(&mut self.file, &mut b) {
                Ok(0) => {
                    self.eof = true;
                    return -1;
                }
                Ok(_) => return b[0] as i32,
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(_) => {
                    self.eof = true;
                    return -1;
                }
            }
        }
    }

    pub fn read_direct(&mut self, dst: &mut [u8]) -> io::Result<usize> {
        // Used by Linux read() on fd 0; never consume buffered lookahead.
        if self.buffered && self.pos < self.len {
            let avail = self.len - self.pos;
            let n = avail.min(dst.len());
            dst[..n].copy_from_slice(&self.buf[self.pos..self.pos + n]);
            self.pos += n;
            return Ok(n);
        }
        read_into(&mut self.file, dst)
    }

    pub fn is_stdin(&self) -> bool {
        self.is_stdin
    }
}
