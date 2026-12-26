//! x86-64 JIT / AOT backend.
//!
//! Compiles optimized IR to position-independent native code (relative jumps and
//! indirect calls through context function pointers only), so code bytes can be
//! stored in `.bfr_cache` for later AOT runs. Unsupported ops make the whole
//! program fall back to the optimizing interpreter. See `README.md`.

use crate::cli::{Backend, Config};
use crate::interp::{CacheEntry, CACHE_BITS, CACHE_SIZE};
use crate::io::{InBuf, OutBuf};
use crate::op::*;
use crate::optimizer::Program;
use crate::stats::{RunStats, StopReason};
use crate::syscall::LinuxIo;
use crate::tape::Tape;
use std::time::Instant;

#[repr(C)]
pub struct JitCtx {
    pub origin_ptr: *mut u8,
    pub valid_lo: i64,
    pub valid_hi: i64,
    pub valid_base: i64,
    pub valid_cap: i64,
    pub a: i64,
    pub next_pc: u64,
    pub steps: u64,
    pub dispatched: u64,
    pub min_addr: i64,
    pub max_addr: i64,
    pub stop: i32,
    pub guest_exited: i32,
    pub guest_status: i32,
    pub fail_addr: i64,
    pub tape: *mut Tape,
    pub out: *mut OutBuf,
    pub input: *mut InBuf,
    pub sys: *mut LinuxIo,
    pub fn_out: extern "C" fn(*mut JitCtx, u8) -> i32,
    pub fn_in: extern "C" fn(*mut JitCtx) -> i32,
    pub fn_ensure: extern "C" fn(*mut JitCtx, i64) -> i32,
    pub fn_ensure_range: extern "C" fn(*mut JitCtx, i64, i64) -> i32,
    pub fn_scan: extern "C" fn(*mut JitCtx, i32) -> i32,
    pub fn_byte: extern "C" fn(*mut JitCtx, i32) -> i32,
    pub fn_walk: extern "C" fn(*mut JitCtx, i32) -> i32,
    pub fn_linear_even: extern "C" fn(*mut JitCtx, i32) -> i32,
    pub fn_cache_jz: extern "C" fn(*mut JitCtx, i32) -> i32,
    pub fn_cache_jnz: extern "C" fn(*mut JitCtx, i32) -> i32,
    pub cache: *mut CacheEntry,
    pub pending_exit: usize,
    pub pending_shape: u16,
    pub pending_input: u64,
    pub pending_start: u64,
    pub prog: *const Program,
}

extern "C" fn jit_ensure_range(ctx: *mut JitCtx, lo: i64, hi: i64) -> i32 {
    unsafe {
        let c = &mut *ctx;
        let tape = &mut *c.tape;
        if tape.grow_for_range(lo, hi).is_none() {
            c.stop = 1;
            c.fail_addr = if lo < 0 { lo } else { hi };
            return 1;
        }
        let base = tape.base_off as i64;
        c.origin_ptr = tape.mem.as_mut_ptr().offset(tape.base_off);
        c.valid_lo = -base;
        c.valid_hi = tape.cap as i64 - base;
        c.valid_base = base;
        c.valid_cap = tape.cap as i64;
        0
    }
}

extern "C" fn jit_ensure(ctx: *mut JitCtx, addr: i64) -> i32 {
    jit_ensure_range(ctx, addr, addr)
}

extern "C" fn jit_out(ctx: *mut JitCtx, b: u8) -> i32 {
    unsafe {
        let c = &mut *ctx;
        let out = &mut *c.out;
        let input = &mut *c.input;
        let res = if c.sys.is_null() {
            out.push_byte(b)
        } else {
            (&mut *c.sys).out_byte(out, input, b)
        };
        if res.is_err() {
            c.stop = 2;
            return 1;
        }
        if !c.sys.is_null() {
            let s = &mut *c.sys;
            if s.exited {
                c.guest_exited = 1;
                c.guest_status = s.exit_status;
                return 2;
            }
        }
        0
    }
}

extern "C" fn jit_in(ctx: *mut JitCtx) -> i32 {
    unsafe {
        let c = &mut *ctx;
        let out = &mut *c.out;
        let input = &mut *c.input;
        let _ = out.flush_buf();
        let b = if !c.sys.is_null() {
            let s = &mut *c.sys;
            if let Some(r) = s.take_reply() {
                r
            } else {
                let ch = input.getc();
                if ch < 0 { 0 } else { ch as u8 }
            }
        } else {
            let ch = input.getc();
            if ch < 0 { 0 } else { ch as u8 }
        };
        b as i32
    }
}

// ---- slow-path helpers for optimized loop ops ----
//
// The native emitter keeps the hot scalar state in registers; before calling
// one of these helpers it flushes that state into JitCtx, and reloads it after
// the call. Helpers work in address coordinates relative to the tape origin
// (the same coordinates as `JitCtx.a`), so growing the tape does not require
// shifting the native pointer.

#[inline]
unsafe fn ctx_cell(ctx: *mut JitCtx, addr: i64) -> *mut u8 {
    let tape = &mut *(*ctx).tape;
    let idx = addr + tape.base_off as i64;
    tape.mem.as_mut_ptr().add(idx as usize)
}

unsafe fn ctx_grow(ctx: *mut JitCtx, lo: i64, hi: i64) -> bool {
    let c = &mut *ctx;
    let tape = &mut *c.tape;
    if tape.grow_for_range(lo, hi).is_none() {
        c.stop = 1;
        c.fail_addr = if lo < 0 { lo } else { hi };
        return false;
    }
    let base = tape.base_off as i64;
    c.origin_ptr = tape.mem.as_mut_ptr().offset(tape.base_off);
    c.valid_lo = -base;
    c.valid_hi = tape.cap as i64 - base;
    c.valid_base = base;
    c.valid_cap = tape.cap as i64;
    true
}

unsafe fn ctx_ensure_addr(ctx: *mut JitCtx, addr: i64) -> bool {
    let c = &*ctx;
    if addr >= c.valid_lo && addr < c.valid_hi {
        return true;
    }
    ctx_grow(ctx, addr, addr)
}

unsafe fn ctx_ensure_range(ctx: *mut JitCtx, lo: i64, hi: i64) -> bool {
    let c = &*ctx;
    if lo >= c.valid_lo && hi < c.valid_hi {
        return true;
    }
    ctx_grow(ctx, lo, hi)
}

unsafe fn ctx_touch(ctx: *mut JitCtx, addr: i64) {
    let c = &mut *ctx;
    if addr < c.min_addr {
        c.min_addr = addr;
    }
    if addr > c.max_addr {
        c.max_addr = addr;
    }
}

struct RawFallback {
    lp: i64,
    tape_err: bool,
}

/// Execute an optimizer-retained raw loop body. Fallback bodies never contain
/// I/O; they only use add, move, nop and conditional jumps.
unsafe fn run_raw_addr(
    ctx: *mut JitCtx,
    base_addr: i64,
    body: &[(u8, i32, u32)],
    start_pc: usize,
) -> RawFallback {
    let c = &mut *ctx;
    let tape = &mut *c.tape;
    let mem = tape.mem.as_mut_ptr();
    let cap = tape.cap as i64;
    let base_off = tape.base_off as i64;
    let mut steps = c.steps;
    let mut min_addr = c.min_addr;
    let mut max_addr = c.max_addr;
    let mut pc = start_pc;
    let mut lp: i64 = 0;
    while pc < body.len() {
        let (kind, val, w) = body[pc];
        match kind {
            RAW_ADD => {
                let addr = base_addr + lp;
                let idx = addr + base_off;
                if idx < 0 || idx >= cap {
                    return RawFallback { lp, tape_err: true };
                }
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                *mem.offset(idx as isize) = (*mem.offset(idx as isize)).wrapping_add(val as u8);
                steps = steps.saturating_add(w as u64);
                pc += 1;
            }
            RAW_MOVE => {
                lp += val as i64;
                let addr = base_addr + lp;
                let idx = addr + base_off;
                if idx < 0 || idx >= cap {
                    return RawFallback { lp, tape_err: true };
                }
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                steps = steps.saturating_add(w as u64);
                pc += 1;
            }
            RAW_NOP => {
                steps = steps.saturating_add(w as u64);
                pc += 1;
            }
            RAW_JZ | RAW_JNZ => {
                let addr = base_addr + lp;
                let idx = addr + base_off;
                if idx < 0 || idx >= cap {
                    return RawFallback { lp, tape_err: true };
                }
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                let z = *mem.offset(idx as isize) == 0;
                let take = if kind == RAW_JZ { z } else { !z };
                steps = steps.saturating_add(w as u64);
                if take {
                    if val < 0 {
                        return RawFallback { lp, tape_err: true };
                    }
                    pc = val as usize;
                } else {
                    pc += 1;
                }
            }
            _ => pc += 1,
        }
    }
    c.steps = steps;
    c.min_addr = min_addr;
    c.max_addr = max_addr;
    RawFallback { lp, tape_err: false }
}

extern "C" fn jit_scan(ctx: *mut JitCtx, pc: i32) -> i32 {
    unsafe {
        let c = &mut *ctx;
        let prog = &(*c.prog);
        let op = prog.ops[pc as usize];
        let dir = op.b;
        let mut addr = c.a + op.a as i64;
        if !ctx_ensure_addr(ctx, addr) {
            return 1;
        }
        let start = addr;
        ctx_touch(ctx, start);
        let mut steps = c.steps.saturating_add(op.w as u64);
        let iter_w = op.aux as u64;
        loop {
            if *ctx_cell(ctx, addr) == 0 || dir == 0 {
                break;
            }
            steps = steps.saturating_add(iter_w);
            let next = addr + dir as i64;
            if !ctx_ensure_addr(ctx, next) {
                return 1;
            }
            addr = next;
        }
        ctx_touch(ctx, addr);
        let c = &mut *ctx;
        c.a = addr;
        c.steps = steps;
        c.dispatched = c.dispatched.wrapping_add(1);
        0
    }
}

extern "C" fn jit_byte(ctx: *mut JitCtx, pc: i32) -> i32 {
    unsafe {
        let c = &mut *ctx;
        let prog = &(*c.prog);
        let op = prog.ops[pc as usize];
        let info = &prog.byte[op.b as usize];
        let addr = c.a + op.a as i64;
        if !ctx_ensure_addr(ctx, addr) {
            return 1;
        }
        ctx_touch(ctx, addr);
        let x = *ctx_cell(ctx, addr);
        if x == 0 {
            let c = &mut *ctx;
            c.steps = c.steps.saturating_add(op.w as u64);
            c.dispatched = c.dispatched.wrapping_add(1);
            return 0;
        }
        let lo = addr + info.low as i64;
        let hi = addr + info.high as i64;
        if !ctx_ensure_range(ctx, lo, hi) {
            return 1;
        }
        let flag = *ctx_cell(ctx, addr + info.flag as i64);
        let join = *ctx_cell(ctx, addr + info.join as i64);
        if flag == 0 && join == 0 {
            if info.kind == 1 {
                let cost = op.w as u64
                    + (x >> 1) as u64 * info.pair_cost as u64
                    + (x & 1) as u64 * info.tail_cost as u64;
                *ctx_cell(ctx, addr + info.operand as i64) =
                    (*ctx_cell(ctx, addr + info.operand as i64)).wrapping_add(x >> 1);
                *ctx_cell(ctx, addr + info.result as i64) =
                    (*ctx_cell(ctx, addr + info.result as i64)).wrapping_add(x & 1);
                *ctx_cell(ctx, addr) = 0;
                ctx_touch(ctx, lo);
                ctx_touch(ctx, hi);
                let c = &mut *ctx;
                c.steps = c.steps.saturating_add(cost);
                c.dispatched = c.dispatched.wrapping_add(1);
                return 0;
            }
            let y = *ctx_cell(ctx, addr + info.operand as i64);
            let result = *ctx_cell(ctx, addr + info.result as i64);
            let pairs = x.min(y);
            let mut cost = op.w as u64 + pairs as u64 * info.pair_cost as u64;
            if x > y {
                cost = cost
                    + info.tail_cost as u64
                    + 2 * (x as i64 - y as i64 - 1 + result as i64) as u64;
            }
            *ctx_cell(ctx, addr + info.operand as i64) = y.wrapping_sub(pairs);
            if x > y {
                *ctx_cell(ctx, addr + info.result as i64) = if info.kind == 2 { 1 } else { 0 };
            }
            *ctx_cell(ctx, addr) = 0;
            ctx_touch(ctx, lo);
            ctx_touch(ctx, hi);
            let c = &mut *ctx;
            c.steps = c.steps.saturating_add(cost);
            c.dispatched = c.dispatched.wrapping_add(1);
            return 0;
        }
        // Fallback: run the raw loop body from pc=1.
        {
            let c = &mut *ctx;
            c.steps = c.steps.saturating_add(op.w as u64);
        }
        let fb = run_raw_addr(ctx, addr, &info.body, 1);
        if fb.tape_err {
            let c = &mut *ctx;
            c.stop = 1;
            c.fail_addr = addr + fb.lp;
            return 1;
        }
        let c = &mut *ctx;
        c.dispatched = c.dispatched.wrapping_add(1);
        0
    }
}

extern "C" fn jit_walk(ctx: *mut JitCtx, pc: i32) -> i32 {
    unsafe {
        let c = &mut *ctx;
        let prog = &(*c.prog);
        let op = prog.ops[pc as usize];
        let info = &prog.walk[op.b as usize];
        let addr = c.a;
        if !ctx_ensure_addr(ctx, addr) {
            return 1;
        }
        ctx_touch(ctx, addr);
        let x = *ctx_cell(ctx, addr);
        if x == 0 {
            let c = &mut *ctx;
            c.steps = c.steps.saturating_add(op.w as u64);
            c.dispatched = c.dispatched.wrapping_add(1);
            return 0;
        }
        let mut lp: i64 = 0;
        let mut cost = op.w as u64;
        let mut completed = false;
        loop {
            let cur = addr + lp;
            if !ctx_ensure_addr(ctx, cur) {
                return 1;
            }
            if *ctx_cell(ctx, cur) == 0 {
                completed = true;
                break;
            }
            let lo = cur + info.low as i64;
            let hi = cur + info.high as i64;
            let c = &*ctx;
            if lo < c.valid_lo || hi >= c.valid_hi {
                break;
            }
            cost = cost.saturating_add(info.base_steps);
            for i in 0..info.count as usize {
                let e = info.effects[i];
                if e.transfer_steps == 0 {
                    let cell = ctx_cell(ctx, cur + e.source as i64);
                    *cell = (*cell).wrapping_add(e.amount as u8);
                } else {
                    let src = ctx_cell(ctx, cur + e.source as i64);
                    let dst = ctx_cell(ctx, cur + e.dest as i64);
                    let v = *src;
                    *dst = (*dst).wrapping_add(v);
                    *src = 0;
                    cost = cost.saturating_add(v as u64 * e.transfer_steps);
                }
            }
            ctx_touch(ctx, lo);
            ctx_touch(ctx, hi);
            lp += info.stride as i64;
        }
        if completed {
            let cur = addr + lp;
            if !ctx_ensure_addr(ctx, cur) {
                return 1;
            }
            ctx_touch(ctx, cur);
            let c = &mut *ctx;
            c.a = cur;
            c.steps = c.steps.saturating_add(cost);
            c.dispatched = c.dispatched.wrapping_add(1);
            return 0;
        }
        // Partial walk: account completed iterations, then finish with the raw body.
        {
            let c = &mut *ctx;
            c.steps = c.steps.saturating_add(cost);
        }
        let base = addr + lp;
        let fb = run_raw_addr(ctx, base, &info.body, 1);
        if fb.tape_err {
            let c = &mut *ctx;
            c.stop = 1;
            c.fail_addr = base + fb.lp;
            return 1;
        }
        let ptr = base + fb.lp;
        if !ctx_ensure_addr(ctx, ptr) {
            return 1;
        }
        ctx_touch(ctx, ptr);
        let c = &mut *ctx;
        c.a = ptr;
        c.dispatched = c.dispatched.wrapping_add(1);
        0
    }
}

extern "C" fn jit_linear_even(ctx: *mut JitCtx, pc: i32) -> i32 {
    unsafe {
        let c = &mut *ctx;
        let prog = &(*c.prog);
        let op = prog.ops[pc as usize];
        let info = &prog.linear[op.b as usize];
        let addr = c.a + op.a as i64;
        if !ctx_ensure_addr(ctx, addr) {
            return 1;
        }
        ctx_touch(ctx, addr);
        let x = *ctx_cell(ctx, addr);
        if x == 0 {
            let c = &mut *ctx;
            c.steps = c.steps.saturating_add(op.w as u64);
            c.dispatched = c.dispatched.wrapping_add(1);
            return 0;
        }
        let n: u8 = if x % info.divisor != 0 {
            0
        } else {
            ((x / info.divisor).wrapping_mul(info.factor)) & (255 / info.divisor)
        };
        if n != 0 {
            let lo = addr + info.low as i64;
            let hi = addr + info.high as i64;
            if !ctx_ensure_range(ctx, lo, hi) {
                return 1;
            }
            for &(toff, td) in &info.targets {
                let cell = ctx_cell(ctx, addr + toff as i64);
                *cell = (*cell).wrapping_add((n as i32).wrapping_mul(td) as u8);
            }
            *ctx_cell(ctx, addr) = 0;
            ctx_touch(ctx, lo);
            ctx_touch(ctx, hi);
            let c = &mut *ctx;
            c.steps = c
                .steps
                .saturating_add(op.w as u64 + n as u64 * info.iter_weight);
            c.dispatched = c.dispatched.wrapping_add(1);
            return 0;
        }
        {
            let c = &mut *ctx;
            c.steps = c.steps.saturating_add(op.w as u64);
        }
        let fb = run_raw_addr(ctx, addr, &info.body, 0);
        if fb.tape_err {
            let c = &mut *ctx;
            c.stop = 1;
            c.fail_addr = addr + fb.lp;
            return 1;
        }
        let c = &mut *ctx;
        c.dispatched = c.dispatched.wrapping_add(1);
        0
    }
}

extern "C" fn jit_cache_jz(ctx: *mut JitCtx, pc: i32) -> i32 {
    unsafe {
        let c = &mut *ctx;
        let prog = &(*c.prog);
        let op = prog.ops[pc as usize];
        let addr = c.a + op.a as i64;
        if !ctx_ensure_addr(ctx, addr) {
            return 2;
        }
        ctx_touch(ctx, addr);
        let x = *ctx_cell(ctx, addr);
        if c.pending_exit == usize::MAX && x != 0 {
            let shape = &prog.cache[op.aux as usize];
            let lo = addr + shape.low as i64;
            let hi = addr + shape.high as i64;
            if !ctx_ensure_range(ctx, lo, hi) {
                return 2;
            }
            let mut input: u64 = 0;
            for j in 0..shape.count as usize {
                input = (input << 8) | *ctx_cell(ctx, addr + shape.offsets[j] as i64) as u64;
            }
            let h = input
                .wrapping_add(op.aux as u64)
                .wrapping_mul(0x9e3779b97f4a7c15);
            let ci = (h >> (64 - CACHE_BITS)) as usize;
            let c = &mut *ctx;
            let e = *c.cache.add(ci);
            if e.shape == op.aux as u16 && e.input == input {
                let mut output = e.output;
                for j in (0..shape.count as usize).rev() {
                    *ctx_cell(ctx, addr + shape.offsets[j] as i64) = output as u8;
                    output >>= 8;
                }
                ctx_touch(ctx, lo);
                ctx_touch(ctx, hi);
                let c = &mut *ctx;
                c.steps = c.steps.saturating_add(e.steps);
                c.dispatched = c.dispatched.wrapping_add(1);
                return 1;
            }
            let c = &mut *ctx;
            c.pending_exit = (op.b as usize).wrapping_sub(1);
            c.pending_shape = op.aux as u16;
            c.pending_input = input;
            c.pending_start = c.steps;
        }
        let c = &mut *ctx;
        c.steps = c.steps.saturating_add(op.w as u64);
        c.dispatched = c.dispatched.wrapping_add(1);
        if x == 0 { 1 } else { 0 }
    }
}

extern "C" fn jit_cache_jnz(ctx: *mut JitCtx, pc: i32) -> i32 {
    unsafe {
        let c = &mut *ctx;
        let prog = &(*c.prog);
        let op = prog.ops[pc as usize];
        let addr = c.a + op.a as i64;
        if !ctx_ensure_addr(ctx, addr) {
            return 2;
        }
        ctx_touch(ctx, addr);
        let x = *ctx_cell(ctx, addr);
        let shape = &prog.cache[op.aux as usize];
        let lo = addr + shape.low as i64;
        let hi = addr + shape.high as i64;
        if !ctx_ensure_range(ctx, lo, hi) {
            return 2;
        }
        let c = &mut *ctx;
        c.steps = c.steps.saturating_add(op.w as u64);
        c.dispatched = c.dispatched.wrapping_add(1);
        if x != 0 {
            return 1;
        }
        if c.pending_exit == pc as usize {
            let mut output: u64 = 0;
            for j in 0..shape.count as usize {
                output = (output << 8) | *ctx_cell(ctx, addr + shape.offsets[j] as i64) as u64;
            }
            let h = c
                .pending_input
                .wrapping_add(c.pending_shape as u64)
                .wrapping_mul(0x9e3779b97f4a7c15);
            let ci = (h >> (64 - CACHE_BITS)) as usize;
            *c.cache.add(ci) = CacheEntry {
                shape: c.pending_shape,
                input: c.pending_input,
                output,
                steps: c.steps - c.pending_start,
            };
            c.pending_exit = usize::MAX;
        }
        0
    }
}

const OFF_ORIGIN: i32 = std::mem::offset_of!(JitCtx, origin_ptr) as i32;
const OFF_LO: i32 = std::mem::offset_of!(JitCtx, valid_lo) as i32;
const OFF_HI: i32 = std::mem::offset_of!(JitCtx, valid_hi) as i32;
const OFF_A: i32 = std::mem::offset_of!(JitCtx, a) as i32;
const OFF_NEXTPC: i32 = std::mem::offset_of!(JitCtx, next_pc) as i32;
const OFF_STEPS: i32 = std::mem::offset_of!(JitCtx, steps) as i32;
const OFF_DISP: i32 = std::mem::offset_of!(JitCtx, dispatched) as i32;
const OFF_MIN: i32 = std::mem::offset_of!(JitCtx, min_addr) as i32;
const OFF_MAX: i32 = std::mem::offset_of!(JitCtx, max_addr) as i32;
const OFF_STOP: i32 = std::mem::offset_of!(JitCtx, stop) as i32;
const OFF_FOUT: i32 = std::mem::offset_of!(JitCtx, fn_out) as i32;
const OFF_FIN: i32 = std::mem::offset_of!(JitCtx, fn_in) as i32;
const OFF_FENS: i32 = std::mem::offset_of!(JitCtx, fn_ensure) as i32;
const OFF_FENSR: i32 = std::mem::offset_of!(JitCtx, fn_ensure_range) as i32;
const OFF_FSCAN: i32 = std::mem::offset_of!(JitCtx, fn_scan) as i32;
const OFF_FBYTE: i32 = std::mem::offset_of!(JitCtx, fn_byte) as i32;
const OFF_FWALK: i32 = std::mem::offset_of!(JitCtx, fn_walk) as i32;
const OFF_FLINEAR_EVEN: i32 = std::mem::offset_of!(JitCtx, fn_linear_even) as i32;
const OFF_CACHE: i32 = std::mem::offset_of!(JitCtx, cache) as i32;
const OFF_PEND_EXIT: i32 = std::mem::offset_of!(JitCtx, pending_exit) as i32;
const OFF_PEND_SHAPE: i32 = std::mem::offset_of!(JitCtx, pending_shape) as i32;
const OFF_PEND_INPUT: i32 = std::mem::offset_of!(JitCtx, pending_input) as i32;
const OFF_PEND_START: i32 = std::mem::offset_of!(JitCtx, pending_start) as i32;

const _: () = {
    assert!(std::mem::offset_of!(CacheEntry, shape) == 0);
    assert!(std::mem::offset_of!(CacheEntry, input) == 8);
    assert!(std::mem::offset_of!(CacheEntry, output) == 16);
    assert!(std::mem::offset_of!(CacheEntry, steps) == 24);
};

#[derive(Clone, Copy, PartialEq, Eq)]
enum Cc {
    Jl,
    Jge,
    Je,
    Jne,
    Jle,
    Jae,
    Jb,
    Jg,
}

impl Cc {
    fn code(self) -> u8 {
        match self {
            Cc::Jl => 0x0c,
            Cc::Jge => 0x0d,
            Cc::Je => 0x04,
            Cc::Jne => 0x05,
            Cc::Jle => 0x0e,
            Cc::Jae => 0x03,
            Cc::Jb => 0x02,
            Cc::Jg => 0x0f,
        }
    }
    fn invert(self) -> Cc {
        match self {
            Cc::Jl => Cc::Jge,
            Cc::Jge => Cc::Jl,
            Cc::Je => Cc::Jne,
            Cc::Jne => Cc::Je,
            Cc::Jle => Cc::Jg,
            Cc::Jg => Cc::Jle,
            Cc::Jae => Cc::Jb,
            Cc::Jb => Cc::Jae,
        }
    }
}

enum Item {
    Bytes(Vec<u8>),
    Branch { cc: Option<Cc>, label: usize },
    RipLea(usize),
    RelTable(Vec<usize>),
}

enum ColdStub {
    EnsureAddr { label: usize, cont: usize, off: i64, pc: usize },
    EnsureRange { label: usize, cont: usize, lo: i64, hi: i64, pc: usize },
}

struct Emitter {
    items: Vec<Item>,
    cur: Vec<u8>,
    labels: Vec<Option<usize>>,
    bail: usize,
    start: usize,
    end: usize,
    region_mode: bool,
    cold: Vec<ColdStub>,
}

impl Emitter {
    fn new(start: usize, end: usize, region_mode: bool) -> Emitter {
        let mut labels = vec![None; end - start + 1];
        // Further local labels are appended by new_label.
        labels.push(None); // bail / exit stub
        let bail = labels.len() - 1;
        Emitter {
            items: Vec::with_capacity((end - start) * 8 + 32),
            cur: Vec::with_capacity((end - start) * 32 + 256),
            labels,
            bail,
            start,
            end,
            region_mode,
            cold: Vec::new(),
        }
    }
    fn new_label(&mut self) -> usize {
        self.labels.push(None);
        self.labels.len() - 1
    }
    fn flush(&mut self) {
        if !self.cur.is_empty() {
            let b = std::mem::take(&mut self.cur);
            self.items.push(Item::Bytes(b));
        }
    }
    fn bind(&mut self, l: usize) {
        self.flush();
        self.labels[l] = Some(self.items.len());
    }
    fn emit(&mut self, b: &[u8]) {
        self.cur.extend_from_slice(b);
    }
    fn i32(&mut self, v: i32) {
        self.cur.extend_from_slice(&v.to_le_bytes());
    }
    fn u32(&mut self, v: u32) {
        self.cur.extend_from_slice(&v.to_le_bytes());
    }
    fn u64(&mut self, v: u64) {
        self.cur.extend_from_slice(&v.to_le_bytes());
    }
    fn jcc(&mut self, cc: Cc, l: usize) {
        self.flush();
        self.items.push(Item::Branch { cc: Some(cc), label: l });
    }
    fn jmp(&mut self, l: usize) {
        self.flush();
        self.items.push(Item::Branch { cc: None, label: l });
    }
    fn rip_lea_rcx(&mut self, l: usize) {
        self.flush();
        self.items.push(Item::RipLea(l));
    }
    fn rel_table(&mut self, labels: Vec<usize>) {
        self.flush();
        self.items.push(Item::RelTable(labels));
    }
    fn mov_eax_imm(&mut self, v: i32) {
        self.emit(&[0xb8]);
        self.i32(v);
    }
    fn jmp_pc(&mut self, target: usize) {
        if target >= self.start && target <= self.end {
            self.jmp(target - self.start);
        } else {
            self.mov_eax_imm(target as i32);
            self.jmp(self.bail);
        }
    }
    fn jcc_pc(&mut self, cc: Cc, target: usize) {
        if target >= self.start && target <= self.end {
            self.jcc(cc, target - self.start);
        } else {
            let skip = self.new_label();
            self.jcc(cc.invert(), skip);
            self.mov_eax_imm(target as i32);
            self.jmp(self.bail);
            self.bind(skip);
        }
    }
    fn finish(mut self) -> Option<Vec<u8>> {
        self.flush();
        let n = self.items.len();
        let mut sizes = Vec::with_capacity(n);
        for it in &self.items {
            sizes.push(match it {
                Item::Bytes(b) => b.len(),
                Item::Branch { .. } => 2,
                Item::RipLea(_) => 7,
                Item::RelTable(ls) => ls.len() * 4,
            });
        }
        let mut offs = vec![0usize; n + 1];
        loop {
            let mut acc = 0usize;
            for i in 0..n {
                offs[i] = acc;
                acc += sizes[i];
            }
            offs[n] = acc;
            let mut changed = false;
            for i in 0..n {
                if let Item::Branch { cc, label } = &self.items[i] {
                    if sizes[i] == 2 {
                        let target = offs[self.labels[*label]?];
                        let rel = target as i64 - (offs[i] as i64 + 2);
                        if rel < -128 || rel > 127 {
                            sizes[i] = if cc.is_some() { 6 } else { 5 };
                            changed = true;
                        }
                    }
                }
            }
            if !changed {
                break;
            }
        }
        let mut out = Vec::with_capacity(offs[n]);
        for (i, it) in self.items.iter().enumerate() {
            match it {
                Item::Bytes(b) => out.extend_from_slice(b),
                Item::RipLea(label) => {
                    let target = offs[self.labels[*label]?];
                    let rel = target as i64 - (offs[i] + 7) as i64;
                    if rel < i32::MIN as i64 || rel > i32::MAX as i64 {
                        return None;
                    }
                    out.extend_from_slice(&[0x48, 0x8d, 0x0d]);
                    out.extend_from_slice(&(rel as i32).to_le_bytes());
                }
                Item::RelTable(labels) => {
                    for &l in labels {
                        let target = offs[self.labels[l]?];
                        let rel = target as i64 - offs[i] as i64;
                        if rel < i32::MIN as i64 || rel > i32::MAX as i64 {
                            return None;
                        }
                        out.extend_from_slice(&(rel as i32).to_le_bytes());
                    }
                }
                Item::Branch { cc, label } => {
                    let target = offs[self.labels[*label]?];
                    let rel = target as i64 - (offs[i] + sizes[i]) as i64;
                    match cc {
                        Some(cc) => {
                            if sizes[i] == 2 {
                                out.push(0x70 + cc.code());
                                out.push(rel as i8 as u8);
                            } else {
                                out.push(0x0f);
                                out.push(0x80 + cc.code());
                                if rel < i32::MIN as i64 || rel > i32::MAX as i64 {
                                    return None;
                                }
                                out.extend_from_slice(&(rel as i32).to_le_bytes());
                            }
                        }
                        None => {
                            if sizes[i] == 2 {
                                out.push(0xeb);
                                out.push(rel as i8 as u8);
                            } else {
                                out.push(0xe9);
                                if rel < i32::MIN as i64 || rel > i32::MAX as i64 {
                                    return None;
                                }
                                out.extend_from_slice(&(rel as i32).to_le_bytes());
                            }
                        }
                    }
                }
            }
        }
        Some(out)
    }

    // ---- instruction encoding ----
    fn lea_rax_r13(&mut self, disp: i64) {
        if disp < i32::MIN as i64 || disp > i32::MAX as i64 {
            // Out-of-range offsets are rejected by the pre-compile checks.
            return;
        }
        if disp >= -128 && disp <= 127 {
            self.emit(&[0x49, 0x8d, 0x45, disp as i8 as u8]);
        } else {
            self.emit(&[0x49, 0x8d, 0x85]);
            self.i32(disp as i32);
        }
    }
    fn lea_rcx_r13(&mut self, disp: i64) {
        if disp >= -128 && disp <= 127 {
            self.emit(&[0x49, 0x8d, 0x4d, disp as i8 as u8]);
        } else {
            self.emit(&[0x49, 0x8d, 0x8d]);
            self.i32(disp as i32);
        }
    }
    fn mov_arg0_ctx(&mut self) {
        if cfg!(windows) {
            self.emit(&[0x48, 0x89, 0xe9]); // mov rcx, rbp
        } else {
            self.emit(&[0x48, 0x89, 0xef]); // mov rdi, rbp
        }
    }
    fn mov_arg1_rax(&mut self) {
        if cfg!(windows) {
            self.emit(&[0x48, 0x89, 0xc2]); // mov rdx, rax
        } else {
            self.emit(&[0x48, 0x89, 0xc6]); // mov rsi, rax
        }
    }
    fn mov_arg1_rdx_from_rcx(&mut self) {
        // Unix: arg1=lo is rsi (from rax), arg2=hi is rdx (from rcx)
        if cfg!(windows) {
            self.emit(&[0x48, 0x89, 0xca]); // mov rdx, rcx (lo already rdx? not used)
        } else {
            self.emit(&[0x48, 0x89, 0xca]); // mov rdx, rcx
        }
    }
    fn mov_arg2_rcx(&mut self) {
        if cfg!(windows) {
            self.emit(&[0x49, 0x89, 0xc8]); // mov r8, rcx
        } else {
            self.emit(&[0x48, 0x89, 0xca]); // mov rdx, rcx
        }
    }
    fn movzx_out_arg(&mut self) {
        if cfg!(windows) {
            self.movzx_edx_r12_rax();
        } else {
            self.movzx_esi_r12_rax();
        }
    }
    fn call_ctx(&mut self, off: i32) {
        self.emit(&[0xff, 0x95]);
        self.i32(off);
    }
    fn cmp_rax_ctx(&mut self, off: i32) {
        self.emit(&[0x48, 0x3b, 0x85]);
        self.i32(off);
    }
    fn cmp_rcx_ctx(&mut self, off: i32) {
        self.emit(&[0x48, 0x3b, 0x8d]);
        self.i32(off);
    }
    fn mov_r12_ctx(&mut self, off: i32) {
        self.emit(&[0x4c, 0x8b, 0xa5]);
        self.i32(off);
    }
    fn mov_ctx_r13(&mut self, off: i32) {
        self.emit(&[0x4c, 0x89, 0xad]);
        self.i32(off);
    }
    fn mov_r13_ctx(&mut self, off: i32) {
        self.emit(&[0x4c, 0x8b, 0xad]);
        self.i32(off);
    }
    fn mov_r14_ctx(&mut self, off: i32) {
        self.emit(&[0x4c, 0x8b, 0xb5]);
        self.i32(off);
    }
    fn mov_r15_ctx(&mut self, off: i32) {
        self.emit(&[0x4c, 0x8b, 0xbd]);
        self.i32(off);
    }
    fn mov_rbx_ctx(&mut self, off: i32) {
        self.emit(&[0x48, 0x8b, 0x9d]);
        self.i32(off);
    }
    fn mov_rsi_ctx(&mut self, off: i32) {
        self.emit(&[0x48, 0x8b, 0xb5]);
        self.i32(off);
    }
    fn mov_arg1_imm(&mut self, v: i32) {
        if cfg!(windows) {
            self.emit(&[0xba]); // mov edx, imm32
            self.i32(v);
        } else {
            self.emit(&[0xbe]); // mov esi, imm32
            self.i32(v);
        }
    }
    /// Flush hot registers, call a slow-path helper(ctx, pc), then reload them.
    fn call_helper(&mut self, off: i32, pc: usize) {
        self.mov_ctx_r13(OFF_A);
        self.mov_ctx_r14(OFF_STEPS);
        self.mov_ctx_r15(OFF_DISP);
        self.mov_ctx_rbx(OFF_MIN);
        self.mov_ctx_rsi(OFF_MAX);
        self.mov_arg1_imm(pc as i32);
        self.mov_arg0_ctx();
        self.call_ctx(off);
        self.test_eax();
        self.jcc(Cc::Jne, self.bail);
        self.mov_r12_ctx(OFF_ORIGIN);
        self.mov_r13_ctx(OFF_A);
        self.mov_r14_ctx(OFF_STEPS);
        self.mov_r15_ctx(OFF_DISP);
        self.mov_rbx_ctx(OFF_MIN);
        self.mov_rsi_ctx(OFF_MAX);
    }
    fn mov_ctx_r14(&mut self, off: i32) {
        self.emit(&[0x4c, 0x89, 0xb5]);
        self.i32(off);
    }
    fn mov_ctx_r15(&mut self, off: i32) {
        self.emit(&[0x4c, 0x89, 0xbd]);
        self.i32(off);
    }
    fn mov_ctx_rbx(&mut self, off: i32) {
        self.emit(&[0x48, 0x89, 0x9d]);
        self.i32(off);
    }
    fn mov_ctx_rsi(&mut self, off: i32) {
        self.emit(&[0x48, 0x89, 0xb5]);
        self.i32(off);
    }
    fn mov_eax_ctx(&mut self, off: i32) {
        self.emit(&[0x8b, 0x85]);
        self.i32(off);
    }
    fn mov_rdx_rax(&mut self) {
        self.emit(&[0x48, 0x89, 0xc2]);
    }
    fn add_r13_imm(&mut self, v: i32) {
        self.emit(&[0x49, 0x81, 0xc5]);
        self.i32(v);
    }
    fn add_r14_imm(&mut self, v: u64) {
        if v == 0 {
            return;
        }
        if v <= i32::MAX as u64 {
            self.emit(&[0x49, 0x81, 0xc6]);
            self.i32(v as i32);
        } else {
            self.emit(&[0x48, 0xb8]);
            self.u64(v);
            self.emit(&[0x49, 0x01, 0xc6]);
        }
    }
    fn imul_edx_eax_imm(&mut self, v: i32) {
        self.emit(&[0x69, 0xd0]);
        self.i32(v);
    }
    fn imul_ecx_edx_imm(&mut self, v: i32) {
        self.emit(&[0x69, 0xca]);
        self.i32(v);
    }
    fn imul_rdx_rax_imm(&mut self, v: i32) {
        self.emit(&[0x48, 0x69, 0xd0]);
        self.i32(v);
    }
    fn imul_rdx_rdx_const(&mut self, v: u64) {
        if v <= i32::MAX as u64 {
            self.emit(&[0x48, 0x69, 0xd2]);
            self.i32(v as i32);
        } else {
            self.emit(&[0x48, 0xb9]);
            self.u64(v);
            self.emit(&[0x48, 0x0f, 0xaf, 0xd1]);
        }
    }
    fn and_edx_0xff(&mut self) {
        self.emit(&[0x81, 0xe2, 0xff, 0x00, 0x00, 0x00]);
    }
    fn movzx_eax_r12_rax(&mut self) {
        self.emit(&[0x49, 0x0f, 0xb6, 0x04, 0x04]);
    }
    fn movzx_edx_r12_rax(&mut self) {
        self.emit(&[0x49, 0x0f, 0xb6, 0x14, 0x04]);
    }
    fn movzx_esi_r12_rax(&mut self) {
        self.emit(&[0x49, 0x0f, 0xb6, 0x34, 0x04]);
    }
    fn movzx_ecx_r12_rax(&mut self) {
        self.emit(&[0x49, 0x0f, 0xb6, 0x0c, 0x04]);
    }
    fn store_dl_r12_rax(&mut self) {
        self.emit(&[0x49, 0x88, 0x14, 0x04]);
    }
    fn store_al_r12_rcx(&mut self) {
        self.emit(&[0x49, 0x88, 0x04, 0x0c]);
    }
    fn store_zero_r12_rax(&mut self) {
        self.emit(&[0x49, 0xc6, 0x04, 0x04, 0x00]);
    }
    fn add_imm8_r12_rax(&mut self, v: u8) {
        self.emit(&[0x49, 0x80, 0x04, 0x04, v]);
    }
    fn add_cl_r12_rax(&mut self) {
        self.emit(&[0x49, 0x00, 0x0c, 0x04]);
    }
    fn test_eax(&mut self) {
        self.emit(&[0x85, 0xc0]);
    }
    fn update_min_rax(&mut self) {
        self.emit(&[0x48, 0x39, 0xd8]); // cmp rax, rbx
        self.emit(&[0x48, 0x0f, 0x4c, 0xd8]); // cmovl rbx, rax
    }
    fn update_max_rax(&mut self) {
        self.emit(&[0x48, 0x39, 0xf0]); // cmp rax, rsi
        self.emit(&[0x48, 0x0f, 0x4f, 0xf0]); // cmovg rsi, rax
    }
    fn update_min_r13(&mut self) {
        self.emit(&[0x49, 0x39, 0xdd]); // cmp r13, rbx
        self.emit(&[0x49, 0x0f, 0x4c, 0xdd]); // cmovl rbx, r13
    }
    fn update_max_r13(&mut self) {
        self.emit(&[0x49, 0x39, 0xf5]); // cmp r13, rsi
        self.emit(&[0x49, 0x0f, 0x4f, 0xf5]); // cmovg rsi, r13
    }

    // ---- compact helpers for inline loop fast paths ----
    fn test_ecx(&mut self) {
        self.emit(&[0x85, 0xc9]);
    }
    fn lea_rdx_r13(&mut self, disp: i64) {
        if disp >= -128 && disp <= 127 {
            self.emit(&[0x49, 0x8d, 0x55, disp as i8 as u8]);
        } else {
            self.emit(&[0x49, 0x8d, 0x95]);
            self.i32(disp as i32);
        }
    }
    fn lea_rax_rdx(&mut self, disp: i32) {
        if disp >= -128 && disp <= 127 {
            self.emit(&[0x48, 0x8d, 0x42, disp as i8 as u8]);
        } else {
            self.emit(&[0x48, 0x8d, 0x82]);
            self.i32(disp);
        }
    }
    fn idx_off(&mut self, prefix: &[u8], disp: i32, tail: Option<u8>) {
        if disp == 0 {
            self.emit(prefix);
            self.emit(&[0x14]);
        } else if disp >= -128 && disp <= 127 {
            let mut v = prefix.to_vec();
            v[prefix.len() - 1] += 0x40; // mod=01
            self.emit(&v);
            self.emit(&[0x14, disp as i8 as u8]);
        } else {
            let mut v = prefix.to_vec();
            v[prefix.len() - 1] += 0x80; // mod=10
            self.emit(&v);
            self.emit(&[0x14]);
            self.i32(disp);
        }
        if let Some(b) = tail {
            self.emit(&[b]);
        }
    }
    fn movzx_ecx_r12_rdx_off(&mut self, disp: i32) {
        self.idx_off(&[0x49, 0x0f, 0xb6, 0x0c], disp, None);
    }
    fn movzx_eax_r12_rdx_off(&mut self, disp: i32) {
        self.idx_off(&[0x49, 0x0f, 0xb6, 0x04], disp, None);
    }
    fn movzx_esi_r12_rdx_off(&mut self, disp: i32) {
        self.idx_off(&[0x49, 0x0f, 0xb6, 0x34], disp, None);
    }
    fn movzx_edi_r12_rdx_off(&mut self, disp: i32) {
        self.idx_off(&[0x49, 0x0f, 0xb6, 0x3c], disp, None);
    }
    fn store_r11b_r12_rdx_off(&mut self, disp: i32) {
        self.idx_off(&[0x45, 0x88, 0x1c], disp, None);
    }
    fn store_sil_r12_rdx_off(&mut self, disp: i32) {
        self.idx_off(&[0x41, 0x88, 0x34], disp, None);
    }
    fn store_al_r12_rdx_off(&mut self, disp: i32) {
        self.idx_off(&[0x41, 0x88, 0x04], disp, None);
    }
    fn store_imm8_r12_rdx_off(&mut self, disp: i32, v: u8) {
        self.idx_off(&[0x41, 0xc6, 0x04], disp, Some(v));
    }
    fn add_sil_r12_rdx_off(&mut self, disp: i32) {
        self.idx_off(&[0x41, 0x00, 0x34], disp, None);
    }
    fn add_al_r12_rdx_off(&mut self, disp: i32) {
        self.idx_off(&[0x41, 0x00, 0x04], disp, None);
    }
    fn xor_esi_esi(&mut self) {
        self.emit(&[0x31, 0xf6]);
    }
    fn xor_r10d_r10d(&mut self) {
        self.emit(&[0x45, 0x31, 0xd2]);
    }
    fn shl_rsi_8(&mut self) {
        self.emit(&[0x48, 0xc1, 0xe6, 0x08]);
    }
    fn or_rsi_rcx(&mut self) {
        self.emit(&[0x48, 0x09, 0xce]);
    }
    fn mov_r11_rsi(&mut self) {
        self.emit(&[0x49, 0x89, 0xf3]);
    }
    fn add_r11_imm(&mut self, v: i64) {
        if v == 0 {
            return;
        }
        if v <= 127 {
            self.emit(&[0x49, 0x83, 0xc3, v as u8]);
        } else {
            self.emit(&[0x49, 0x81, 0xc3]);
            self.i32(v as i32);
        }
    }
    fn mov_rcx_imm64(&mut self, v: u64) {
        self.emit(&[0x48, 0xb9]);
        self.u64(v);
    }
    fn imul_r11_rcx(&mut self) {
        self.emit(&[0x4c, 0x0f, 0xaf, 0xd9]);
    }
    fn xor_edi_edi(&mut self) {
        self.emit(&[0x31, 0xff]);
    }
    fn shl_rdi_8(&mut self) {
        self.emit(&[0x48, 0xc1, 0xe7, 0x08]);
    }
    fn or_rdi_rcx(&mut self) {
        self.emit(&[0x48, 0x09, 0xcf]);
    }
    fn cmp_qword_r10_rdi(&mut self, disp: i32) {
        self.emit(&[0x49, 0x39, 0x7a, disp as u8]);
    }
    fn mov_ctx_rdi(&mut self, off: i32) {
        self.emit(&[0x48, 0x89, 0xbd]);
        self.i32(off);
    }
    fn mov_rdi_rax(&mut self) {
        self.emit(&[0x48, 0x89, 0xc7]);
    }
    fn add_r14_rdi(&mut self) {
        self.emit(&[0x49, 0x01, 0xfe]);
    }
    fn xor_r8d_r8d(&mut self) {
        self.emit(&[0x45, 0x31, 0xc0]);
    }
    fn shl_r8_8(&mut self) {
        self.emit(&[0x49, 0xc1, 0xe0, 0x08]);
    }
    fn or_r8_rcx(&mut self) {
        self.emit(&[0x49, 0x09, 0xc8]);
    }
    fn mov_r10_off_r8(&mut self, disp: i32) {
        self.emit(&[0x4d, 0x89, 0x42, disp as u8]);
    }
    fn mov_r8d_ecx(&mut self) {
        self.emit(&[0x41, 0x89, 0xc8]);
    }
    fn shr_r8d_1(&mut self) {
        self.emit(&[0x41, 0xd1, 0xe8]);
    }
    fn movzx_r8d_r12_rdx_off(&mut self, disp: i32) {
        self.idx_off(&[0x4d, 0x0f, 0xb6, 0x04], disp, None);
    }
    fn cmp_eax_r8d(&mut self) {
        self.emit(&[0x44, 0x39, 0xc0]);
    }
    fn cmovg_eax_r8d(&mut self) {
        self.emit(&[0x41, 0x0f, 0x4f, 0xc0]);
    }
    fn cmp_ecx_r8d(&mut self) {
        self.emit(&[0x44, 0x39, 0xc1]);
    }
    fn sub_r11d_r8d(&mut self) {
        self.emit(&[0x45, 0x29, 0xc3]);
    }
    fn sub_r8d_eax(&mut self) {
        self.emit(&[0x41, 0x29, 0xc0]);
    }
    fn add_r8b_r12_rdx_off(&mut self, disp: i32) {
        self.idx_off(&[0x45, 0x00, 0x04], disp, None);
    }
    fn store_r8b_r12_rdx_off(&mut self, disp: i32) {
        self.idx_off(&[0x45, 0x88, 0x04], disp, None);
    }
    fn mov_r10d_r8d(&mut self) {
        self.emit(&[0x45, 0x89, 0xc2]);
    }
    fn shr_r11_48(&mut self) {
        self.emit(&[0x49, 0xc1, 0xeb, 0x30]);
    }
    fn shl_r11_5(&mut self) {
        self.emit(&[0x49, 0xc1, 0xe3, 0x05]);
    }
    fn shr_r11_8(&mut self) {
        self.emit(&[0x49, 0xc1, 0xeb, 0x08]);
    }
    fn mov_r10_ctx_field(&mut self, off: i32) {
        // mov r10, [rbp + off]
        self.emit(&[0x4c, 0x8b, 0x95]);
        self.i32(off);
    }
    fn add_r10_r11(&mut self) {
        self.emit(&[0x4d, 0x01, 0xda]);
    }
    fn movzx_ecx_word_r10(&mut self) {
        self.emit(&[0x41, 0x0f, 0xb7, 0x0a]);
    }
    fn cmp_ecx_imm(&mut self, v: i32) {
        self.emit(&[0x81, 0xf9]);
        self.i32(v);
    }
    fn cmp_qword_r10_rsi(&mut self, disp: i32) {
        self.emit(&[0x49, 0x39, 0x72, disp as u8]);
    }
    fn mov_r11_r10_off(&mut self, disp: i32) {
        self.emit(&[0x4d, 0x8b, 0x5a, disp as u8]);
    }
    fn mov_rax_r10_off(&mut self, disp: i32) {
        self.emit(&[0x49, 0x8b, 0x42, disp as u8]);
    }
    fn mov_rsi_rax(&mut self) {
        self.emit(&[0x48, 0x89, 0xc6]);
    }
    fn add_r14_rsi(&mut self) {
        self.emit(&[0x49, 0x01, 0xf6]);
    }
    fn add_r14_r10(&mut self) {
        self.emit(&[0x4d, 0x01, 0xd6]);
    }
    fn inc_r15(&mut self) {
        self.emit(&[0x49, 0xff, 0xc7]);
    }
    fn mov_rax_imm64(&mut self, v: u64) {
        self.emit(&[0x48, 0xb8]);
        self.u64(v);
    }
    fn mov_ctx_rax(&mut self, off: i32) {
        self.emit(&[0x48, 0x89, 0x85]);
        self.i32(off);
    }
    fn mov_word_ctx_imm16(&mut self, off: i32, v: u16) {
        self.emit(&[0x66, 0xc7, 0x85]);
        self.i32(off);
        self.emit(&v.to_le_bytes());
    }
    fn cmp_qword_rbp_imm8(&mut self, off: i32, v: i8) {
        self.emit(&[0x48, 0x83, 0xbd]);
        self.i32(off);
        self.emit(&[v as u8]);
    }
    fn cmp_qword_rbp_imm32(&mut self, off: i32, v: i32) {
        self.emit(&[0x48, 0x81, 0xbd]);
        self.i32(off);
        self.i32(v);
    }
    fn mov_rdi_ctx(&mut self, off: i32) {
        self.emit(&[0x48, 0x8b, 0xbd]);
        self.i32(off);
    }
    fn movzx_eax_word_ctx(&mut self, off: i32) {
        self.emit(&[0x0f, 0xb7, 0x85]);
        self.i32(off);
    }
    fn mov_r11_rdi(&mut self) {
        self.emit(&[0x49, 0x89, 0xfb]);
    }
    fn add_r11_rax(&mut self) {
        self.emit(&[0x49, 0x01, 0xc3]);
    }
    fn mov_word_r10_ax(&mut self) {
        self.emit(&[0x66, 0x41, 0x89, 0x02]);
    }
    fn mov_r10_off_rdi(&mut self, disp: i32) {
        self.emit(&[0x49, 0x89, 0x7a, disp as u8]);
    }
    fn mov_r10_off_rsi(&mut self, disp: i32) {
        self.emit(&[0x49, 0x89, 0x72, disp as u8]);
    }
    fn mov_r10_off_rcx(&mut self, disp: i32) {
        self.emit(&[0x49, 0x89, 0x4a, disp as u8]);
    }
    fn mov_rax_ctx(&mut self, off: i32) {
        self.emit(&[0x48, 0x8b, 0x85]);
        self.i32(off);
    }
    fn mov_rcx_r14(&mut self) {
        self.emit(&[0x4c, 0x89, 0xf1]);
    }
    fn sub_rcx_rax(&mut self) {
        self.emit(&[0x48, 0x29, 0xc1]);
    }
    fn mov_ctx_qword_imm32(&mut self, off: i32, v: i32) {
        self.emit(&[0x48, 0xc7, 0x85]);
        self.i32(off);
        self.i32(v);
    }
    fn mov_esi_ecx(&mut self) {
        self.emit(&[0x89, 0xce]);
    }
    fn shr_esi_1(&mut self) {
        self.emit(&[0xd1, 0xee]);
    }
    fn mov_eax_ecx(&mut self) {
        self.emit(&[0x89, 0xc8]);
    }
    fn and_eax_1(&mut self) {
        self.emit(&[0x83, 0xe0, 0x01]);
    }
    fn mov_eax_esi(&mut self) {
        self.emit(&[0x89, 0xf0]);
    }
    fn mov_edi_ecx(&mut self) {
        self.emit(&[0x89, 0xcf]);
    }
    fn and_edi_1(&mut self) {
        self.emit(&[0x83, 0xe7, 0x01]);
    }
    fn imul_eax_imm32(&mut self, v: i32) {
        self.emit(&[0x69, 0xc0]);
        self.i32(v);
    }
    fn imul_edi_imm32(&mut self, v: i32) {
        self.emit(&[0x69, 0xff]);
        self.i32(v);
    }
    fn imul_r10d_imm32(&mut self, v: i32) {
        self.emit(&[0x45, 0x69, 0xd2]);
        self.i32(v);
    }
    fn add_eax_edi(&mut self) {
        self.emit(&[0x01, 0xf8]);
    }
    fn add_eax_imm32(&mut self, v: i32) {
        self.emit(&[0x05]);
        self.i32(v);
    }
    fn mov_r10d_esi(&mut self) {
        self.emit(&[0x41, 0x89, 0xf2]);
    }
    fn mov_r10d_eax(&mut self) {
        self.emit(&[0x41, 0x89, 0xc2]);
    }
    fn cmp_eax_esi(&mut self) {
        self.emit(&[0x39, 0xf0]);
    }
    fn cmovg_eax_esi(&mut self) {
        self.emit(&[0x0f, 0x4f, 0xc6]);
    }
    fn cmp_ecx_esi(&mut self) {
        self.emit(&[0x39, 0xf1]);
    }
    fn mov_r11d_ecx(&mut self) {
        self.emit(&[0x41, 0x89, 0xcb]);
    }
    fn sub_r11d_esi(&mut self) {
        self.emit(&[0x41, 0x29, 0xf3]);
    }
    fn dec_r11d(&mut self) {
        self.emit(&[0x41, 0xff, 0xcb]);
    }
    fn add_r11d_edi(&mut self) {
        self.emit(&[0x41, 0x01, 0xfb]);
    }
    fn add_r11d_r11d(&mut self) {
        self.emit(&[0x45, 0x01, 0xdb]);
    }
    fn add_r11d_imm32(&mut self, v: i32) {
        self.emit(&[0x41, 0x81, 0xc3]);
        self.i32(v);
    }
    fn add_r10d_r11d(&mut self) {
        self.emit(&[0x45, 0x01, 0xda]);
    }
    fn add_r10d_edi(&mut self) {
        self.emit(&[0x41, 0x01, 0xfa]);
    }
    fn add_r10d_imm32(&mut self, v: i32) {
        self.emit(&[0x41, 0x81, 0xc2]);
        self.i32(v);
    }
    fn sub_esi_eax(&mut self) {
        self.emit(&[0x29, 0xc6]);
    }

    /// Ensure r13 + off is within the valid tape range and leave rax = that address.
    fn ensure_addr(&mut self, off: i64, pc: usize) {
        self.lea_rax_r13(off);
        let slow = self.new_label();
        let ok = self.new_label();
        self.cmp_rax_ctx(OFF_LO);
        self.jcc(Cc::Jl, slow);
        self.cmp_rax_ctx(OFF_HI);
        self.jcc(Cc::Jge, slow);
        self.cold.push(ColdStub::EnsureAddr { label: slow, cont: ok, off, pc });
        self.bind(ok);
    }

    /// Ensure [r13+lo, r13+hi] is within the valid tape range; rax/rcx are clobbered.
    fn ensure_range(&mut self, lo: i64, hi: i64, pc: usize) {
        self.lea_rax_r13(lo);
        self.lea_rcx_r13(hi);
        let slow = self.new_label();
        let ok = self.new_label();
        self.cmp_rax_ctx(OFF_LO);
        self.jcc(Cc::Jl, slow);
        self.cmp_rcx_ctx(OFF_HI);
        self.jcc(Cc::Jge, slow);
        self.cold.push(ColdStub::EnsureRange { label: slow, cont: ok, lo, hi, pc });
        self.bind(ok);
    }

    /// Emit out-of-line tape-growth stubs after the main body and epilogue.
    fn emit_cold_stubs(&mut self) {
        let cold = std::mem::take(&mut self.cold);
        for stub in cold {
            match stub {
                ColdStub::EnsureAddr { label, cont, off, pc } => {
                    self.bind(label);
                    // rax already holds the out-of-range address.
                    // Preserve max_addr across the call on caller-saved-rsi ABIs.
                    self.mov_ctx_rsi(OFF_MAX);
                    self.mov_arg1_rax();
                    self.mov_arg0_ctx();
                    self.call_ctx(OFF_FENS);
                    self.test_eax();
                    self.jcc(Cc::Jne, self.bail);
                    self.mov_r12_ctx(OFF_ORIGIN);
                    self.mov_rsi_ctx(OFF_MAX);
                    self.lea_rax_r13(off);
                    self.jmp(cont);
                }
                ColdStub::EnsureRange { label, cont, lo, hi, pc } => {
                    self.bind(label);
                    self.mov_ctx_rsi(OFF_MAX);
                    if cfg!(windows) {
                        self.mov_arg1_rax(); // rdx = lo
                        self.mov_arg2_rcx(); // r8 = hi
                    } else {
                        self.mov_arg1_rax(); // rsi = lo
                        self.mov_arg2_rcx(); // rdx = hi
                    }
                    self.mov_arg0_ctx();
                    self.call_ctx(OFF_FENSR);
                    self.test_eax();
                    self.jcc(Cc::Jne, self.bail);
                    self.mov_r12_ctx(OFF_ORIGIN);
                    self.mov_rsi_ctx(OFF_MAX);
                    self.lea_rax_r13(lo);
                    self.lea_rcx_r13(hi);
                    self.jmp(cont);
                }
            }
        }
    }
}

fn validate_op(prog: &Program, op: &Op, nops: usize) -> bool {
    let base = op.a as i64;
    match op.tag {
        OP_ADD | OP_MOVE | OP_OUT | OP_IN | OP_CLEAR | OP_SET | OP_NOP | OP_JZ | OP_JNZ
        | OP_CACHE_JZ | OP_CACHE_JNZ | OP_IF_CLEAR | OP_SCAN | OP_BYTE | OP_WALK => {}
        OP_LINEAR => {
            if prog.linear.get(op.b as usize).is_none() {
                return false;
            }
        }
        _ => return false,
    }
    match op.tag {
        OP_LINEAR => {
            let info = &prog.linear[op.b as usize];
            let lo = base + info.low as i64;
            let hi = base + info.high as i64;
            if lo < i32::MIN as i64 || hi > i32::MAX as i64 {
                return false;
            }
            for &(toff, _) in &info.targets {
                let d = base + toff as i64;
                if d < i32::MIN as i64 || d > i32::MAX as i64 {
                    return false;
                }
            }
        }
        OP_JZ | OP_JNZ | OP_CACHE_JZ | OP_CACHE_JNZ => {
            if op.b < 0 || op.b as usize > nops {
                return false;
            }
            if (op.tag == OP_CACHE_JZ || op.tag == OP_CACHE_JNZ)
                && (op.aux as usize) >= prog.cache.len()
            {
                return false;
            }
        }
        OP_IF_CLEAR => {
            let d = op.b as i64;
            let lo = base.min(base + d);
            let hi = base.max(base + d);
            if lo < i32::MIN as i64 || hi > i32::MAX as i64 {
                return false;
            }
            if 3 + 2 * d.abs() > i32::MAX as i64 {
                return false;
            }
        }
        OP_BYTE => {
            if op.b < 0 || op.b as usize >= prog.byte.len() {
                return false;
            }
        }
        OP_WALK => {
            if op.b < 0 || op.b as usize >= prog.walk.len() {
                return false;
            }
        }
        _ => {}
    }
    true
}

fn estimate_op(op: &Op) -> u64 {
    match op.tag {
        OP_ADD | OP_MOVE | OP_SET | OP_OUT | OP_IN => 72,
        OP_NOP => 8,
        OP_CLEAR => 112,
        OP_LINEAR => 224,
        OP_IF_CLEAR => 176,
        OP_JZ | OP_JNZ => 72,
        OP_CACHE_JZ | OP_CACHE_JNZ | OP_SCAN | OP_BYTE | OP_WALK => 144,
        _ => 0,
    }
}

fn estimate_range(prog: &Program, start: usize, end: usize, nops: usize) -> Option<u64> {
    let mut total = 0u64;
    for op in &prog.ops[start..end] {
        if !validate_op(prog, op, nops) {
            return None;
        }
        total += estimate_op(op);
    }
    Some(total)
}

fn compile_range(
    prog: &Program,
    start: usize,
    end: usize,
    region_mode: bool,
    verbose: bool,
) -> Option<Vec<u8>> {
    let nops = prog.ops.len();
    for op in &prog.ops[start..end] {
        if !validate_op(prog, op, nops) {
            return None;
        }
    }
    let mut e = Emitter::new(start, end, region_mode);
    // prologue
    e.emit(&[0x55, 0x53, 0x56, 0x57, 0x41, 0x54, 0x41, 0x55, 0x41, 0x56, 0x41, 0x57]);
    e.emit(&[0x48, 0x83, 0xec, 0x28]);
    if cfg!(windows) {
        e.emit(&[0x48, 0x89, 0xcd]); // mov rbp, rcx
        e.emit(&[0x49, 0x89, 0xd2]); // mov r10, rdx (entry index)
    } else {
        e.emit(&[0x48, 0x89, 0xfd]); // mov rbp, rdi
        e.emit(&[0x49, 0x89, 0xf2]); // mov r10, rsi (entry index)
    }
    e.mov_r12_ctx(OFF_ORIGIN);
    e.emit(&[0x4c, 0x8b, 0xad]); // mov r13, [rbp+OFF_A]
    e.i32(OFF_A);
    e.emit(&[0x4c, 0x8b, 0xb5]); // mov r14, [rbp+OFF_STEPS]
    e.i32(OFF_STEPS);
    e.emit(&[0x4c, 0x8b, 0xbd]); // mov r15, [rbp+OFF_DISP]
    e.i32(OFF_DISP);
    e.emit(&[0x48, 0x8b, 0x9d]); // mov rbx, [rbp+OFF_MIN]
    e.i32(OFF_MIN);
    e.emit(&[0x48, 0x8b, 0xb5]); // mov rsi, [rbp+OFF_MAX]
    e.i32(OFF_MAX);
    // Dispatch to pc offset in r10; 0 falls through to the first op.
    e.emit(&[0x4d, 0x85, 0xd2]); // test r10, r10
    e.jcc(Cc::Je, 0);
    let table_label = e.new_label();
    e.rip_lea_rcx(table_label);
    e.emit(&[0x4a, 0x63, 0x04, 0x91]); // movsxd rax, dword [rcx+r10*4]
    e.emit(&[0x48, 0x01, 0xc8]); // add rax, rcx
    e.emit(&[0xff, 0xe0]); // jmp rax

    let count = end - start;
    let mut next_progress = if count >= 100_000 { count / 10 } else { usize::MAX };
    for pc in start..end {
        let rel_pc = pc - start;
        if rel_pc == next_progress {
            if verbose {
                eprintln!(
                    "[bfr] native: emit {pc}/{end} ({:.1}%)",
                    100.0 * rel_pc as f64 / count as f64
                );
            }
            next_progress += (count / 10).max(1);
        }
        e.bind(rel_pc);
        let op = prog.ops[pc];
        match op.tag {
            OP_NOP => {
                e.add_r14_imm(op.w as u64);
            }
            OP_ADD => {
                e.ensure_addr(op.a as i64, pc);
                e.add_imm8_r12_rax(op.b as u8);
                e.add_r14_imm(op.w as u64);
                e.update_min_rax();
                e.update_max_rax();
                e.emit(&[0x49, 0xff, 0xc7]); // inc r15
            }
            OP_MOVE => {
                e.add_r13_imm(op.a);
                e.ensure_addr(0, pc);
                e.add_r14_imm(op.w as u64);
                e.update_min_r13();
                e.update_max_r13();
                e.emit(&[0x49, 0xff, 0xc7]);
            }
            OP_SET => {
                e.ensure_addr(op.a as i64, pc);
                e.emit(&[0x49, 0xc6, 0x04, 0x04, 0x00]);
                e.emit(&[0x49, 0x80, 0x04, 0x04, op.b as u8]);
                e.add_r14_imm(op.w as u64);
                e.update_min_rax();
                e.update_max_rax();
                e.emit(&[0x49, 0xff, 0xc7]);
            }
            OP_CLEAR => {
                let iter_w = if op.aux != 0 { op.aux as u64 } else { 2 };
                e.ensure_addr(op.a as i64, pc);
                e.update_min_rax();
                e.update_max_rax();
                e.movzx_eax_r12_rax();
                e.add_r14_imm(op.w as u64);
                let done = e.new_label();
                e.test_eax();
                e.jcc(Cc::Je, done);
                e.imul_rdx_rax_imm(iter_w.min(i32::MAX as u64) as i32);
                e.emit(&[0x49, 0x01, 0xd6]); // add r14, rdx
                e.lea_rax_r13(op.a as i64);
                e.store_zero_r12_rax();
                e.bind(done);
                e.emit(&[0x49, 0xff, 0xc7]);
            }
            OP_SCAN => {
                e.call_helper(OFF_FSCAN, pc);
            }
            OP_BYTE => {
                let info = &prog.byte[op.b as usize];
                let a = op.a as i64;
                e.ensure_addr(a, pc);
                e.update_min_rax();
                e.update_max_rax();
                e.movzx_ecx_r12_rax();
                e.test_ecx();
                let l_zero = e.new_label();
                e.jcc(Cc::Je, l_zero);
                e.ensure_range(a + info.low as i64, a + info.high as i64, pc);
                e.lea_rdx_r13(a);
                e.movzx_ecx_r12_rdx_off(0);
                e.movzx_eax_r12_rdx_off(info.flag as i32);
                e.test_eax();
                let l_slow = e.new_label();
                e.jcc(Cc::Jne, l_slow);
                e.movzx_eax_r12_rdx_off(info.join as i32);
                e.test_eax();
                e.jcc(Cc::Jne, l_slow);
                if info.kind == 1 {
                    e.mov_r8d_ecx();
                    e.shr_r8d_1();
                    e.add_r8b_r12_rdx_off(info.operand as i32);
                    e.mov_eax_ecx();
                    e.and_eax_1();
                    e.add_al_r12_rdx_off(info.result as i32);
                    e.store_imm8_r12_rdx_off(0, 0);
                    if info.pair_cost != 0 {
                        e.mov_r10d_r8d();
                        e.imul_r10d_imm32(info.pair_cost as i32);
                    } else {
                        e.xor_r10d_r10d();
                    }
                    if info.tail_cost != 0 {
                        e.mov_edi_ecx();
                        e.and_edi_1();
                        e.imul_edi_imm32(info.tail_cost as i32);
                        e.add_r10d_edi();
                    }
                    e.add_r10d_imm32(op.w as i32);
                } else {
                    e.movzx_r8d_r12_rdx_off(info.operand as i32);
                    e.movzx_edi_r12_rdx_off(info.result as i32);
                    e.mov_eax_ecx();
                    e.cmp_eax_r8d();
                    e.cmovg_eax_r8d();
                    if info.pair_cost != 0 {
                        e.mov_r10d_eax();
                        e.imul_r10d_imm32(info.pair_cost as i32);
                    } else {
                        e.xor_r10d_r10d();
                    }
                    e.cmp_ecx_r8d();
                    let l_no_tail = e.new_label();
                    e.jcc(Cc::Jle, l_no_tail);
                    e.mov_r11d_ecx();
                    e.sub_r11d_r8d();
                    e.dec_r11d();
                    e.add_r11d_edi();
                    e.add_r11d_r11d();
                    if info.tail_cost != 0 {
                        e.add_r11d_imm32(info.tail_cost as i32);
                    }
                    e.add_r10d_r11d();
                    e.store_imm8_r12_rdx_off(info.result as i32, if info.kind == 2 { 1 } else { 0 });
                    e.bind(l_no_tail);
                    e.sub_r8d_eax();
                    e.store_r8b_r12_rdx_off(info.operand as i32);
                    e.store_imm8_r12_rdx_off(0, 0);
                    e.add_r10d_imm32(op.w as i32);
                }
                e.add_r14_r10();
                e.lea_rax_rdx(info.low);
                e.update_min_rax();
                e.lea_rax_rdx(info.high);
                e.update_max_rax();
                e.inc_r15();
                let l_done = e.new_label();
                e.jmp(l_done);
                e.bind(l_slow);
                e.call_helper(OFF_FBYTE, pc);
                e.jmp(l_done);
                e.bind(l_zero);
                e.add_r14_imm(op.w as u64);
                e.inc_r15();
                e.bind(l_done);
            }
            OP_WALK => {
                e.call_helper(OFF_FWALK, pc);
            }
            OP_LINEAR => {
                let info = &prog.linear[op.b as usize];
                if info.even {
                    e.call_helper(OFF_FLINEAR_EVEN, pc);
                    continue;
                }
                let off = op.a as i64;
                e.ensure_addr(off, pc);
                e.update_min_rax();
                e.update_max_rax();
                e.movzx_eax_r12_rax();
                e.add_r14_imm(op.w as u64);
                let done = e.new_label();
                e.test_eax();
                e.jcc(Cc::Je, done);
                e.ensure_range(off + info.low as i64, off + info.high as i64, pc);
                e.lea_rax_r13(off);
                e.movzx_eax_r12_rax();
                e.imul_edx_eax_imm(info.factor as i32);
                e.and_edx_0xff();
                // Keep n*iter_weight in r8 so rdx=n stays available for the target cells.
                e.emit(&[0x49, 0x89, 0xd0]); // mov r8, rdx
                if info.iter_weight <= i32::MAX as u64 {
                    e.emit(&[0x4d, 0x69, 0xc0]);
                    e.i32(info.iter_weight as i32);
                } else {
                    e.emit(&[0x49, 0xb9]);
                    e.u64(info.iter_weight);
                    e.emit(&[0x4d, 0x0f, 0xaf, 0xc1]);
                }
                e.emit(&[0x4d, 0x01, 0xc6]); // add r14, r8
                for &(toff, td) in &info.targets {
                    e.lea_rax_r13(off + toff as i64);
                    e.imul_ecx_edx_imm(td);
                    e.add_cl_r12_rax();
                }
                e.lea_rax_r13(off);
                e.store_zero_r12_rax();
                e.lea_rax_r13(off + info.low as i64);
                e.update_min_rax();
                e.lea_rax_r13(off + info.high as i64);
                e.update_max_rax();
                e.bind(done);
                e.emit(&[0x49, 0xff, 0xc7]);
            }
            OP_OUT => {
                e.ensure_addr(op.a as i64, pc);
                e.update_min_rax();
                e.update_max_rax();
                e.movzx_out_arg();
                e.mov_arg0_ctx();
                e.add_r14_imm(op.w as u64);
                e.emit(&[0x49, 0xff, 0xc7]);
                e.call_ctx(OFF_FOUT);
                e.test_eax();
                e.jcc(Cc::Jne, e.bail);
            }
            OP_IN => {
                e.ensure_addr(op.a as i64, pc);
                e.update_min_rax();
                e.update_max_rax();
                e.mov_arg0_ctx();
                e.call_ctx(OFF_FIN);
                e.lea_rcx_r13(op.a as i64);
                e.store_al_r12_rcx();
                e.add_r14_imm(op.w as u64);
                e.emit(&[0x49, 0xff, 0xc7]);
            }
            OP_IF_CLEAR => {
                let off = op.a as i64;
                let d = op.b as i64;
                let lo = off.min(off + d);
                let hi = off.max(off + d);
                e.ensure_range(lo, hi, pc);
                e.lea_rax_r13(lo);
                e.update_min_rax();
                e.lea_rax_r13(hi);
                e.update_max_rax();
                e.lea_rax_r13(off);
                e.movzx_eax_r12_rax();
                e.add_r14_imm(op.w as u64);
                let done = e.new_label();
                e.test_eax();
                e.jcc(Cc::Je, done);
                e.emit(&[0x89, 0xc2]); // mov edx, eax
                e.emit(&[0x01, 0xd2]); // add edx, edx
                e.lea_rax_r13(off + d);
                e.movzx_eax_r12_rax();
                e.emit(&[0x01, 0xc0]); // add eax, eax
                e.emit(&[0x01, 0xc2]); // add edx, eax
                let base_cost = (3 + 2 * d.abs()) as i32;
                e.emit(&[0x81, 0xc2]);
                e.i32(base_cost);
                e.emit(&[0x49, 0x01, 0xd6]); // add r14, rdx
                e.lea_rax_r13(off);
                e.store_zero_r12_rax();
                e.lea_rax_r13(off + d);
                e.store_zero_r12_rax();
                e.bind(done);
                e.emit(&[0x49, 0xff, 0xc7]); // inc r15
            }
            OP_JZ => {
                e.ensure_addr(op.a as i64, pc);
                e.update_min_rax();
                e.update_max_rax();
                e.movzx_eax_r12_rax();
                e.add_r14_imm(op.w as u64);
                e.test_eax();
                e.jcc_pc(Cc::Je, op.b as usize);
                e.emit(&[0x49, 0xff, 0xc7]);
            }
            OP_JNZ => {
                e.ensure_addr(op.a as i64, pc);
                e.update_min_rax();
                e.update_max_rax();
                e.movzx_eax_r12_rax();
                e.add_r14_imm(op.w as u64);
                e.test_eax();
                e.jcc_pc(Cc::Jne, op.b as usize);
                e.emit(&[0x49, 0xff, 0xc7]);
            }
            OP_CACHE_JZ => {
                let aux = op.aux;
                let shape = &prog.cache[aux as usize];
                let target = op.b as usize;
                let a = op.a as i64;
                e.ensure_addr(a, pc);
                e.update_min_rax();
                e.update_max_rax();
                e.movzx_ecx_r12_rax();
                e.test_ecx();
                let l_zero = e.new_label();
                e.jcc(Cc::Je, l_zero);
                e.cmp_qword_rbp_imm8(OFF_PEND_EXIT, -1);
                let l_pending = e.new_label();
                e.jcc(Cc::Jne, l_pending);
                e.ensure_range(a + shape.low as i64, a + shape.high as i64, pc);
                e.lea_rdx_r13(a);
                e.xor_edi_edi();
                for j in 0..shape.count as usize {
                    e.movzx_ecx_r12_rdx_off(shape.offsets[j]);
                    e.shl_rdi_8();
                    e.or_rdi_rcx();
                }
                e.mov_r11_rdi();
                e.add_r11_imm(aux as i64);
                e.mov_rcx_imm64(0x9e37_79b9_7f4a_7c15);
                e.imul_r11_rcx();
                e.shr_r11_48();
                e.shl_r11_5();
                e.mov_r10_ctx_field(OFF_CACHE);
                e.add_r10_r11();
                e.movzx_ecx_word_r10();
                e.cmp_ecx_imm(aux as i32);
                let l_miss = e.new_label();
                e.jcc(Cc::Jne, l_miss);
                e.cmp_qword_r10_rdi(8);
                e.jcc(Cc::Jne, l_miss);
                e.mov_r11_r10_off(16);
                e.mov_rax_r10_off(24);
                for j in (0..shape.count as usize).rev() {
                    e.store_r11b_r12_rdx_off(shape.offsets[j]);
                    e.shr_r11_8();
                }
                e.mov_rdi_rax();
                e.lea_rax_rdx(shape.low);
                e.update_min_rax();
                e.lea_rax_rdx(shape.high);
                e.update_max_rax();
                e.add_r14_rdi();
                e.inc_r15();
                e.jmp_pc(target);
                e.bind(l_miss);
                e.mov_rax_imm64(target.wrapping_sub(1) as u64);
                e.mov_ctx_rax(OFF_PEND_EXIT);
                e.mov_word_ctx_imm16(OFF_PEND_SHAPE, aux);
                e.mov_ctx_rdi(OFF_PEND_INPUT);
                e.mov_ctx_r14(OFF_PEND_START);
                e.add_r14_imm(op.w as u64);
                e.inc_r15();
                let l_done = e.new_label();
                e.jmp(l_done);
                e.bind(l_pending);
                e.add_r14_imm(op.w as u64);
                e.inc_r15();
                e.jmp(l_done);
                e.bind(l_zero);
                e.add_r14_imm(op.w as u64);
                e.inc_r15();
                e.jmp_pc(target);
                e.bind(l_done);
            }
            OP_CACHE_JNZ => {
                let aux = op.aux;
                let shape = &prog.cache[aux as usize];
                let target = op.b as usize;
                let a = op.a as i64;
                e.ensure_addr(a, pc);
                e.update_min_rax();
                e.update_max_rax();
                e.ensure_range(a + shape.low as i64, a + shape.high as i64, pc);
                e.lea_rdx_r13(a);
                e.movzx_ecx_r12_rdx_off(0);
                e.add_r14_imm(op.w as u64);
                e.inc_r15();
                e.test_ecx();
                let l_take = e.new_label();
                e.jcc(Cc::Jne, l_take);
                e.cmp_qword_rbp_imm32(OFF_PEND_EXIT, pc as i32);
                let l_next = e.new_label();
                e.jcc(Cc::Jne, l_next);
                e.xor_r8d_r8d();
                for j in 0..shape.count as usize {
                    e.movzx_ecx_r12_rdx_off(shape.offsets[j]);
                    e.shl_r8_8();
                    e.or_r8_rcx();
                }
                e.mov_rdi_ctx(OFF_PEND_INPUT);
                e.movzx_eax_word_ctx(OFF_PEND_SHAPE);
                e.mov_r11_rdi();
                e.add_r11_rax();
                e.mov_rcx_imm64(0x9e37_79b9_7f4a_7c15);
                e.imul_r11_rcx();
                e.shr_r11_48();
                e.shl_r11_5();
                e.mov_r10_ctx_field(OFF_CACHE);
                e.add_r10_r11();
                e.mov_word_r10_ax();
                e.mov_r10_off_rdi(8);
                e.mov_r10_off_r8(16);
                e.mov_rax_ctx(OFF_PEND_START);
                e.mov_rcx_r14();
                e.sub_rcx_rax();
                e.mov_r10_off_rcx(24);
                e.mov_ctx_qword_imm32(OFF_PEND_EXIT, -1);
                e.jmp(l_next);
                e.bind(l_take);
                e.jmp_pc(target);
                e.bind(l_next);
            }
            _ => return None,
        }
    }
    e.bind(end - start);
    e.mov_eax_imm(end as i32);
    e.bind(e.bail);
    // epilogue: store next_pc, flush hot registers, return
    e.emit(&[0x48, 0x89, 0x85]); // mov [rbp+OFF_NEXTPC], rax
    e.i32(OFF_NEXTPC);
    e.mov_ctx_r13(OFF_A);
    e.mov_ctx_r14(OFF_STEPS);
    e.mov_ctx_r15(OFF_DISP);
    e.mov_ctx_rbx(OFF_MIN);
    e.mov_ctx_rsi(OFF_MAX);
    e.mov_eax_ctx(OFF_STOP);
    e.emit(&[0x48, 0x83, 0xc4, 0x28]);
    e.emit(&[0x41, 0x5f, 0x41, 0x5e, 0x41, 0x5d, 0x41, 0x5c, 0x5f, 0x5e, 0x5b, 0x5d, 0xc3]);
    e.emit_cold_stubs();
    e.bind(table_label);
    let table_labels: Vec<usize> = (0..=(end - start)).collect();
    e.rel_table(table_labels);
    let code = e.finish()?;
    Some(code)
}

const FULL_NATIVE_BYTES: u64 = 32 * 1024 * 1024;
const REGION_BUDGET_BYTES: u64 = 48 * 1024 * 1024;
const REGION_MAX_OPS: usize = 2048;
const REGION_MAX_BYTES: u64 = 512 * 1024;
const REGION_GAP_OPS: usize = 32;
/// Runtime JIT compiles a candidate region once the interpreter has executed
/// at least `max(JIT_MIN_HITS, ops * JIT_WORK_FACTOR)` ops inside it.
const JIT_HOT_ENTRIES: u32 = 512;

pub struct NativeRegion {
    pub start: usize,
    pub end: usize,
    pub offset: usize,
}

pub struct NativeImage {
    pub code: Vec<u8>,
    pub regions: Vec<NativeRegion>,
    pub whole: bool,
}

const IMAGE_MAGIC: &[u8; 4] = b"BFRN";
const IMAGE_VERSION: u32 = 1;

fn encode_image(code: &[u8], regions: &[NativeRegion], whole: bool) -> Vec<u8> {
    let mut out = Vec::with_capacity(13 + regions.len() * 24 + code.len());
    out.extend_from_slice(IMAGE_MAGIC);
    out.extend_from_slice(&IMAGE_VERSION.to_le_bytes());
    out.push(if whole { 1 } else { 0 });
    out.extend_from_slice(&(regions.len() as u32).to_le_bytes());
    for r in regions {
        out.extend_from_slice(&(r.start as u64).to_le_bytes());
        out.extend_from_slice(&(r.end as u64).to_le_bytes());
        out.extend_from_slice(&(r.offset as u64).to_le_bytes());
    }
    out.extend_from_slice(code);
    out
}

pub fn decode_image(blob: &[u8]) -> Option<NativeImage> {
    if blob.len() < 13 || &blob[..4] != IMAGE_MAGIC {
        return None;
    }
    let ver = u32::from_le_bytes(blob[4..8].try_into().ok()?);
    if ver != IMAGE_VERSION {
        return None;
    }
    let whole = blob[8] != 0;
    let n = u32::from_le_bytes(blob[9..13].try_into().ok()?) as usize;
    let mut pos = 13usize;
    let mut regions = Vec::with_capacity(n.min(4096));
    for _ in 0..n {
        if pos + 24 > blob.len() {
            return None;
        }
        let start = u64::from_le_bytes(blob[pos..pos + 8].try_into().ok()?) as usize;
        let end = u64::from_le_bytes(blob[pos + 8..pos + 16].try_into().ok()?) as usize;
        let offset = u64::from_le_bytes(blob[pos + 16..pos + 24].try_into().ok()?) as usize;
        pos += 24;
        regions.push(NativeRegion { start, end, offset });
    }
    let code = blob[pos..].to_vec();
    if code.is_empty() || regions.is_empty() {
        return None;
    }
    for r in &regions {
        if r.offset >= code.len() || r.start > r.end {
            return None;
        }
    }
    Some(NativeImage {
        code,
        regions,
        whole,
    })
}

fn is_loop_op(tag: u8) -> bool {
    // Only multi-op loops and cache-loop headers are hot spots on their own.
    // Classified single-op loops (Clear/Linear/Byte/...) are cheap in the
    // interpreter and become profitable only when an enclosing region is
    // compiled.
    matches!(tag, OP_CACHE_JZ | OP_CACHE_JNZ)
}

/// Pick non-overlapping hot regions (classified loops and small explicit
/// backward-branch loops, with short stretches of neighboring ops) within a
/// code budget. Returns half-open op ranges `[start, end)`.
fn select_regions(prog: &Program, budget: u64) -> Vec<(usize, usize)> {
    let ops = &prog.ops;
    let n = ops.len();
    let mut hot = vec![false; n];
    for i in 0..n {
        let op = ops[i];
        if is_loop_op(op.tag) {
            hot[i] = true;
        }
        if (op.tag == OP_JZ || op.tag == OP_JNZ) && op.b >= 0 && (op.b as usize) <= i {
            let target = op.b as usize;
            if i - target <= REGION_MAX_OPS {
                for j in target..=i {
                    hot[j] = true;
                }
            }
        }
    }
    let mut regions = Vec::new();
    let mut i = 0usize;
    let mut total_est = 0u64;
    while i < n {
        if !hot[i] {
            i += 1;
            continue;
        }
        let start = i;
        let mut last_hot = i;
        let mut est = estimate_op(&ops[i]);
        let mut j = i + 1;
        while j < n && (j - start) < REGION_MAX_OPS {
            let e = estimate_op(&ops[j]);
            if hot[j] {
                if est + e > REGION_MAX_BYTES {
                    break;
                }
                last_hot = j;
                est += e;
                j += 1;
            } else if j - last_hot <= REGION_GAP_OPS && est + e <= REGION_MAX_BYTES {
                est += e;
                j += 1;
            } else {
                break;
            }
        }
        let mut end = last_hot + 1;
        // Include a few fall-through ops after the last hot op so short
        // straight-line glue runs natively as well.
        let mut tail = 0u64;
        while end < n && end < last_hot + 9 && !hot[end] {
            let e = estimate_op(&ops[end]);
            if tail + e > 512 {
                break;
            }
            tail += e;
            end += 1;
        }
        if let Some(e) = estimate_range(prog, start, end, n) {
            if total_est + e <= budget && e <= REGION_MAX_BYTES * 2 {
                regions.push((start, end));
                total_est += e;
                i = end;
                continue;
            }
        }
        i = start + 1;
    }
    regions
}

pub fn compile_program(prog: &Program, cfg: &Config) -> Option<Vec<u8>> {
    let verbose = !cfg.quiet;
    let t_all = Instant::now();
    if cfg.max_steps != 0 {
        if verbose {
            eprintln!("[bfr] native: skip (max_steps={} disables native)", cfg.max_steps);
        }
        return None;
    }
    let nops = prog.ops.len();
    if verbose {
        eprintln!(
            "[bfr] native: validate optimized_ops={} folded_ops={}",
            nops, prog.folded_ops
        );
    }
    if nops == 0 {
        let code = compile_range(prog, 0, 0, false, verbose)?;
        return Some(encode_image(
            &code,
            &[NativeRegion { start: 0, end: 0, offset: 0 }],
            true,
        ));
    }
    if let Some(est) = estimate_range(prog, 0, nops, nops) {
        if est <= FULL_NATIVE_BYTES {
            if verbose {
                eprintln!("[bfr] native: whole estimated_code_bytes={est}");
            }
            if let Some(code) = compile_range(prog, 0, nops, false, verbose) {
                if verbose {
                    eprintln!(
                        "[bfr] native: compiled whole code_bytes={} in {:.3}s",
                        code.len(),
                        t_all.elapsed().as_secs_f64()
                    );
                }
                return Some(encode_image(
                    &code,
                    &[NativeRegion { start: 0, end: nops, offset: 0 }],
                    true,
                ));
            }
        } else if verbose {
            eprintln!(
                "[bfr] native: whole estimate {} bytes exceeds tier threshold {}; compiling hot regions",
                est, FULL_NATIVE_BYTES
            );
        }
    } else if verbose {
        eprintln!("[bfr] native: program has unsupported ops; compiling hot regions");
    }
    let ranges = select_regions(prog, REGION_BUDGET_BYTES);
    let mut blob: Vec<u8> = Vec::new();
    let mut regions: Vec<NativeRegion> = Vec::new();
    let mut covered_ops = 0usize;
    for (start, end) in ranges {
        let est = match estimate_range(prog, start, end, nops) {
            Some(e) => e,
            None => continue,
        };
        if blob.len() as u64 + est > REGION_BUDGET_BYTES + 1024 * 1024 {
            break;
        }
        let code = match compile_range(prog, start, end, true, false) {
            Some(c) => c,
            None => continue,
        };
        let offset = blob.len();
        blob.extend_from_slice(&code);
        regions.push(NativeRegion { start, end, offset });
        covered_ops += end - start;
        if verbose {
            eprintln!(
                "[bfr] native: region {}..{} ops={} code_bytes={}",
                start,
                end,
                end - start,
                code.len()
            );
        }
    }
    if regions.is_empty() {
        if verbose {
            eprintln!("[bfr] native: no hot regions compiled; falling back to interpreter");
        }
        return None;
    }
    if verbose {
        eprintln!(
            "[bfr] native: tiered regions={} covered_ops={}/{} code_bytes={} in {:.3}s",
            regions.len(),
            covered_ops,
            nops,
            blob.len(),
            t_all.elapsed().as_secs_f64()
        );
    }
    Some(encode_image(&blob, &regions, false))
}

struct RegionEntry {
    start: usize,
    end: usize,
    alloc: usize,
    offset: usize,
    code_len: usize,
}

/// Executable native regions plus per-region entry map for interpreter
/// re-entry. Supports a precompiled AOT image or runtime JIT compilation of
/// candidate loop regions when their interpreted work crosses a threshold.
pub struct RegionEngine {
    ctx: JitCtx,
    allocs: Vec<(*mut u8, usize)>,
    regions: Vec<RegionEntry>,
    /// `0` = cold, `1..0x8000_0000` = compiled region index + 1,
    /// `0x8000_0000 | n` = candidate region `n - 1` entry point (start pc).
    map: Vec<u32>,
    /// Fast per-pc gate: AOT sets it for every pc in a region, JIT only at
    /// candidate/region start pcs.
    flag: Vec<u8>,
    cand_ranges: Vec<(usize, usize)>,
    hits: Vec<u32>,
    per_op: bool,
    jit_mode: bool,
    dirty: bool,
    verbose: bool,
    total_code: usize,
    tape_mem: *mut u8,
    tape_base: i64,
    tape_cap: i64,
}

pub struct RegionOutcome {
    pub next_pc: usize,
    pub stop: i32,
    pub fail_addr: i64,
    pub guest_exited: bool,
    pub guest_status: i32,
    pub a: i64,
    pub steps: u64,
    pub dispatched: u64,
    pub min_addr: i64,
    pub max_addr: i64,
    pub pending_exit: usize,
    pub pending_shape: u16,
    pub pending_input: u64,
    pub pending_start: u64,
}

impl RegionEngine {
    fn make_ctx(
        prog: *const Program,
        tape: *mut Tape,
        out: *mut OutBuf,
        input: *mut InBuf,
        sys: *mut LinuxIo,
    ) -> (JitCtx, *mut u8, i64, i64) {
        let t = unsafe { &mut *tape };
        let base_off = t.base_off as i64;
        let tape_mem = t.mem.as_mut_ptr();
        let tape_cap = t.cap as i64;
        let ctx = JitCtx {
            origin_ptr: unsafe { tape_mem.offset(t.base_off) },
            valid_lo: -base_off,
            valid_hi: tape_cap - base_off,
            valid_base: base_off,
            valid_cap: tape_cap,
            a: 0,
            next_pc: 0,
            steps: 0,
            dispatched: 0,
            min_addr: 0,
            max_addr: 0,
            stop: 0,
            guest_exited: 0,
            guest_status: 0,
            fail_addr: 0,
            tape,
            out,
            input,
            sys,
            fn_out: jit_out,
            fn_in: jit_in,
            fn_ensure: jit_ensure,
            fn_ensure_range: jit_ensure_range,
            fn_scan: jit_scan,
            fn_byte: jit_byte,
            fn_walk: jit_walk,
            fn_linear_even: jit_linear_even,
            fn_cache_jz: jit_cache_jz,
            fn_cache_jnz: jit_cache_jnz,
            cache: std::ptr::null_mut(),
            pending_exit: usize::MAX,
            pending_shape: 0,
            pending_input: 0,
            pending_start: 0,
            prog,
        };
        (ctx, tape_mem, base_off, tape_cap)
    }

    pub fn new(
        image: NativeImage,
        prog: *const Program,
        tape: *mut Tape,
        out: *mut OutBuf,
        input: *mut InBuf,
        sys: *mut LinuxIo,
    ) -> Option<RegionEngine> {
        let base = exec_mem::alloc_exec(&image.code)?;
        let nops = unsafe { (*prog).ops.len() };
        let mut map = vec![0u32; nops + 1];
        let mut flag = vec![0u8; nops + 1];
        let mut regions = Vec::with_capacity(image.regions.len());
        for (i, r) in image.regions.iter().enumerate() {
            let end = r.end.min(nops);
            let start = r.start.min(end);
            let next_off = image
                .regions
                .get(i + 1)
                .map(|n| n.offset)
                .unwrap_or(image.code.len());
            let code_len = next_off.saturating_sub(r.offset);
            regions.push(RegionEntry {
                start,
                end,
                alloc: 0,
                offset: r.offset,
                code_len,
            });
            for pc in start..end {
                map[pc] = (i as u32) + 1;
                flag[pc] = 1;
            }
        }
        let total_code = image.code.len();
        let (ctx, tape_mem, tape_base, tape_cap) = Self::make_ctx(prog, tape, out, input, sys);
        Some(RegionEngine {
            ctx,
            allocs: vec![(base, image.code.len())],
            regions,
            map,
            flag,
            cand_ranges: Vec::new(),
            hits: Vec::new(),
            per_op: true,
            jit_mode: false,
            dirty: false,
            verbose: false,
            total_code,
            tape_mem,
            tape_base,
            tape_cap,
        })
    }

    pub fn new_jit(
        prog: *const Program,
        tape: *mut Tape,
        out: *mut OutBuf,
        input: *mut InBuf,
        sys: *mut LinuxIo,
        cached: Option<NativeImage>,
        verbose: bool,
    ) -> RegionEngine {
        let p = unsafe { &*prog };
        let nops = p.ops.len();
        let mut map = vec![0u32; nops + 1];
        let mut flag = vec![0u8; nops + 1];
        let mut allocs = Vec::new();
        let mut regions = Vec::new();
        let mut total_code = 0usize;
        if let Some(img) = cached {
            if !img.whole && !img.code.is_empty() && !img.regions.is_empty() {
                if let Some(base) = exec_mem::alloc_exec(&img.code) {
                    total_code = img.code.len();
                    allocs.push((base, img.code.len()));
                    for (i, r) in img.regions.iter().enumerate() {
                        let end = r.end.min(nops);
                        let start = r.start.min(end);
                        let next_off = img
                            .regions
                            .get(i + 1)
                            .map(|n| n.offset)
                            .unwrap_or(img.code.len());
                        let code_len = next_off.saturating_sub(r.offset);
                        if start >= end {
                            continue;
                        }
                        let ridx = regions.len();
                        regions.push(RegionEntry {
                            start,
                            end,
                            alloc: 0,
                            offset: r.offset,
                            code_len,
                        });
                        for pc in start..end {
                            map[pc] = (ridx as u32) + 1;
                            flag[pc] = 1;
                        }
                    }
                }
            }
        }
        let cached_count = regions.len();
        let cands = select_regions(p, REGION_BUDGET_BYTES);
        for (i, &(start, end)) in cands.iter().enumerate() {
            let end = end.min(nops);
            if start < end && map[start] == 0 && flag[start] == 0 {
                map[start] = 0x8000_0000 | (i as u32 + 1);
                flag[start] = 1;
            }
        }
        let hits = vec![0u32; cands.len()];
        if verbose {
            eprintln!(
                "[bfr] jit: {} cached regions, {} candidate hot regions",
                cached_count,
                cands.len()
            );
        }
        let (ctx, tape_mem, tape_base, tape_cap) = Self::make_ctx(prog, tape, out, input, sys);
        RegionEngine {
            ctx,
            allocs,
            regions,
            map,
            flag,
            cand_ranges: cands,
            hits,
            per_op: false,
            jit_mode: true,
            dirty: false,
            verbose,
            total_code,
            tape_mem,
            tape_base,
            tape_cap,
        }
    }

    /// AOT images can start a native region at any pc, so the interpreter
    /// checks every op. JIT regions only start at candidate entry pcs, which
    /// are checked at control-flow boundaries to keep the interpreter fast.
    #[inline(always)]
    pub fn per_op_check(&self) -> bool {
        self.per_op
    }

    /// Return `region_index + 1` when `pc` should enter compiled native code.
    /// In JIT mode a candidate start pc is counted once per interpreted entry
    /// and compiled after `JIT_HOT_ENTRIES` executions.
    #[inline(always)]
    pub fn lookup(&mut self, pc: usize) -> u32 {
        let f = unsafe { *self.flag.get_unchecked(pc) };
        if f == 0 {
            return 0;
        }
        let tag = unsafe { *self.map.get_unchecked(pc) };
        if tag & 0x8000_0000 == 0 {
            return tag;
        }
        self.hot_entry(tag & 0x7fff_ffff)
    }

    #[inline(never)]
    fn hot_entry(&mut self, c: u32) -> u32 {
        let ci = (c - 1) as usize;
        let h = self.hits[ci];
        if h == u32::MAX {
            return 0;
        }
        let nh = h.saturating_add(1);
        self.hits[ci] = nh;
        if nh >= JIT_HOT_ENTRIES {
            self.compile_candidate(ci);
            let start = self.cand_ranges[ci].0;
            let tag = self.map[start];
            if tag & 0x8000_0000 == 0 {
                return tag;
            }
        }
        0
    }

    #[inline(never)]
    fn compile_candidate(&mut self, ci: usize) {
        let (start, end) = self.cand_ranges[ci];
        let prog_ptr = self.ctx.prog;
        let prog = unsafe { &*prog_ptr };
        let t0 = Instant::now();
        let code = match compile_range(prog, start, end, true, false) {
            Some(c) => c,
            None => {
                if self.verbose {
                    eprintln!("[bfr] jit: region {}..{} cannot compile", start, end);
                }
                self.hits[ci] = u32::MAX;
                return;
            }
        };
        let base = match exec_mem::alloc_exec(&code) {
            Some(b) => b,
            None => {
                self.hits[ci] = u32::MAX;
                return;
            }
        };
        let alloc = self.allocs.len();
        self.allocs.push((base, code.len()));
        let ridx = self.regions.len();
        self.regions.push(RegionEntry {
            start,
            end,
            alloc,
            offset: 0,
            code_len: code.len(),
        });
        let limit = end.min(self.map.len());
        for pc in start..limit {
            self.map[pc] = (ridx as u32) + 1;
        }
        self.total_code += code.len();
        self.dirty = true;
        if self.verbose {
            eprintln!(
                "[bfr] jit: hot region triggered {}..{} ops={} hits={} code_bytes={} in {:.3}s",
                start,
                end,
                end - start,
                self.hits[ci],
                code.len(),
                t0.elapsed().as_secs_f64()
            );
        }
    }

    pub fn code_bytes(&self) -> usize {
        self.total_code
    }
    pub fn region_count(&self) -> usize {
        self.regions.len()
    }
    pub fn is_jit(&self) -> bool {
        self.jit_mode
    }
    pub fn is_dirty(&self) -> bool {
        self.dirty
    }
    /// Serialize all compiled regions (cached plus newly compiled) as a BFRN
    /// image for `.bfr_cache`.
    pub fn export_image(&self) -> Option<Vec<u8>> {
        if !self.jit_mode || self.regions.is_empty() {
            return None;
        }
        let mut blob = Vec::new();
        let mut regs = Vec::with_capacity(self.regions.len());
        for r in &self.regions {
            let (base, _) = self.allocs[r.alloc];
            let offset = blob.len();
            let slice = unsafe { std::slice::from_raw_parts(base.add(r.offset), r.code_len) };
            blob.extend_from_slice(slice);
            regs.push(NativeRegion {
                start: r.start,
                end: r.end,
                offset,
            });
        }
        Some(encode_image(&blob, &regs, false))
    }
    #[allow(clippy::too_many_arguments)]
    pub fn enter(
        &mut self,
        region_idx: usize,
        pc: usize,
        a: i64,
        steps: u64,
        dispatched: u64,
        min_addr: i64,
        max_addr: i64,
        pending_exit: usize,
        pending_shape: u16,
        pending_input: u64,
        pending_start: u64,
        cache: &mut [CacheEntry],
    ) -> RegionOutcome {
        let region = &self.regions[region_idx];
        let base = self.allocs[region.alloc].0;
        let offset = region.offset;
        let index = pc.saturating_sub(region.start) as u64;
        unsafe {
            let t = &mut *self.ctx.tape;
            let base_off = t.base_off as i64;
            let cap = t.cap as i64;
            let mem = t.mem.as_mut_ptr();
            if mem != self.tape_mem || base_off != self.tape_base || cap != self.tape_cap {
                self.tape_mem = mem;
                self.tape_base = base_off;
                self.tape_cap = cap;
                self.ctx.origin_ptr = mem.offset(base_off as isize);
                self.ctx.valid_lo = -base_off;
                self.ctx.valid_hi = cap - base_off;
                self.ctx.valid_base = base_off;
                self.ctx.valid_cap = cap;
            }
        }
        self.ctx.a = a;
        self.ctx.next_pc = 0;
        self.ctx.steps = steps;
        self.ctx.dispatched = dispatched;
        self.ctx.min_addr = min_addr;
        self.ctx.max_addr = max_addr;
        self.ctx.stop = 0;
        self.ctx.guest_exited = 0;
        self.ctx.guest_status = 0;
        self.ctx.fail_addr = 0;
        self.ctx.pending_exit = pending_exit;
        self.ctx.pending_shape = pending_shape;
        self.ctx.pending_input = pending_input;
        self.ctx.pending_start = pending_start;
        self.ctx.cache = cache.as_mut_ptr();
        let f: extern "C" fn(*mut JitCtx, u64) -> i32 =
            unsafe { std::mem::transmute(base.add(offset)) };
        let _ = f(&mut self.ctx, index);
        RegionOutcome {
            next_pc: self.ctx.next_pc as usize,
            stop: self.ctx.stop,
            fail_addr: self.ctx.fail_addr,
            guest_exited: self.ctx.guest_exited != 0,
            guest_status: self.ctx.guest_status,
            a: self.ctx.a,
            steps: self.ctx.steps,
            dispatched: self.ctx.dispatched,
            min_addr: self.ctx.min_addr,
            max_addr: self.ctx.max_addr,
            pending_exit: self.ctx.pending_exit,
            pending_shape: self.ctx.pending_shape,
            pending_input: self.ctx.pending_input,
            pending_start: self.ctx.pending_start,
        }
    }
}

impl Drop for RegionEngine {
    fn drop(&mut self) {
        for &(base, len) in &self.allocs {
            exec_mem::free_exec(base, len);
        }
    }
}

#[cfg(windows)]
mod exec_mem {
    use std::ffi::c_void;
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn VirtualAlloc(addr: *mut c_void, size: usize, alloc_type: u32, protect: u32) -> *mut c_void;
        fn VirtualFree(addr: *mut c_void, size: usize, free_type: u32) -> i32;
        fn FlushInstructionCache(process: *mut c_void, base: *const c_void, size: usize) -> i32;
        fn GetCurrentProcess() -> *mut c_void;
    }
    pub fn alloc_exec(code: &[u8]) -> Option<*mut u8> {
        unsafe {
            let p = VirtualAlloc(std::ptr::null_mut(), code.len(), 0x3000, 0x40);
            if p.is_null() {
                return None;
            }
            std::ptr::copy_nonoverlapping(code.as_ptr(), p as *mut u8, code.len());
            FlushInstructionCache(GetCurrentProcess(), p, code.len());
            Some(p as *mut u8)
        }
    }
    pub fn free_exec(p: *mut u8, size: usize) {
        unsafe {
            VirtualFree(p as *mut c_void, size, 0x8000);
        }
    }
}

#[cfg(not(windows))]
mod exec_mem {
    pub fn alloc_exec(code: &[u8]) -> Option<*mut u8> {
        unsafe {
            let p = libc::mmap(
                std::ptr::null_mut(),
                code.len(),
                libc::PROT_READ | libc::PROT_WRITE | libc::PROT_EXEC,
                libc::MAP_PRIVATE | libc::MAP_ANONYMOUS,
                -1,
                0,
            );
            if p == libc::MAP_FAILED {
                return None;
            }
            std::ptr::copy_nonoverlapping(code.as_ptr(), p as *mut u8, code.len());
            libc::__clear_cache(p as *mut i8, (p as *mut u8).add(code.len()) as *mut i8);
            Some(p as *mut u8)
        }
    }
    pub fn free_exec(p: *mut u8, size: usize) {
        unsafe {
            libc::munmap(p as *mut libc::c_void, size);
        }
    }
}

pub fn run_native(
    image: &NativeImage,
    prog: &Program,
    cfg: &Config,
    tape: &mut Tape,
    out: &mut OutBuf,
    input: &mut InBuf,
    sys: &mut Option<LinuxIo>,
) -> Option<RunStats> {
    let code = &image.code;
    let p = exec_mem::alloc_exec(code)?;
    let t0 = Instant::now();
    let base = tape.base_off as i64;
    let mut cache: Vec<CacheEntry> = vec![
        CacheEntry {
            shape: u16::MAX,
            input: 0,
            output: 0,
            steps: 0,
        };
        CACHE_SIZE
    ];
    let mut ctx = JitCtx {
        origin_ptr: unsafe { tape.mem.as_mut_ptr().offset(tape.base_off) },
        valid_lo: -base,
        valid_hi: tape.cap as i64 - base,
        valid_base: base,
        valid_cap: tape.cap as i64,
        a: 0,
        next_pc: 0,
        steps: 0,
        dispatched: 0,
        min_addr: 0,
        max_addr: 0,
        stop: 0,
        guest_exited: 0,
        guest_status: 0,
        fail_addr: 0,
        tape: tape as *mut Tape,
        out: out as *mut OutBuf,
        input: input as *mut InBuf,
        sys: match sys.as_mut() {
            Some(s) => s as *mut LinuxIo,
            None => std::ptr::null_mut(),
        },
        fn_out: jit_out,
        fn_in: jit_in,
        fn_ensure: jit_ensure,
        fn_ensure_range: jit_ensure_range,
        fn_scan: jit_scan,
        fn_byte: jit_byte,
        fn_walk: jit_walk,
        fn_linear_even: jit_linear_even,
        fn_cache_jz: jit_cache_jz,
        fn_cache_jnz: jit_cache_jnz,
        cache: cache.as_mut_ptr(),
        pending_exit: usize::MAX,
        pending_shape: 0,
        pending_input: 0,
        pending_start: 0,
        prog: prog as *const Program,
    };
    if !cfg.quiet {
        eprintln!(
            "[bfr] native: run code_bytes={} optimized_ops={}",
            code.len(),
            prog.ops.len()
        );
    }
    let f: extern "C" fn(*mut JitCtx, u64) -> i32 = unsafe { std::mem::transmute(p) };
    let _ret = f(&mut ctx, 0);
    let elapsed = t0.elapsed().as_secs_f64();
    exec_mem::free_exec(p, code.len());

    let mut stats = RunStats {
        program_ops: prog.folded_ops,
        optimized_ops: prog.ops.len(),
        program_cmds: prog.info.n_cmd,
        max_depth: prog.info.max_depth,
        backend: match cfg.backend {
            Backend::Aot => "aot",
            _ => "jit",
        },
        jit_chunks: 1,
        jit_code_bytes: code.len(),
        jit_entries: 1,
        ..RunStats::default()
    };
    stats.steps = ctx.steps;
    stats.dispatched = ctx.dispatched;
    stats.min_addr = ctx.min_addr;
    stats.max_addr = ctx.max_addr;
    stats.tape_cap = tape.cap;
    stats.run_seconds = elapsed;
    if ctx.guest_exited != 0 {
        stats.guest_exited = true;
        stats.guest_status = ctx.guest_status;
    }
    stats.stop = match ctx.stop {
        0 => StopReason::Normal,
        1 => {
            let addr = ctx.fail_addr;
            if addr < 0 {
                eprintln!("[bfr] error: data pointer moved below address 0 (address {addr})");
            } else {
                eprintln!(
                    "[bfr] error: data pointer out of tape bounds (address {addr}, --max-tape {})",
                    cfg.max_tape
                );
            }
            StopReason::Tape
        }
        2 => StopReason::Io,
        _ => StopReason::Other,
    };
    tape.min_addr = ctx.min_addr;
    tape.max_addr = ctx.max_addr;
    Some(stats)
}
