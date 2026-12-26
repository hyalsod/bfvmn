//! Cache of optimized IR and native code (`<program>.bfr_cache`).
//!
//! The cache avoids re-parsing and re-optimizing a program on every run. It is
//! keyed by a 128-bit content hash plus the 64-bit file length (192 bits,
//! stored as three little-endian u64 values) and by the fold/optimize flags;
//! any mismatch makes the cache a miss, and the caller rebuilds it.
//!
//! File layout (little-endian):
//!   0..8    magic "BFRCACHE"
//!   8..12   version (currently 6)
//!   12..16  flags (bit 0 fold, bit 1 optimize)
//!   16..40  hash[0..3] (hash + length)
//!   40..72  payload_raw, payload_len, native_raw, native_len (u64 each)
//!   72..    LZ4-compressed IR payload, then LZ4-compressed native code
//!
//! The IR payload is a serialization of `Program`: parse info, optimized ops,
//! and the linear/byte/walk/cache loop side tables. The native payload starts
//! with a kind byte (0 = x86 JIT code, 2 = LLVM loop kernels). Both payloads
//! use `lz4_flex` block compression; a zero raw length means an empty block.
//! `read_cache` validates lengths, decompresses and decodes, returning `None`
//! on any inconsistency so corrupt files never abort a run. Writes overwrite
//! in place first because renaming over an existing file can fail on Windows;
//! a temp file plus rename is used as a fallback.

use crate::op::*;
use crate::optimizer::Program;
use std::fs;
use std::path::{Path, PathBuf};

const MAGIC: &[u8; 8] = b"BFRCACHE";
const VERSION: u32 = 6;
const HEADER_LEN: usize = 72;
const FLAG_FOLD: u32 = 1;
const FLAG_OPT: u32 = 2;

pub struct CacheFile {
    pub program: Program,
    pub native: Vec<u8>,
}

pub fn cache_path(prog: &str) -> PathBuf {
    Path::new(prog).with_extension("bfr_cache")
}

/// Cache candidates in lookup order: next to the source file, the current
/// directory, then the per-user local cache directory (writable by
/// low-integrity processes too).
pub fn cache_candidates(prog: &str, hash: [u64; 3]) -> Vec<PathBuf> {
    let primary = cache_path(prog);
    let mut out = vec![primary.clone()];
    if let Some(name) = primary.file_name() {
        if let Ok(cwd) = std::env::current_dir() {
            let alt = cwd.join(name);
            if alt != primary && !out.contains(&alt) {
                out.push(alt);
            }
        }
        if let Some(home) = std::env::var_os("USERPROFILE") {
            let alt = PathBuf::from(home)
                .join("AppData")
                .join("LocalLow")
                .join("bfr")
                .join("cache")
                .join(format!("{:016x}.bfr_cache", hash[0]));
            if !out.contains(&alt) {
                out.push(alt);
            }
        }
    }
    out
}

/// Try the candidate paths in order; return the first matching cache and its path.
pub fn read_cache_any(
    paths: &[PathBuf],
    hash: [u64; 3],
    fold: bool,
    optimize: bool,
) -> Option<(CacheFile, PathBuf)> {
    for p in paths {
        if let Some(cf) = read_cache(p, hash, fold, optimize) {
            return Some((cf, p.clone()));
        }
    }
    None
}

struct Writer {
    buf: Vec<u8>,
}

impl Writer {
    fn new(cap: usize) -> Writer {
        Writer {
            buf: Vec::with_capacity(cap),
        }
    }
    fn u8(&mut self, v: u8) {
        self.buf.push(v);
    }
    fn u32(&mut self, v: u32) {
        self.buf.extend_from_slice(&v.to_le_bytes());
    }
    fn i32(&mut self, v: i32) {
        self.buf.extend_from_slice(&v.to_le_bytes());
    }
    fn u64(&mut self, v: u64) {
        self.buf.extend_from_slice(&v.to_le_bytes());
    }
    fn bytes(&mut self, v: &[u8]) {
        self.buf.extend_from_slice(v);
    }
}

struct Reader<'a> {
    buf: &'a [u8],
    pos: usize,
}

impl<'a> Reader<'a> {
    fn new(buf: &'a [u8]) -> Reader<'a> {
        Reader { buf, pos: 0 }
    }
    fn take(&mut self, n: usize) -> Option<&'a [u8]> {
        if self.pos.checked_add(n)? > self.buf.len() {
            return None;
        }
        let s = &self.buf[self.pos..self.pos + n];
        self.pos += n;
        Some(s)
    }
    fn u8(&mut self) -> Option<u8> {
        Some(self.take(1)?[0])
    }
    fn u32(&mut self) -> Option<u32> {
        Some(u32::from_le_bytes(self.take(4)?.try_into().ok()?))
    }
    fn i32(&mut self) -> Option<i32> {
        Some(i32::from_le_bytes(self.take(4)?.try_into().ok()?))
    }
    fn u64(&mut self) -> Option<u64> {
        Some(u64::from_le_bytes(self.take(8)?.try_into().ok()?))
    }
}

fn write_body(w: &mut Writer, body: &[(u8, i32, u32)]) {
    w.u32(body.len() as u32);
    for &(k, v, wt) in body {
        w.u8(k);
        w.i32(v);
        w.u32(wt);
    }
}

fn read_body(r: &mut Reader) -> Option<Vec<(u8, i32, u32)>> {
    let n = r.u32()? as usize;
    if n > 100_000_000 {
        return None;
    }
    let mut v = Vec::with_capacity(n.min(1 << 20));
    for _ in 0..n {
        v.push((r.u8()?, r.i32()?, r.u32()?));
    }
    Some(v)
}

fn encode_program(p: &Program) -> Vec<u8> {
    let cap = p.ops.len() * std::mem::size_of::<Op>() + 4096;
    let mut w = Writer::new(cap);
    w.u64(p.info.n_cmd);
    w.u64(p.info.n_ops as u64);
    w.u64(p.info.max_depth);
    w.u8(p.info.balanced as u8);
    w.u64(p.info.err_pos);
    w.u64(p.info.err_cmd);
    w.u8(p.info.err_ch);
    w.u8(p.info.err_known as u8);
    w.u64(p.folded_ops as u64);

    w.u64(p.ops.len() as u64);
    let op_bytes = unsafe {
        std::slice::from_raw_parts(p.ops.as_ptr() as *const u8, p.ops.len() * std::mem::size_of::<Op>())
    };
    w.bytes(op_bytes);

    w.u32(p.linear.len() as u32);
    for l in &p.linear {
        w.u8(l.delta);
        w.u8(l.factor);
        w.u8(l.even as u8);
        w.u8(l.divisor);
        w.u64(l.iter_weight);
        w.i32(l.low);
        w.i32(l.high);
        w.u32(l.targets.len() as u32);
        for &(off, d) in &l.targets {
            w.i32(off);
            w.i32(d);
        }
        write_body(&mut w, &l.body);
    }

    w.u32(p.byte.len() as u32);
    for b in &p.byte {
        w.u8(b.kind);
        w.u8(b.flag as u8);
        w.u8(b.join as u8);
        w.u8(b.operand as u8);
        w.u8(b.result as u8);
        w.u32(b.pair_cost as u32);
        w.u32(b.tail_cost as u32);
        w.i32(b.low);
        w.i32(b.high);
        write_body(&mut w, &b.body);
    }

    w.u32(p.walk.len() as u32);
    for k in &p.walk {
        w.i32(k.stride);
        w.i32(k.low);
        w.i32(k.high);
        w.u8(k.count);
        w.u64(k.base_steps);
        w.u64(k.max_steps);
        for e in &k.effects {
            w.i32(e.source);
            w.i32(e.dest);
            w.i32(e.amount);
            w.u64(e.transfer_steps);
        }
        write_body(&mut w, &k.body);
    }

    w.u32(p.cache.len() as u32);
    for c in &p.cache {
        for &o in &c.offsets {
            w.i32(o);
        }
        w.u8(c.count);
        w.i32(c.low);
        w.i32(c.high);
        w.u32(c.sig.len() as u32);
        for &(k, v) in &c.sig {
            w.u8(k);
            w.i32(v);
        }
    }
    w.buf
}

fn decode_program(buf: &[u8]) -> Option<Program> {
    let mut r = Reader::new(buf);
    let n_cmd = r.u64()?;
    let n_ops = r.u64()? as usize;
    let max_depth = r.u64()?;
    let balanced = r.u8()? != 0;
    let err_pos = r.u64()?;
    let err_cmd = r.u64()?;
    let err_ch = r.u8()?;
    let err_known = r.u8()? != 0;
    let folded_ops = r.u64()? as usize;
    let info = ParseInfo {
        n_cmd,
        n_ops,
        max_depth,
        balanced,
        err_pos,
        err_cmd,
        err_ch,
        err_known,
    };

    let n = r.u64()? as usize;
    if n > 1_000_000_000 {
        return None;
    }
    let bytes = r.take(n.checked_mul(std::mem::size_of::<Op>())?)?;
    let mut ops: Vec<Op> = Vec::with_capacity(n);
    unsafe {
        std::ptr::copy_nonoverlapping(bytes.as_ptr(), ops.as_mut_ptr() as *mut u8, bytes.len());
        ops.set_len(n);
    }

    let nlin = r.u32()? as usize;
    let mut linear = Vec::with_capacity(nlin.min(1 << 20));
    for _ in 0..nlin {
        let delta = r.u8()?;
        let factor = r.u8()?;
        let even = r.u8()? != 0;
        let divisor = r.u8()?;
        let iter_weight = r.u64()?;
        let low = r.i32()?;
        let high = r.i32()?;
        let nt = r.u32()? as usize;
        if nt > 1_000_000 {
            return None;
        }
        let mut targets = Vec::with_capacity(nt);
        for _ in 0..nt {
            targets.push((r.i32()?, r.i32()?));
        }
        let body = read_body(&mut r)?;
        linear.push(LinearInfo {
            delta,
            factor,
            even,
            divisor,
            iter_weight,
            low,
            high,
            targets,
            body,
        });
    }

    let nbyte = r.u32()? as usize;
    let mut byte = Vec::with_capacity(nbyte.min(1 << 20));
    for _ in 0..nbyte {
        let kind = r.u8()?;
        let flag = r.u8()? as i8;
        let join = r.u8()? as i8;
        let operand = r.u8()? as i8;
        let result = r.u8()? as i8;
        let pair_cost = r.u32()? as u16;
        let tail_cost = r.u32()? as u16;
        let low = r.i32()?;
        let high = r.i32()?;
        let body = read_body(&mut r)?;
        byte.push(ByteLoopInfo {
            kind,
            pair_cost,
            tail_cost,
            flag,
            join,
            operand,
            result,
            low,
            high,
            body,
        });
    }

    let nwalk = r.u32()? as usize;
    let mut walk = Vec::with_capacity(nwalk.min(1 << 20));
    for _ in 0..nwalk {
        let stride = r.i32()?;
        let low = r.i32()?;
        let high = r.i32()?;
        let count = r.u8()?;
        let base_steps = r.u64()?;
        let max_steps = r.u64()?;
        let mut effects = [WalkEffect::default(); 12];
        for e in effects.iter_mut() {
            e.source = r.i32()?;
            e.dest = r.i32()?;
            e.amount = r.i32()?;
            e.transfer_steps = r.u64()?;
        }
        let body = read_body(&mut r)?;
        walk.push(WalkInfo {
            stride,
            low,
            high,
            effects,
            count,
            base_steps,
            max_steps,
            body,
        });
    }

    let ncache = r.u32()? as usize;
    let mut cache = Vec::with_capacity(ncache.min(1 << 20));
    for _ in 0..ncache {
        let mut offsets = [0i32; 8];
        for o in offsets.iter_mut() {
            *o = r.i32()?;
        }
        let count = r.u8()?;
        let low = r.i32()?;
        let high = r.i32()?;
        let ns = r.u32()? as usize;
        if ns > 1_000_000 {
            return None;
        }
        let mut sig = Vec::with_capacity(ns);
        for _ in 0..ns {
            sig.push((r.u8()?, r.i32()?));
        }
        cache.push(CacheInfo {
            offsets,
            count,
            low,
            high,
            sig,
        });
    }
    if r.pos != buf.len() {
        return None;
    }
    Some(Program {
        ops,
        linear,
        byte,
        walk,
        cache,
        info,
        folded_ops,
    })
}

fn compress_block(data: &[u8]) -> Vec<u8> {
    if data.is_empty() {
        return Vec::new();
    }
    lz4_flex::block::compress(data)
}

fn decompress_block(data: &[u8], raw_len: usize) -> Option<Vec<u8>> {
    if raw_len == 0 {
        return if data.is_empty() { Some(Vec::new()) } else { None };
    }
    if data.is_empty() || raw_len > 2_000_000_000 {
        return None;
    }
    let mut out = vec![0u8; raw_len];
    let n = lz4_flex::block::decompress_into(data, &mut out).ok()?;
    if n != raw_len {
        return None;
    }
    Some(out)
}

pub fn read_cache(path: &Path, hash: [u64; 3], fold: bool, optimize: bool) -> Option<CacheFile> {
    let data = fs::read(path).ok()?;
    if data.len() < HEADER_LEN || &data[..8] != MAGIC {
        return None;
    }
    let version = u32::from_le_bytes(data[8..12].try_into().ok()?);
    if version != VERSION {
        return None;
    }
    let flags = u32::from_le_bytes(data[12..16].try_into().ok()?);
    let want_flags = (if fold { FLAG_FOLD } else { 0 }) | (if optimize { FLAG_OPT } else { 0 });
    if flags != want_flags {
        return None;
    }
    let mut r = Reader::new(&data[16..]);
    let h0 = r.u64()?;
    let h1 = r.u64()?;
    let h2 = r.u64()?;
    if [h0, h1, h2] != hash {
        return None;
    }
    let payload_raw = r.u64()? as usize;
    let payload_len = r.u64()? as usize;
    let native_raw = r.u64()? as usize;
    let native_len = r.u64()? as usize;
    let base = HEADER_LEN;
    if base.checked_add(payload_len)?.checked_add(native_len)? != data.len() {
        return None;
    }
    let payload = decompress_block(&data[base..base + payload_len], payload_raw)?;
    let native = decompress_block(&data[base + payload_len..], native_raw)?;
    let program = decode_program(&payload)?;
    Some(CacheFile { program, native })
}

pub fn write_cache(
    path: &Path,
    hash: [u64; 3],
    fold: bool,
    optimize: bool,
    prog: &Program,
    native: Option<&[u8]>,
) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        if !parent.as_os_str().is_empty() {
            let _ = fs::create_dir_all(parent);
        }
    }
    let payload_raw = encode_program(prog);
    let native_raw = native.unwrap_or(&[]);
    let payload = compress_block(&payload_raw);
    let native = compress_block(native_raw);
    let mut out = Writer::new(HEADER_LEN + payload.len() + native.len());
    out.bytes(MAGIC);
    out.u32(VERSION);
    out.u32((if fold { FLAG_FOLD } else { 0 }) | (if optimize { FLAG_OPT } else { 0 }));
    out.u64(hash[0]);
    out.u64(hash[1]);
    out.u64(hash[2]);
    out.u64(payload_raw.len() as u64);
    out.u64(payload.len() as u64);
    out.u64(native_raw.len() as u64);
    out.u64(native.len() as u64);
    out.bytes(&payload);
    out.bytes(&native);
    // Overwrite in place: renaming over an existing file can fail on Windows.
    if let Ok(()) = fs::write(path, &out.buf) {
        return Ok(());
    }
    let tmp = path.with_extension(format!("bfr_cache.tmp{}", std::process::id()));
    fs::write(&tmp, &out.buf)?;
    let _ = fs::remove_file(path);
    if let Err(e) = fs::rename(&tmp, path) {
        let _ = fs::remove_file(&tmp);
        return Err(e);
    }
    Ok(())
}

