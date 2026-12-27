//! Streaming Brainfuck parser and run-length folder.
//!
//! Input bytes are consumed in chunks; adjacent `+`/`-` and `>`/`<` runs are
//! merged into single `RawOp` entries with weights (`w` = original character
//! count), and bracket pairs are recorded on a stack. The parser never keeps
//! the source text, so arbitrarily large programs can be processed with
//! bounded memory. Bracket mismatches and invalid bytes set `failed` and are
//! reported by the caller. Step weights are preserved so folded and
//! `--no-fold` runs report identical step counts.

use crate::op::*;
use std::io::Read;

const INT32_MAX: u32 = i32::MAX as u32;

#[inline]
fn is_cmd(b: u8) -> bool {
    matches!(b, b'+' | b'-' | b'>' | b'<' | b'.' | b',' | b'[' | b']')
}

#[inline]
fn is_run(b: u8) -> bool {
    matches!(b, b'+' | b'-' | b'>' | b'<')
}

/// Skip long pointer runs a word at a time. A run ending at the chunk
/// boundary stays pending so the next chunk can extend its weight.
#[inline]
fn run_end(chunk: &[u8], start: usize) -> usize {
    let byte = chunk[start];
    let mut end = start + 1;
    if chunk.get(end) != Some(&byte) {
        return end;
    }
    end += 1;
    let repeated = [byte; 8];
    while chunk[end..].first_chunk::<8>() == Some(&repeated) {
        end += 8;
    }
    while chunk.get(end) == Some(&byte) {
        end += 1;
    }
    end
}

pub struct ParserState {
    ops: Vec<RawOp>,
    info: ParseInfo,
    fold: bool,
    stack: Vec<(u32, u64)>, // (op index, byte offset)
    pending_char: u8,
    pending_len: u32,
    depth: u64,
    failed: bool,
}

impl ParserState {
    pub fn new(fold: bool) -> Self {
        ParserState::with_capacity(fold, 0)
    }

    pub fn with_capacity(fold: bool, cap: usize) -> Self {
        ParserState {
            ops: Vec::with_capacity(cap),
            info: ParseInfo::default(),
            fold,
            stack: Vec::new(),
            pending_char: 0,
            pending_len: 0,
            depth: 0,
            failed: false,
        }
    }

    pub fn feed_bytes(&mut self, chunk: &[u8], base: u64) -> bool {
        if self.failed {
            return false;
        }
        if !self.feed(chunk, base) {
            self.failed = true;
            return false;
        }
        true
    }

    pub fn into_result(mut self) -> Result<(Vec<RawOp>, ParseInfo), ParseInfo> {
        self.flush_pending();
        self.info.n_ops = self.ops.len();
        if self.failed {
            return Err(self.info);
        }
        if !self.stack.is_empty() {
            let (_, off) = *self.stack.last().unwrap();
            self.info.balanced = false;
            self.info.err_ch = b'[';
            self.info.err_known = true;
            self.info.err_pos = off;
            self.info.err_cmd = u64::MAX;
            return Err(self.info);
        }
        self.info.balanced = true;
        Ok((self.ops, self.info))
    }

    pub fn info(&self) -> &ParseInfo {
        &self.info
    }

    #[inline]
    fn emit_run(&mut self, c: u8, len: u32) {
        if len == 0 {
            return;
        }
        let (kind, sign) = match c {
            b'+' => (RAW_ADD, 1i32),
            b'-' => (RAW_ADD, -1i32),
            b'>' => (RAW_MOVE, 1i32),
            b'<' => (RAW_MOVE, -1i32),
            _ => unreachable!(),
        };
        let mut left = len;
        while left > 0 {
            let take = left.min(INT32_MAX);
            self.ops.push(RawOp {
                val: sign * take as i32,
                w: take,
                kind,
                kind2: 0,
                aux: 0,
            });
            left -= take;
        }
        self.info.n_cmd += len as u64;
    }

    fn flush_pending(&mut self) {
        if self.pending_len != 0 {
            let c = self.pending_char;
            let n = self.pending_len;
            self.pending_char = 0;
            self.pending_len = 0;
            self.emit_run(c, n);
        }
    }

    fn open_bracket(&mut self, byte_off: u64) {
        self.info.n_cmd += 1;
        let idx = self.ops.len() as u32;
        self.ops.push(RawOp {
            val: 0,
            w: 1,
            kind: RAW_JZ,
            kind2: LOOP_UNCLASSIFIED,
            aux: 0,
        });
        self.depth += 1;
        if self.depth > self.info.max_depth {
            self.info.max_depth = self.depth;
        }
        self.stack.push((idx, byte_off));
    }

    fn close_bracket(&mut self, byte_off: u64) -> bool {
        self.info.n_cmd += 1;
        if self.stack.is_empty() {
            self.info.balanced = false;
            self.info.err_ch = b']';
            self.info.err_pos = byte_off;
            self.info.err_cmd = self.info.n_cmd.saturating_sub(1);
            self.info.err_known = true;
            return false;
        }
        let (open, _) = self.stack.pop().unwrap();
        self.depth -= 1;
        let close_idx = self.ops.len() as u32;
        self.ops.push(RawOp {
            val: (open as i32) + 1,
            w: 1,
            kind: RAW_JNZ,
            kind2: 0,
            aux: 0,
        });
        self.ops[open as usize].val = (close_idx as i32) + 1;
        true
    }

    fn single_command(&mut self, c: u8, byte_off: u64) -> bool {
        match c {
            b'.' => {
                self.info.n_cmd += 1;
                self.ops.push(RawOp {
                    val: 0,
                    w: 1,
                    kind: RAW_OUT,
                    kind2: 0,
                    aux: 0,
                });
            }
            b',' => {
                self.info.n_cmd += 1;
                self.ops.push(RawOp {
                    val: 0,
                    w: 1,
                    kind: RAW_IN,
                    kind2: 0,
                    aux: 0,
                });
            }
            b'[' => self.open_bracket(byte_off),
            b']' => {
                if !self.close_bracket(byte_off) {
                    return false;
                }
            }
            _ => {}
        }
        true
    }

    fn feed(&mut self, chunk: &[u8], base: u64) -> bool {
        let mut i = 0usize;
        let n = chunk.len();
        while i < n {
            let c = chunk[i];
            if self.fold && self.pending_len != 0 {
                // Continue a pending run, skipping comments and counting repeats.
                if c == self.pending_char {
                    let j = run_end(chunk, i);
                    let add = (j - i) as u32;
                    let room = INT32_MAX - self.pending_len;
                    if add <= room {
                        self.pending_len += add;
                        i = j;
                        continue;
                    } else {
                        self.pending_len += room;
                        self.flush_pending();
                        i += room as usize;
                        continue;
                    }
                }
                if is_cmd(c) {
                    self.flush_pending();
                    // fall through to process c below
                } else {
                    i += 1;
                    continue;
                }
            }
            if !is_cmd(c) {
                i += 1;
                continue;
            }
            if is_run(c) {
                if self.fold {
                    let j = run_end(chunk, i);
                    let len = (j - i) as u32;
                    if len >= INT32_MAX {
                        // Extremely long single chunk run: split.
                        let mut left = len;
                        while left > 0 {
                            let take = left.min(INT32_MAX);
                            self.emit_run(c, take);
                            left -= take;
                        }
                    } else {
                        self.pending_char = c;
                        self.pending_len = len;
                    }
                    i = j;
                    continue;
                } else {
                    self.emit_run(c, 1);
                    i += 1;
                    continue;
                }
            }
            let off = base + i as u64;
            if !self.single_command(c, off) {
                return false;
            }
            i += 1;
        }
        true
    }

    fn finish(mut self) -> Result<(Vec<RawOp>, ParseInfo), ParseInfo> {
        self.flush_pending();
        self.info.n_ops = self.ops.len();
        if !self.stack.is_empty() {
            let (_, off) = *self.stack.last().unwrap();
            self.info.balanced = false;
            self.info.err_ch = b'[';
            self.info.err_known = true;
            self.info.err_pos = off;
            self.info.err_cmd = u64::MAX;
            return Err(self.info);
        }
        self.info.balanced = true;
        Ok((self.ops, self.info))
    }
}

/// Parse a byte stream incrementally. The reader is consumed in 1 MiB chunks so
/// arbitrarily large `.bf` files never need to be resident in memory.
pub fn parse_reader<R: Read>(
    reader: &mut R,
    fold: bool,
) -> Result<(Vec<RawOp>, ParseInfo), (ParseInfo, std::io::Error)> {
    let mut st = ParserState::new(fold);
    let mut buf = vec![0u8; 1 << 20];
    let mut base = 0u64;
    loop {
        match reader.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => {
                if !st.feed(&buf[..n], base) {
                    let info = st.info;
                    return Err((info, std::io::Error::new(std::io::ErrorKind::Other, "bracket")));
                }
                base += n as u64;
            }
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(e) => {
                let info = st.info;
                return Err((info, e));
            }
        }
    }
    match st.finish() {
        Ok(v) => Ok(v),
        Err(info) => Err((
            info,
            std::io::Error::new(std::io::ErrorKind::Other, "bracket"),
        )),
    }
}

/// Parse a complete in-memory buffer.
pub fn parse_bytes(data: &[u8], fold: bool) -> Result<(Vec<RawOp>, ParseInfo), ParseInfo> {
    let mut st = ParserState::new(fold);
    if !st.feed(data, 0) {
        return Err(st.info);
    }
    st.finish()
}
