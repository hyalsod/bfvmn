//! Load a program from plain `.bf` or compressed `.bfc` and feed it to the
//! streaming parser.
//!
//! `.bf` is read in 1 MiB chunks. `.bfc` is recognised by its `BFC\x04` header;
//! the LZMA1 stream is decoded in 1 MiB chunks through the bundled 7-Zip SDK
//! decoder (`stage0/lzma/`, linked by `build.rs`). The declared uncompressed
//! length and the LZMA end marker are verified so truncation or corruption is
//! reported as a load error. `hash_file` computes the 128-bit content hash
//! plus length used as the cache key.

use crate::op::*;
use crate::parse::ParserState;
use std::fs::File;
use std::io::{self, BufReader, Read, Write};
use std::time::Instant;

#[repr(C)]
struct BfrLzma {
    _private: [u8; 0],
}

unsafe extern "C" {
    fn bfr_lzma_new(props: *const u8, props_len: u32) -> *mut BfrLzma;
    fn bfr_lzma_free(s: *mut BfrLzma);
    fn bfr_lzma_decode(
        s: *mut BfrLzma,
        dst: *mut u8,
        dst_len: *mut usize,
        src: *const u8,
        src_len: *mut usize,
        finish_end: i32,
        status: *mut i32,
    ) -> i32;
}

pub struct Hash128 {
    a: u64,
    b: u64,
    len: u64,
}

impl Hash128 {
    pub fn new() -> Self {
        Hash128 {
            a: 0xcbf29ce484222325,
            b: 0x9e3779b97f4a7c15,
            len: 0,
        }
    }
    pub fn update(&mut self, data: &[u8]) {
        let mut a = self.a;
        let mut b = self.b;
        let mut chunks = data.chunks_exact(8);
        for c in &mut chunks {
            let v = u64::from_le_bytes(c.try_into().unwrap());
            a ^= v;
            a = a.wrapping_mul(0x100000001b3);
            b = b.wrapping_add(v).wrapping_add(b << 6).wrapping_add(b >> 2);
            b = b.rotate_left(13).wrapping_mul(0x9e3779b185ebca87);
        }
        for &x in chunks.remainder() {
            a ^= x as u64;
            a = a.wrapping_mul(0x100000001b3);
            b = b.wrapping_add(x as u64).wrapping_add(b << 6).wrapping_add(b >> 2);
            b = b.rotate_left(13).wrapping_mul(0x9e3779b185ebca87);
        }
        self.a = a;
        self.b = b;
        self.len += data.len() as u64;
    }
    pub fn finish(&self) -> [u64; 3] {
        [self.a, self.b, self.len]
    }
}

pub fn hash_file(path: &str) -> std::io::Result<[u64; 3]> {
    let mut f = File::open(path)?;
    let mut h = Hash128::new();
    let mut buf = vec![0u8; 1 << 20];
    loop {
        let n = f.read(&mut buf)?;
        if n == 0 {
            break;
        }
        h.update(&buf[..n]);
    }
    Ok(h.finish())
}

struct ParserWriter<'a> {
    parser: &'a mut ParserState,
    base: u64,
    parse_seconds: f64,
}

impl<'a> Write for ParserWriter<'a> {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        let t = Instant::now();
        let ok = self.parser.feed_bytes(buf, self.base);
        self.parse_seconds += t.elapsed().as_secs_f64();
        if !ok {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "parse error"));
        }
        self.base += buf.len() as u64;
        Ok(buf.len())
    }
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

pub struct LoadedProgram {
    pub ops: Vec<RawOp>,
    pub info: ParseInfo,
    pub load_seconds: f64,
    pub parse_seconds: f64,
    pub was_bfc: bool,
    pub file_hash: [u64; 3],
}

pub enum LoadError {
    Io(String),
    Bracket(ParseInfo),
    Corrupt(String),
}

fn read_exact_or_eof<R: Read>(r: &mut R, buf: &mut [u8]) -> io::Result<usize> {
    let mut got = 0;
    while got < buf.len() {
        match r.read(&mut buf[got..]) {
            Ok(0) => break,
            Ok(n) => got += n,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        }
    }
    Ok(got)
}

fn cap_hint(orig_len: u64, fold: bool) -> usize {
    let per = if fold { 5 } else { 1 };
    ((orig_len / per).min(32_000_000) as usize).max(1024)
}

pub fn load_program(path: &str, fold: bool) -> Result<LoadedProgram, LoadError> {
    let t0 = Instant::now();
    let mut file = File::open(path)
        .map_err(|e| LoadError::Io(format!("cannot read program file '{path}': {e}")))?;
    let file_len = file.metadata().map(|m| m.len()).unwrap_or(0);
    let mut head = [0u8; 24];
    let got = read_exact_or_eof(&mut file, &mut head)
        .map_err(|e| LoadError::Io(format!("cannot read program file '{path}': {e}")))?;

    let is_bfc = got >= 24
        && head[0] == b'B'
        && head[1] == b'F'
        && head[2] == b'C'
        && head[3] == 0x04;

    if is_bfc {
        let orig_len = u64::from_le_bytes(head[8..16].try_into().unwrap());
        let props_byte = head[16];
        let dict_size = u32::from_le_bytes(head[17..21].try_into().unwrap());
        if props_byte >= 225 || dict_size < 4096 {
            return Err(LoadError::Corrupt(
                "corrupt .bfc stream: invalid LZMA properties".into(),
            ));
        }
        let mut parser = ParserState::with_capacity(fold, cap_hint(orig_len, fold));
        let mut load_seconds = t0.elapsed().as_secs_f64();
        if orig_len != 0 {
            let mut packed = Vec::new();
            file.read_to_end(&mut packed).map_err(|e| {
                LoadError::Io(format!("cannot read program file '{path}': {e}"))
            })?;
            load_seconds = t0.elapsed().as_secs_f64();
            let dec = unsafe { bfr_lzma_new(head[16..21].as_ptr(), 5) };
            if dec.is_null() {
                return Err(LoadError::Corrupt(
                    "corrupt .bfc stream: cannot initialize LZMA decoder".into(),
                ));
            }
            let mut src_pos = 0usize;
            let mut produced = 0u64;
            let mut out_buf = vec![0u8; 1 << 20];
            let mut status: i32 = 0;
            let mut failed = false;
            while produced < orig_len {
                let remain = orig_len - produced;
                let want = remain.min(out_buf.len() as u64) as usize;
                let mut dst_len = want;
                let mut src_len = packed.len() - src_pos;
                let final_chunk = remain <= out_buf.len() as u64;
                let res = unsafe {
                    bfr_lzma_decode(
                        dec,
                        out_buf.as_mut_ptr(),
                        &mut dst_len,
                        packed.as_ptr().add(src_pos),
                        &mut src_len,
                        if final_chunk { 1 } else { 0 },
                        &mut status,
                    )
                };
                src_pos += src_len;
                if res != 0 || dst_len == 0 {
                    failed = true;
                    break;
                }
                let ok = parser.feed_bytes(&out_buf[..dst_len], produced);
                if !ok {
                    unsafe { bfr_lzma_free(dec) };
                    return Err(LoadError::Bracket(parser.info().clone()));
                }
                produced += dst_len as u64;
            }
            unsafe { bfr_lzma_free(dec) };
            if failed || produced != orig_len || (status != 1 && status != 4) {
                return Err(LoadError::Corrupt(
                    "corrupt .bfc stream: LZMA decompression failed".into(),
                ));
            }
        }
        let total = t0.elapsed().as_secs_f64();
        let parse_seconds = (total - load_seconds).max(0.0);
        match parser.into_result() {
            Ok((ops, info)) => Ok(LoadedProgram {
                ops,
                info,
                load_seconds,
                parse_seconds,
                was_bfc: true,
                file_hash: [0; 3],
            }),
            Err(info) => Err(LoadError::Bracket(info)),
        }
    } else {
        let mut parser = ParserState::with_capacity(fold, cap_hint(file_len, fold));
        let mut load_seconds = t0.elapsed().as_secs_f64();
        let mut base = 0u64;
        if got > 0 && !parser.feed_bytes(&head[..got], 0) {
            return Err(LoadError::Bracket(parser.info().clone()));
        }
        base += got as u64;
        let mut buf = vec![0u8; 1 << 20];
        let mut rest = file;
        loop {
            let tr = Instant::now();
            let rr = rest.read(&mut buf);
            load_seconds += tr.elapsed().as_secs_f64();
            match rr {
                Ok(0) => break,
                Ok(n) => {
                    if !parser.feed_bytes(&buf[..n], base) {
                        return Err(LoadError::Bracket(parser.info().clone()));
                    }
                    base += n as u64;
                }
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(e) => {
                    return Err(LoadError::Io(format!(
                        "cannot read program file '{path}': {e}"
                    )));
                }
            }
        }
        let total = t0.elapsed().as_secs_f64();
        let parse_seconds = (total - load_seconds).max(0.0);
        match parser.into_result() {
            Ok((ops, info)) => Ok(LoadedProgram {
                ops,
                info,
                load_seconds,
                parse_seconds,
                was_bfc: false,
                file_hash: [0; 3],
            }),
            Err(info) => Err(LoadError::Bracket(info)),
        }
    }
}
