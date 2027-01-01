//! x86-64 JIT / AOT backend.
//!
//! Compiles optimized IR to position-independent native code (relative jumps and
//! indirect calls through context function pointers only). The interpreter
//! installs hot regions at runtime or loads a native image from the cache.
//! Each region ends with code offsets for live entries and a bitmap of PCs.
//! Installation resolves those offsets into a process-local dispatch table.
//! Cross-region branches use that table without leaving the native frame.
//! A missing entry or a failed guard returns control to the interpreter.
//! Small AOT images normally use a single entry point. Larger programs and
//! guarded row loops use indexed regions so failed checks can resume in IR.

use crate::cli::{Backend, Config};
use crate::interp::{run_raw_body, CacheEntry, CACHE_BITS, CACHE_SIZE};
use crate::io::{InBuf, OutBuf};
use crate::op::*;
use crate::optimizer::Program;
use crate::stats::{RunStats, StopReason};
use crate::syscall::LinuxIo;
use crate::tape::Tape;
use std::time::Instant;

mod aot;
mod conditional;
mod packed_clear;
mod packed_copy;
mod packed_if_clear;
mod packed_walk;
mod rows;
mod sweep;
mod values;
mod walk_control;
mod walk_payload;

/// Step limits require the interpreter's partial-operation fallbacks.
pub fn enabled(cfg: &Config) -> bool {
    cfg!(target_arch = "x86_64")
        && cfg.max_steps == 0
        && matches!(cfg.backend, Backend::Jit | Backend::Aot)
}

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
    pub entries: *const *const u8,
    fn_rows: extern "C" fn(*mut JitCtx, i32) -> i32,
    row_plans: rows::Plans,
}

extern "C" fn jit_ensure_range(ctx: *mut JitCtx, lo: i64, hi: i64) -> i32 {
    unsafe { i32::from(!ctx_grow(ctx, lo, hi)) }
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
    refresh_tape(c, tape);
    true
}

fn refresh_tape(c: &mut JitCtx, tape: &mut Tape) {
    let base = tape.base_off as i64;
    c.origin_ptr = tape.mem.as_mut_ptr().wrapping_offset(tape.base_off);
    c.valid_lo = -base;
    c.valid_hi = tape.cap as i64 - base;
    c.valid_base = base;
    c.valid_cap = tape.cap as i64;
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

/// Finish a partially executed loop, including any tape reallocations.
/// The emitted helper call reloads the origin pointer before resuming.
unsafe fn run_raw_addr(
    ctx: *mut JitCtx,
    addr: i64,
    body: &[(u8, i32, u32)],
    start_pc: usize,
) -> Option<i64> {
    let c = unsafe { &mut *ctx };
    let tape = unsafe { &mut *c.tape };
    let (end, reason) = run_raw_body(
        tape, addr, body, start_pc, &mut c.steps, u64::MAX, &mut c.min_addr, &mut c.max_addr,
    );
    refresh_tape(c, tape);
    if reason == StopReason::Tape {
        c.stop = 1;
        c.fail_addr = end;
        return None;
    }
    Some(end)
}

extern "C" fn jit_scan(ctx: *mut JitCtx, pc: i32) -> i32 {
    unsafe {
        let prog = &*(*ctx).prog;
        let op = prog.ops[pc as usize];
        let dir = op.b;
        let mut addr = (*ctx).a + op.a as i64;
        if !ctx_ensure_addr(ctx, addr) {
            return 1;
        }
        let mut steps = (*ctx).steps.saturating_add(op.w as u64);
        ctx_touch(ctx, addr);
        let iter_w = op.aux as u64;
        loop {
            if *ctx_cell(ctx, addr) == 0 || dir == 0 {
                break;
            }
            steps = steps.saturating_add(iter_w);
            let next = addr + dir as i64;
            if !ctx_ensure_addr(ctx, next) {
                // The interpreter charges the attempted move and stops
                // on the last valid marker. Flush that prefix on failure.
                break;
            }
            addr = next;
        }
        ctx_touch(ctx, addr);
        let c = &mut *ctx;
        c.a = addr;
        c.steps = steps;
        c.dispatched = c.dispatched.wrapping_add(1);
        c.stop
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
        if run_raw_addr(ctx, addr, &info.body, 1).is_none() {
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
        let Some(ptr) = run_raw_addr(ctx, base, &info.body, 1) else {
            return 1;
        };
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
        if run_raw_addr(ctx, addr, &info.body, 0).is_none() {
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
                c.steps = c.steps.saturating_add(op.w as u64).saturating_add(e.steps);
                c.dispatched = c.dispatched.wrapping_add(1);
                return 1;
            }
            let c = &mut *ctx;
            c.pending_exit = (op.b as usize).wrapping_sub(1);
            c.pending_shape = op.aux as u16;
            c.pending_input = input;
            c.pending_start = c.steps.saturating_add(op.w as u64);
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
const OFF_ENTRIES: i32 = std::mem::offset_of!(JitCtx, entries) as i32;
const OFF_FROWS: i32 = std::mem::offset_of!(JitCtx, fn_rows) as i32;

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
    Bytes(std::ops::Range<usize>),
    Branch { cc: Option<Cc>, label: usize },
}

enum ColdStub {
    Retry { label: usize, pc: usize },
    EnsureAddr { label: usize, cont: usize, off: i64 },
    EnsureRange { label: usize, cont: usize, lo: i64, hi: i64 },
}

struct Emitter {
    items: Vec<Item>,
    bytes: Vec<u8>,
    chunk_start: usize,
    labels: Vec<Option<usize>>,
    bail: usize,
    dispatch: usize,
    start: usize,
    end: usize,
    region_mode: bool,
    cold: Vec<ColdStub>,
}

impl Emitter {
    fn new(start: usize, end: usize, region_mode: bool) -> Emitter {
        let bail = end - start + 1;
        let dispatch = bail + 1;
        Emitter {
            items: Vec::with_capacity((end - start) * 8 + 32),
            bytes: Vec::with_capacity((end - start) * 64 + 256),
            chunk_start: 0,
            labels: vec![None; dispatch + 1],
            bail,
            dispatch,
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
        // Keep all straight-line bytes in one allocation during branch relaxation.
        if self.chunk_start != self.bytes.len() {
            self.items.push(Item::Bytes(self.chunk_start..self.bytes.len()));
            self.chunk_start = self.bytes.len();
        }
    }
    fn bind(&mut self, l: usize) {
        self.flush();
        self.labels[l] = Some(self.items.len());
    }
    fn emit(&mut self, b: &[u8]) {
        self.bytes.extend_from_slice(b);
    }
    fn i32(&mut self, v: i32) {
        self.emit(&v.to_le_bytes());
    }
    fn u32(&mut self, v: u32) {
        self.emit(&v.to_le_bytes());
    }
    fn u64(&mut self, v: u64) {
        self.emit(&v.to_le_bytes());
    }
    fn jcc(&mut self, cc: Cc, l: usize) {
        self.flush();
        self.items.push(Item::Branch { cc: Some(cc), label: l });
    }
    fn jmp(&mut self, l: usize) {
        self.flush();
        self.items.push(Item::Branch { cc: None, label: l });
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
            self.jmp(self.dispatch);
        }
    }
    fn jcc_pc(&mut self, cc: Cc, target: usize) {
        if target >= self.start && target <= self.end {
            self.jcc(cc, target - self.start);
        } else {
            let skip = self.new_label();
            self.jcc(cc.invert(), skip);
            self.mov_eax_imm(target as i32);
            self.jmp(self.dispatch);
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
        let entries = if self.region_mode { self.end - self.start } else { 0 };
        let bitmap_len = entries.div_ceil(8);
        // Budget for the live offsets too. Otherwise the first appended
        // offset can force a second allocation for the entire code body.
        let labels = &self.labels[..entries];
        let live = labels.iter().flatten().count();
        let mut out = Vec::with_capacity(offs[n] + live * 4 + bitmap_len);
        for (i, it) in self.items.iter().enumerate() {
            match it {
                Item::Bytes(range) => out.extend_from_slice(&self.bytes[range.clone()]),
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
        // Fused interiors have no entry. Store only bound labels, in PC
        // order, followed by a bitmap whose length is known from the IR span.
        let mut bitmap = vec![0u8; bitmap_len];
        for (pc, &label) in labels.iter().enumerate() {
            if let Some(i) = label {
                bitmap[pc / 8] |= 1 << (pc % 8);
                out.extend_from_slice(&u32::try_from(offs[i]).ok()?.to_le_bytes());
            }
        }
        out.extend_from_slice(&bitmap);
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
    /// Nonzero status from a slow path stops native execution.
    fn call_helper(&mut self, off: i32, pc: usize) {
        self.invoke_helper(off, pc);
        self.jcc(Cc::Jne, self.bail);
    }
    /// Flush hot registers, call helper(ctx, pc), reload and test its result.
    fn invoke_helper(&mut self, off: i32, pc: usize) {
        self.mov_ctx_r13(OFF_A);
        self.mov_ctx_r14(OFF_STEPS);
        self.mov_ctx_r15(OFF_DISP);
        self.mov_ctx_rbx(OFF_MIN);
        self.mov_ctx_rsi(OFF_MAX);
        self.mov_arg1_imm(pc as i32);
        self.mov_arg0_ctx();
        self.call_ctx(off);
        // A helper may have completed part of a loop before hitting a tape
        // limit. Reload its progress before the epilogue writes registers back.
        self.mov_r12_ctx(OFF_ORIGIN);
        self.mov_r13_ctx(OFF_A);
        self.mov_r14_ctx(OFF_STEPS);
        self.mov_r15_ctx(OFF_DISP);
        self.mov_rbx_ctx(OFF_MIN);
        self.mov_rsi_ctx(OFF_MAX);
        self.test_eax();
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
    fn add_r14_imm(&mut self, v: u64) {
        if v == 0 {
            return;
        }
        if v <= i8::MAX as u64 {
            self.emit(&[0x49, 0x83, 0xc6, v as u8]);
        } else if v <= i32::MAX as u64 {
            self.emit(&[0x49, 0x81, 0xc6]);
            self.i32(v as i32);
        } else {
            // RAX can hold a live cell value or a branch condition.
            self.emit(&[0x49, 0xbb]); // mov r11, weight
            self.u64(v);
            self.emit(&[0x4d, 0x01, 0xde]); // add r14, r11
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
        let (&mod_rm, opcode) = prefix.split_last().unwrap();
        self.emit(opcode);
        match disp {
            0 => self.emit(&[mod_rm, 0x14]),
            -128..=127 => self.emit(&[mod_rm | 0x40, 0x14, disp as u8]),
            _ => {
                self.emit(&[mod_rm | 0x80, 0x14]);
                self.i32(disp);
            }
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
        self.cold.push(if self.region_mode {
            ColdStub::Retry { label: slow, pc }
        } else {
            ColdStub::EnsureAddr { label: slow, cont: ok, off }
        });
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
        self.cold.push(if self.region_mode {
            ColdStub::Retry { label: slow, pc }
        } else {
            ColdStub::EnsureRange { label: slow, cont: ok, lo, hi }
        });
        self.bind(ok);
    }

    /// Emit out-of-line tape-growth stubs after the main body and epilogue.
    fn emit_cold_stubs(&mut self) {
        let cold = std::mem::take(&mut self.cold);
        for stub in cold {
            match stub {
                ColdStub::Retry { label, pc } => {
                    self.bind(label);
                    self.mov_eax_imm(pc as i32);
                    self.jmp(self.bail);
                }
                ColdStub::EnsureAddr { label, cont, off } => {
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
                ColdStub::EnsureRange { label, cont, lo, hi } => {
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

/// ECX holds the input, RDX the run base. The caller checks the two
/// scratch bytes and charges the opening bracket even for a zero input.
fn emit_byte_body(e: &mut Emitter, info: &ByteLoopInfo, off: i32) {
    let operand = off + info.operand as i32;
    let result = off + info.result as i32;
    if info.kind == 1 {
        // Half: accumulate quotient and remainder, each with its own cost.
        e.mov_r8d_ecx();
        e.shr_r8d_1();
        e.add_r8b_r12_rdx_off(operand);
        e.mov_eax_ecx();
        e.and_eax_1();
        e.add_al_r12_rdx_off(result);
        e.mov_r10d_r8d();
        e.imul_r10d_imm32(info.pair_cost as i32);
        e.mov_edi_ecx();
        e.and_edi_1();
        e.imul_edi_imm32(info.tail_cost as i32);
        e.add_r10d_edi();
    } else {
        // Compare: consume min(input, operand) pairs. Only a longer input
        // executes the tail, which clears the excess and the old result.
        e.movzx_r8d_r12_rdx_off(operand);
        e.mov_eax_ecx();
        e.cmp_eax_r8d();
        e.cmovg_eax_r8d();
        e.mov_r10d_eax();
        e.imul_r10d_imm32(info.pair_cost as i32);
        e.cmp_ecx_r8d();
        let no_tail = e.new_label();
        e.jcc(Cc::Jle, no_tail);
        e.movzx_edi_r12_rdx_off(result);
        e.mov_r11d_ecx();
        e.sub_r11d_r8d();
        e.dec_r11d();
        e.add_r11d_edi();
        e.add_r11d_r11d();
        e.add_r11d_imm32(info.tail_cost as i32);
        e.add_r10d_r11d();
        e.store_imm8_r12_rdx_off(result, u8::from(info.kind == 2));
        e.bind(no_tail);
        e.sub_r8d_eax();
        e.store_r8b_r12_rdx_off(operand);
    }
    e.store_imm8_r12_rdx_off(off, 0);
    e.add_r14_r10();
}

/// With fixed source and result, only the operand determines the pair count
/// and whether the tail runs. Reuse the comparison for both decisions.
fn emit_byte_const_compare(e: &mut Emitter, info: &ByteLoopInfo, off: i32, source: u8, result: u8) {
    let operand = off + info.operand as i32;
    let result_off = off + info.result as i32;
    e.movzx_r8d_r12_rdx_off(operand);
    e.emit(&[0x44, 0x89, 0xc0]); // mov eax, r8d
    e.emit(&[0x41, 0x81, 0xf8]); // cmp r8d, source
    e.i32(i32::from(source));
    e.emit(&[0xb9]); // mov ecx, source
    e.i32(i32::from(source));
    e.emit(&[0x0f, 0x43, 0xc1]); // cmovae eax, ecx (pair count)
    e.emit(&[0x19, 0xff]); // sbb edi, edi (tail mask)
    e.sub_r8d_eax();
    e.store_r8b_r12_rdx_off(operand);
    e.store_imm8_r12_rdx_off(off, 0);
    let tail_result = u8::from(info.kind == 2);
    if result != tail_result {
        e.emit(&[0x89, 0xf9]); // mov ecx, edi
        e.emit(&[0x83, 0xe1, result ^ tail_result]); // and ecx, changed bits (low byte)
        e.emit(&[0x83, 0xf1, result]); // xor ecx, original result (low byte)
        e.idx_off(&[0x41, 0x88, 0x0c], result_off, None); // mov [r12+rdx+result], cl
    }
    // pairs*pair_cost + tail*(tail_cost+2*(source-pairs-1+result)).
    // When there is no tail, pairs == source, so the excess term is zero.
    e.imul_eax_imm32(i32::from(info.pair_cost) - 2);
    e.emit(&[0x81, 0xe7]); // and edi, tail_cost - 2 + 2*result
    e.i32(i32::from(info.tail_cost) - 2 + 2 * i32::from(result));
    e.add_eax_edi();
    e.emit(&[0x05]); // add eax, 2*source
    e.i32(2 * i32::from(source));
    e.emit(&[0x49, 0x01, 0xc6]); // add r14, rax
}

/// Charge both inner [-] loops and the round trip to the second cell.
/// The caller tests EAX (the source) and guards both addresses first.
fn emit_clear_pair(e: &mut Emitter, off: i32, delta: i32) {
    e.emit(&[0x4d, 0x8d, 0x34, 0x46]); // lea r14, [r14 + rax*2]
    e.movzx_eax_r12_rdx_off(off + delta);
    e.emit(&[0x4d, 0x8d, 0x34, 0x46]);
    e.add_r14_imm(3 + 2 * delta.unsigned_abs() as u64);
    e.store_imm8_r12_rdx_off(off, 0);
    e.store_imm8_r12_rdx_off(off + delta, 0);
}

/// Cached byte values are local to a straight-line run. A collision simply
/// drops an optimization. Keep the full offset to distinguish distant cells.
/// A prime table size reduces collisions at power-of-two strides.
struct ZeroCells([Option<(i32, u8)>; 127]);

impl Default for ZeroCells {
    fn default() -> Self {
        Self([None; 127])
    }
}

impl ZeroCells {
    fn value(&self, off: i32) -> Option<u8> {
        self.0[off as usize % self.0.len()]
            .filter(|&(address, _)| address == off)
            .map(|(_, value)| value)
    }

    fn contains(&self, off: i32) -> bool {
        self.value(off) == Some(0)
    }

    fn set(&mut self, off: i32, zero: bool) {
        self.set_value(off, zero.then_some(0));
    }

    fn set_value(&mut self, off: i32, value: Option<u8>) {
        self.0[off as usize % self.0.len()] = value.map(|value| (off, value));
    }
}

/// In a non-destructive copy the second transfer restores the source
/// from a zero-initialized temporary. Both loops then run exactly x times.
fn restores_source(prog: &Program, source: &Op, next: &Op, zeros: &ZeroCells) -> bool {
    if next.tag != OP_LINEAR || !zeros.contains(next.a) {
        return false;
    }
    let copy = &prog.linear[source.b as usize];
    let restore = &prog.linear[next.b as usize];
    copy.factor == 1 && restore.factor == 1
        && copy.targets.iter().any(|&(d, n)| source.a + d == next.a && n == 1)
        && matches!(restore.targets.as_slice(), &[(d, 1)] if next.a + d == source.a)
        && next.a + restore.low >= source.a + copy.low
        && next.a + restore.high <= source.a + copy.high
        && copy.iter_weight + restore.iter_weight <= i32::MAX as u64
}

/// The walk's footprint advances monotonically. Check both ends once and
/// check only the advancing end on subsequent iterations. The last valid
/// footprint includes the next control cell, even on a partial retry.
fn emit_walk(e: &mut Emitter, info: &WalkInfo, pc: usize, weight: u32) {
    // Only the native emitter may reorder independent effects. Keep the
    // original IR and raw loop intact for interpreter fallback and retries.
    let mut reordered = info.effects;
    let count = info.count as usize;
    let (mut control, body) =
        match walk_control::Control::detect(info.stride, &mut reordered[..count]) {
            Some((control, body)) => (Some(control), body),
            None => (None, &info.effects[..count]),
        };
    // Peel off independent carries before emitting the remaining effects.
    // The packed word may travel alongside the control and scalar bytes.
    let (payload, body) = match walk_payload::Payload::detect(info.stride, body) {
        Some((payload, body)) => (Some(payload), body),
        None => (None, body),
    };
    let mut effects = match &mut control {
        Some(control) => control.split_scalars(info.stride, body),
        None => body,
    };
    let forward = info.stride > 0;
    let far = if forward { info.high } else { info.low };
    let bound = if forward { OFF_HI } else { OFF_LO };
    let in_range = if forward { Cc::Jl } else { Cc::Jge };
    let head = e.new_label();
    let finish = e.new_label();
    let done = e.new_label();
    let retry = e.new_label();
    e.cold.push(ColdStub::Retry { label: retry, pc });
    e.ensure_addr(0, pc);
    e.update_min_rax();
    e.update_max_rax();
    if let Some(control) = &control {
        control.emit_entry(e);
    } else {
        e.emit(&[0x43, 0x80, 0x3c, 0x2c, 0]); // cmp byte [r12+r13], 0
    }
    e.jcc(Cc::Je, done);
    e.ensure_range(info.low as i64, info.high as i64, pc);
    if forward {
        e.update_min_rax();
    } else {
        e.emit(&[0x48, 0x89, 0xc8]); // mov rax, rcx (upper bound)
        e.update_max_rax();
    }
    e.mov_r10_ctx_field(bound);
    e.emit(&[0x49, 0x81, 0xea]); // sub r10, far
    e.i32(far);
    // Empty walks are scans. Only payload accesses need a second index.
    if count != 0 {
        e.lea_rdx_r13(0);
    }
    if let Some(control) = &control {
        control.emit_start(e);
    }
    if let Some(payload) = &payload {
        payload.emit_entry(e);
    }

    e.bind(head);
    e.add_r14_imm(info.base_steps);
    if let Some(control) = &control {
        control.emit_iteration(e);
    }
    if let Some(payload) = &payload {
        payload.emit_iteration(e);
    }
    while let Some((effect, rest)) = effects.split_first() {
        let packed = packed_walk::emit(e, effects);
        if packed != 0 {
            effects = &effects[packed..];
            continue;
        }
        if effect.transfer_steps == 0 {
            e.idx_off(&[0x41, 0x80, 0x04], effect.source, Some(effect.amount as u8));
        } else {
            e.movzx_eax_r12_rdx_off(effect.source);
            e.add_al_r12_rdx_off(effect.dest);
            e.store_imm8_r12_rdx_off(effect.source, 0);
            e.emit(&[0x48, 0x69, 0xc0]); // imul rax, rax, transfer_steps
            e.i32(effect.transfer_steps as i32);
            e.emit(&[0x49, 0x01, 0xc6]); // add r14, rax
        }
        effects = rest;
    }
    e.emit(&[0x49, 0x81, 0xc5]); // add r13, stride
    e.i32(info.stride);
    if count != 0 {
        e.emit(&[0x4c, 0x89, 0xea]); // mov rdx, r13 (next sources, including on exit)
    }
    if let Some(control) = &control {
        control.emit_next(e);
    } else {
        e.emit(&[0x43, 0x80, 0x3c, 0x2c, 0]); // cmp byte [r12+r13], 0
    }
    e.jcc(Cc::Je, finish);
    e.emit(&[0x4d, 0x39, 0xd5]); // cmp r13, r10
    e.jcc(in_range, head);

    e.bind(finish);
    if let Some(payload) = &payload {
        payload.emit_finish(e);
    }
    e.lea_rax_r13(i64::from(far) - i64::from(info.stride));
    if forward {
        e.update_max_rax();
    } else {
        e.update_min_rax();
    }
    if let Some(control) = &control {
        control.emit_finish(e);
    } else {
        e.emit(&[0x43, 0x80, 0x3c, 0x2c, 0]); // cmp byte [r12+r13], 0
    }
    e.jcc(Cc::Jne, retry);
    e.bind(done);
    e.add_r14_imm(weight as u64);
    e.inc_r15();
}

/// Fuse a run of fixed-pointer ops in a native region. Check the full possible
/// footprint before changing any state. A failed guard returns the first PC to
/// the interpreter, which can grow the tape or report the exact failing op.
/// Only source cells are guaranteed to be touched: a zero linear source skips
/// its targets, including any contribution to the reported address range.
fn emit_cell_run(e: &mut Emitter, prog: &Program, pc: usize, targets: &[bool]) -> usize {
    let mut end = pc;
    let mut low = i32::MAX;
    let mut high = i32::MIN;
    let mut guard_low = i32::MAX;
    let mut guard_high = i32::MIN;
    let mut weight = 0u64;
    let mut cleared = ZeroCells::default();
    while end < e.end && (end == pc || !targets[end - e.start]) {
        let op = prog.ops[end];
        match op.tag {
            OP_MOVE | OP_JZ | OP_JNZ => {}
            OP_CLEAR | OP_ADD => cleared.set(op.a, op.tag == OP_CLEAR),
            OP_IF_CLEAR => {
                cleared.set(op.a, true);
                let dest = op.a + op.b;
                if !cleared.contains(dest) {
                    cleared.set(dest, false);
                }
                guard_low = guard_low.min(op.a + op.b);
                guard_high = guard_high.max(op.a + op.b);
            }
            OP_BYTE => {
                let info = &prog.byte[op.b as usize];
                let flag = op.a + info.flag as i32;
                let join = op.a + info.join as i32;
                // A run may only bail out before its first write. If the
                // scratch values are unknown, start a new guarded run here.
                if end != pc && !(cleared.contains(flag) && cleared.contains(join)) {
                    break;
                }
                cleared.set(flag, true);
                cleared.set(join, true);
                cleared.set(op.a, true);
                cleared.set(op.a + info.operand as i32, false);
                cleared.set(op.a + info.result as i32, false);
                guard_low = guard_low.min(op.a + info.low);
                guard_high = guard_high.max(op.a + info.high);
            }
            OP_LINEAR => {
                let info = &prog.linear[op.b as usize];
                if info.even || info.iter_weight > i32::MAX as u64 {
                    break;
                }
                cleared.set(op.a, true);
                for &(delta, _) in &info.targets {
                    cleared.set(op.a + delta, false);
                }
                guard_low = guard_low.min(op.a + info.low);
                guard_high = guard_high.max(op.a + info.high);
            }
            _ => break,
        }
        low = low.min(op.a);
        high = high.max(op.a);
        weight += op.w as u64;
        end += 1;
        if op.tag == OP_MOVE {
            // A branch testing the new pointer shares the move's guard.
            // Preserve a separate entry when another branch can land there.
            if end < e.end && !targets[end - e.start] {
                let next = prog.ops[end];
                if matches!(next.tag, OP_JZ | OP_JNZ) && next.a == 0 {
                    weight += next.w as u64;
                    end += 1;
                }
            }
            break;
        }
        if matches!(op.tag, OP_JZ | OP_JNZ) {
            break;
        }
    }
    if end == pc || (end == pc + 1 && !matches!(prog.ops[pc].tag, OP_LINEAR | OP_IF_CLEAR | OP_BYTE)) {
        return pc;
    }
    guard_low = guard_low.min(low);
    guard_high = guard_high.max(high);
    let retry = e.new_label();
    e.cold.push(ColdStub::Retry { label: retry, pc });
    e.lea_rax_r13(guard_low as i64);
    e.cmp_rax_ctx(OFF_LO);
    e.jcc(Cc::Jl, retry);
    e.lea_rax_r13(guard_high as i64);
    e.cmp_rax_ctx(OFF_HI);
    e.jcc(Cc::Jge, retry);
    // RDX stays fixed for the entire run. The two scratch cells in a
    // recognized byte loop are adjacent, so a single word test covers both.
    let base = if guard_high.checked_sub(guard_low).is_some() { low } else { 0 };
    e.lea_rdx_r13(base as i64);
    let first = prog.ops[pc];
    if first.tag == OP_BYTE {
        let info = &prog.byte[first.b as usize];
        let flag = first.a - base + info.flag as i32;
        e.idx_off(&[0x66, 0x41, 0x83, 0x3c], flag, Some(0)); // cmp word [r12+rdx+flag], 0
        e.jcc(Cc::Jne, retry);
    }
    if guard_high != high {
        e.lea_rax_r13(high as i64);
    }
    e.update_max_rax();
    e.lea_rax_r13(low as i64);
    e.update_min_rax();
    e.add_r14_imm(weight);
    if end - pc <= i8::MAX as usize {
        e.emit(&[0x49, 0x83, 0xc7, (end - pc) as u8]); // add r15, imm8
    } else {
        e.emit(&[0x49, 0x81, 0xc7]); // add r15, imm32
        e.i32((end - pc) as i32);
    }

    // The value allocator needs R9 and R10, which are live across the
    // separate row sweep emitter. Only try it for ordinary cell runs.
    let mut tail = end;
    while tail > pc && matches!(prog.ops[tail - 1].tag, OP_MOVE | OP_JZ | OP_JNZ) {
        tail -= 1;
    }
    let next = if values::emit(e, prog, &prog.ops[pc..tail], base, low, high) {
        tail
    } else {
        pc
    };
    if next < end {
        emit_cell_body(e, prog, next, end, base, low, high);
    }
    end
}

/// RDX points at the guarded base. The caller accounts for fixed costs
/// and the guaranteed address span, including any loop control cells.
fn emit_cell_body(
    e: &mut Emitter, prog: &Program, pc: usize, end: usize, base: i32, low: i32, high: i32,
) {
    let mut zeros = ZeroCells::default();
    let mut current = pc;
    while current < end {
        let op = &prog.ops[current];
        let packed = match op.tag {
            OP_CLEAR => packed_clear::emit(e, prog, current, end, base, &mut zeros),
            OP_IF_CLEAR => packed_if_clear::emit(e, prog, current, end, base, low, high, &mut zeros),
            OP_LINEAR => packed_copy::emit(e, prog, current, end, base, low, high, &mut zeros),
            _ => None,
        };
        if let Some(next) = packed {
            current = next;
            continue;
        }
        current += 1;
        let off = op.a - base;
        if op.tag == OP_MOVE {
            e.emit(&[0x49, 0x81, 0xc5]); // add r13, delta
            e.i32(op.a);
            if current < end {
                let branch = &prog.ops[current];
                e.idx_off(&[0x41, 0x80, 0x3c], off, Some(0));
                let cc = if branch.tag == OP_JZ { Cc::Je } else { Cc::Jne };
                e.jcc_pc(cc, branch.b as usize);
            }
            break;
        }
        if op.tag == OP_ADD {
            if let Some(before) = zeros.value(op.a) {
                let after = before.wrapping_add(op.b as u8);
                e.store_imm8_r12_rdx_off(off, after);
                zeros.set_value(op.a, Some(after));
            } else {
                e.idx_off(&[0x41, 0x80, 0x04], off, Some(op.b as u8));
            }
            continue;
        }
        if matches!(op.tag, OP_JZ | OP_JNZ) {
            // A terminal branch reads its cell after the preceding stores.
            e.idx_off(&[0x41, 0x80, 0x3c], off, Some(0)); // cmp byte [r12+rdx+off], 0
            let cc = if op.tag == OP_JZ { Cc::Je } else { Cc::Jne };
            e.jcc_pc(cc, op.b as usize);
            break;
        }
        // Entry weights and dispatch counts have already been charged.
        if zeros.contains(op.a) {
            continue;
        }
        if op.tag == OP_BYTE {
            let info = &prog.byte[op.b as usize];
            let source = zeros.value(op.a);
            if source.is_none() {
                e.movzx_ecx_r12_rdx_off(off);
            }
            if op.a + info.low < low || op.a + info.high > high {
                let skip = source.is_none().then(|| e.new_label());
                if let Some(skip) = skip {
                    e.test_ecx();
                    e.jcc(Cc::Je, skip);
                }
                if op.a + info.low < low {
                    e.lea_rax_rdx(off + info.low);
                    e.update_min_rax();
                }
                if op.a + info.high > high {
                    e.lea_rax_rdx(off + info.high);
                    e.update_max_rax();
                }
                if let Some(skip) = skip {
                    e.bind(skip);
                }
            }
            let result = zeros.value(op.a + info.result as i32);
            if let (Some(source), Some(result)) = (source, result)
                && matches!(info.kind, 2 | 3)
            {
                emit_byte_const_compare(e, info, off, source, result);
            } else {
                if let Some(value) = source {
                    e.emit(&[0xb9]); // mov ecx, value
                    e.i32(i32::from(value));
                }
                emit_byte_body(e, info, off);
            }
            zeros.set(op.a, true);
            zeros.set(op.a + info.operand as i32, false);
            zeros.set(op.a + info.result as i32, false);
            continue;
        }
        e.movzx_eax_r12_rdx_off(off);
        if op.tag == OP_IF_CLEAR {
            let skip = e.new_label();
            e.test_eax();
            e.jcc(Cc::Je, skip);
            emit_clear_pair(e, off, op.b);
            if op.a + op.b < low {
                e.lea_rax_rdx(off + op.b);
                e.update_min_rax();
            } else if op.a + op.b > high {
                e.lea_rax_rdx(off + op.b);
                e.update_max_rax();
            }
            e.bind(skip);
            zeros.set(op.a, true);
            let dest = op.a + op.b;
            if !zeros.contains(dest) {
                zeros.set(dest, false);
            }
            continue;
        }
        let mut restored_by = None;
        if op.tag == OP_LINEAR && current < end && restores_source(prog, op, &prog.ops[current], &zeros) {
            restored_by = Some(&prog.ops[current]);
            current += 1;
        } else {
            e.store_imm8_r12_rdx_off(off, 0);
            zeros.set(op.a, true);
        }
        let mut iter_weight = if op.aux == 0 { 2 } else { op.aux as i32 };
        if op.tag == OP_LINEAR {
            let info = &prog.linear[op.b as usize];
            iter_weight = info.iter_weight as i32;
            if let Some(restore) = restored_by {
                iter_weight += prog.linear[restore.b as usize].iter_weight as i32;
            }
            if info.factor != 1 {
                // For an odd source delta the iteration count is x*factor
                // modulo 256. The low byte also determines every target delta.
                e.emit(&[0x6b, 0xc0, info.factor]); // imul eax, eax, imm8
                e.emit(&[0x0f, 0xb6, 0xc0]); // movzx eax, al
            }
            // A conditional range extension only matters for nonzero inputs.
            if op.a + info.low < low || op.a + info.high > high {
                let skip = e.new_label();
                e.test_eax();
                e.jcc(Cc::Je, skip);
                e.emit(&[0x89, 0xc1]); // mov ecx, eax
                if op.a + info.low < low {
                    e.lea_rax_rdx(off + info.low);
                    e.update_min_rax();
                }
                if op.a + info.high > high {
                    e.lea_rax_rdx(off + info.high);
                    e.update_max_rax();
                }
                e.mov_eax_ecx();
                e.bind(skip);
            }
            for &(delta, amount) in &info.targets {
                let dest = op.a + delta;
                if restored_by.is_some_and(|restore| restore.a == dest) {
                    continue;
                }
                if amount == 1 && zeros.contains(dest) {
                    e.store_al_r12_rdx_off(off + delta);
                } else if amount == 1 {
                    e.add_al_r12_rdx_off(off + delta);
                } else {
                    e.emit(&[0x6b, 0xc8, amount as u8]); // imul ecx, eax, imm8
                    e.idx_off(&[0x41, 0x00, 0x0c], off + delta, None);
                }
                zeros.set(dest, false);
            }
        }
        values::emit_weight(e, 0, iter_weight);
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
            let Some(info) = prog.byte.get(op.b as usize) else { return false };
            if op.a.checked_add(info.low).is_none() || op.a.checked_add(info.high).is_none()
                || info.flag as i32 + 1 != info.join as i32
                || [0, info.flag, info.join, info.operand, info.result].iter()
                    .any(|&d| !(info.low..=info.high).contains(&(d as i32)))
            {
                return false;
            }
        }
        OP_WALK => {
            let Some(info) = prog.walk.get(op.b as usize) else { return false };
            let Some(effects) = info.effects.get(..info.count as usize) else { return false };
            let range = info.low..=info.high;
            if !range.contains(&0) || !range.contains(&info.stride)
                || effects.iter().any(|effect| !range.contains(&effect.source)
                    || (effect.transfer_steps != 0 && !range.contains(&effect.dest)))
            {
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

/// A helper can span hot windows because it uses the program's IR. An
/// inline sweep emits only validated operations from the current region.
enum RowLoop {
    Helper(usize),
    Sweep(sweep::Sweep),
}

impl RowLoop {
    fn recognize(prog: &Program, pc: usize, end: usize) -> Option<Self> {
        if let Some(len) = rows::match_len(prog, pc) {
            return Some(Self::Helper(pc + len));
        }
        sweep::Sweep::recognize(prog, pc, end).map(Self::Sweep)
    }

    fn end(&self) -> usize {
        match self {
            Self::Helper(end) => *end,
            Self::Sweep(sweep) => sweep.end,
        }
    }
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
        e.emit(&[0x49, 0x89, 0xd2]); // mov r10, rdx (entry address)
    } else {
        e.emit(&[0x48, 0x89, 0xfd]); // mov rbp, rdi
        e.emit(&[0x49, 0x89, 0xf2]); // mov r10, rsi (entry address)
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
    if region_mode {
        e.emit(&[0x41, 0xff, 0xe2]); // jmp r10
    }

    let count = end - start;
    let mut targets = vec![false; count];
    let mut row_loops = Vec::new();
    if region_mode {
        for pc in start..end {
            if let Some(plan) = RowLoop::recognize(prog, pc, end) {
                // A fused cell run may not hide either branch destination.
                targets[pc - start] = true;
                if plan.end() < end {
                    targets[plan.end() - start] = true;
                }
                row_loops.push((pc, plan));
            }
            let op = prog.ops[pc];
            if matches!(op.tag, OP_JZ | OP_JNZ | OP_CACHE_JZ | OP_CACHE_JNZ)
                && (start..end).contains(&(op.b as usize))
            {
                targets[op.b as usize - start] = true;
            }
        }
    }
    let mut row_loops = row_loops.into_iter().peekable();
    let mut fused_end = start;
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
        if pc < fused_end {
            continue;
        }
        e.bind(rel_pc);
        let op = prog.ops[pc];
        if let Some((_, plan)) = row_loops.next_if(|(start, _)| *start == pc) {
            match plan {
                RowLoop::Helper(next) => {
                    e.invoke_helper(OFF_FROWS, pc);
                    e.jcc_pc(Cc::Jne, next);
                }
                RowLoop::Sweep(sweep) => sweep.emit(&mut e, prog, pc),
            }
        }
        if e.region_mode && op.tag == OP_CACHE_JZ {
            fused_end = conditional::emit(&mut e, prog, pc, &targets);
            if fused_end > pc {
                continue;
            }
        }
        if e.region_mode && matches!(op.tag, OP_MOVE | OP_ADD | OP_CLEAR | OP_LINEAR | OP_IF_CLEAR | OP_BYTE) {
            fused_end = emit_cell_run(&mut e, prog, pc, &targets);
            if pc < fused_end {
                continue;
            }
        }
        match op.tag {
            OP_NOP => {
                e.add_r14_imm(op.w as u64);
                e.inc_r15();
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
                e.ensure_addr(op.a as i64, pc);
                e.emit(&[0x49, 0x89, 0xc5]); // mov r13, rax
                e.add_r14_imm(op.w as u64);
                e.update_min_rax();
                e.update_max_rax();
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
            OP_SCAN if region_mode && op.a == 0 && op.b != 0 => {
                // A scan is a walk without payload. On a boundary retry,
                // only completed strides have been charged. The interpreter
                // handles growth or the cost of the first failing stride.
                let scan = WalkInfo {
                    stride: op.b,
                    low: op.b.min(0),
                    high: op.b.max(0),
                    base_steps: u64::from(op.aux),
                    ..WalkInfo::default()
                };
                emit_walk(&mut e, &scan, pc, op.w);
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
                emit_byte_body(&mut e, info, 0);
                e.add_r14_imm(op.w as u64);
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
                let info = &prog.walk[op.b as usize];
                if region_mode && info.stride != 0 && info.effects[..info.count as usize].iter()
                    .all(|effect| effect.transfer_steps <= i32::MAX as u64)
                {
                    emit_walk(&mut e, info, pc, op.w);
                } else {
                    e.call_helper(OFF_FWALK, pc);
                }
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
                e.add_r14_imm(op.w as u64);
                e.emit(&[0x49, 0xff, 0xc7]);
            }
            OP_OUT => {
                e.ensure_addr(op.a as i64, pc);
                e.update_min_rax();
                e.update_max_rax();
                if !cfg!(windows) {
                    e.mov_ctx_rsi(OFF_MAX);
                }
                e.movzx_out_arg();
                e.mov_arg0_ctx();
                e.add_r14_imm(op.w as u64);
                e.emit(&[0x49, 0xff, 0xc7]);
                e.call_ctx(OFF_FOUT);
                if !cfg!(windows) {
                    e.mov_rsi_ctx(OFF_MAX);
                }
                e.test_eax();
                e.jcc(Cc::Jne, e.bail);
            }
            OP_IN => {
                e.ensure_addr(op.a as i64, pc);
                e.update_min_rax();
                e.update_max_rax();
                e.mov_arg0_ctx();
                if !cfg!(windows) {
                    e.mov_ctx_rsi(OFF_MAX);
                }
                e.call_ctx(OFF_FIN);
                if !cfg!(windows) {
                    e.mov_rsi_ctx(OFF_MAX);
                }
                e.lea_rcx_r13(op.a as i64);
                e.store_al_r12_rcx();
                e.add_r14_imm(op.w as u64);
                e.emit(&[0x49, 0xff, 0xc7]);
            }
            OP_IF_CLEAR => {
                let off = op.a as i64;
                let d = op.b as i64;
                e.ensure_addr(off, pc);
                e.update_min_rax();
                e.update_max_rax();
                e.movzx_eax_r12_rax();
                e.add_r14_imm(op.w as u64);
                let done = e.new_label();
                e.test_eax();
                e.jcc(Cc::Je, done);
                e.ensure_addr(off + d, pc);
                e.update_min_rax();
                e.update_max_rax();
                e.lea_rdx_r13(off);
                e.movzx_eax_r12_rdx_off(0);
                emit_clear_pair(&mut e, 0, op.b);
                e.bind(done);
                e.emit(&[0x49, 0xff, 0xc7]); // inc r15
            }
            OP_JZ => {
                e.ensure_addr(op.a as i64, pc);
                e.update_min_rax();
                e.update_max_rax();
                e.movzx_eax_r12_rax();
                e.add_r14_imm(op.w as u64);
                e.inc_r15();
                e.test_eax();
                e.jcc_pc(Cc::Je, op.b as usize);
            }
            OP_JNZ => {
                e.ensure_addr(op.a as i64, pc);
                e.update_min_rax();
                e.update_max_rax();
                e.movzx_eax_r12_rax();
                e.add_r14_imm(op.w as u64);
                e.inc_r15();
                e.test_eax();
                e.jcc_pc(Cc::Jne, op.b as usize);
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
                e.add_r14_imm(op.w as u64);
                e.inc_r15();
                e.jmp_pc(target);
                e.bind(l_miss);
                e.mov_rax_imm64(target.wrapping_sub(1) as u64);
                e.mov_ctx_rax(OFF_PEND_EXIT);
                e.mov_word_ctx_imm16(OFF_PEND_SHAPE, aux);
                e.mov_ctx_rdi(OFF_PEND_INPUT);
                e.add_r14_imm(op.w as u64);
                e.mov_ctx_r14(OFF_PEND_START);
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
    e.bind(e.dispatch);
    if region_mode {
        // EAX holds the absolute destination PC for branches and fall-through.
        // The sentinel at program end is always null. Guard failures bypass
        // this path so we never retry a failing instruction in native code.
        e.emit(&[0x48, 0x8b, 0x8d]); // mov rcx, [rbp+OFF_ENTRIES]
        e.i32(OFF_ENTRIES);
        e.emit(&[0x48, 0x8b, 0x0c, 0xc1]); // mov rcx, [rcx+rax*8]
        e.emit(&[0x48, 0x85, 0xc9]); // test rcx, rcx
        e.jcc(Cc::Je, e.bail);
        e.emit(&[0xff, 0xe1]); // jmp rcx
    }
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
    e.finish()
}

const FULL_NATIVE_BYTES: u64 = 32 * 1024 * 1024;
// Count work anywhere in the program without enumerating loop candidates
// or spending the code budget on cold prefixes.
const JIT_WINDOW_OPS: usize = 1024;
const JIT_HOT_OPS: u32 = 65_536;
const JIT_CODE_LIMIT: usize = 96 * 1024 * 1024;

/// Raise the work threshold as code accumulates. This leaves space for hot
/// loops reached after long initialization phases in very large guests.
fn jit_threshold(code_bytes: usize) -> u32 {
    let tier = code_bytes.min(JIT_CODE_LIMIT) / (16 * 1024 * 1024);
    JIT_HOT_OPS << (tier * 2)
}

pub struct NativeRegion {
    pub start: usize,
    pub end: usize,
    pub offset: usize,
}

pub struct NativeImage<'a> {
    pub code: &'a [u8],
    pub regions: Vec<NativeRegion>,
    pub whole: bool,
}

const IMAGE_MAGIC: &[u8; 4] = b"BFRN";
// The calling convention and entry table format must match the emitter.
const IMAGE_VERSION: u32 = 13;
const IMAGE_ABI: u8 = if cfg!(windows) { 2 } else { 0 };
const IMAGE_JIT: u8 = 4;

fn image_header(code_len: usize, regions: &[NativeRegion], flags: u8) -> Vec<u8> {
    let mut out = Vec::with_capacity(13 + regions.len() * 24 + code_len);
    out.extend_from_slice(IMAGE_MAGIC);
    out.extend_from_slice(&IMAGE_VERSION.to_le_bytes());
    out.push(IMAGE_ABI | flags);
    out.extend_from_slice(&(regions.len() as u32).to_le_bytes());
    for r in regions {
        out.extend_from_slice(&(r.start as u64).to_le_bytes());
        out.extend_from_slice(&(r.end as u64).to_le_bytes());
        out.extend_from_slice(&(r.offset as u64).to_le_bytes());
    }
    out
}

fn encode_image(code: &[u8], regions: &[NativeRegion], whole: bool) -> Vec<u8> {
    let mut out = image_header(code.len(), regions, u8::from(whole));
    out.extend_from_slice(code);
    out
}

pub fn decode_image(blob: &[u8], backend: Backend) -> Option<NativeImage<'_>> {
    if blob.len() < 13 || &blob[..4] != IMAGE_MAGIC {
        return None;
    }
    let ver = u32::from_le_bytes(blob[4..8].try_into().ok()?);
    let flags = IMAGE_ABI | if backend == Backend::Jit { IMAGE_JIT } else { 0 };
    if ver != IMAGE_VERSION || blob[8] & !1 != flags {
        return None;
    }
    let whole = blob[8] & 1 != 0;
    if whole && backend == Backend::Jit {
        return None;
    }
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
    let code = &blob[pos..];
    if code.is_empty() || regions.is_empty() || regions[0].offset != 0
        || (whole && (regions.len() != 1 || regions[0].start != 0))
        || regions.windows(2).any(|pair| pair[0].offset >= pair[1].offset)
    {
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

pub fn compile_program(prog: &Program, cfg: &Config) -> Option<Vec<u8>> {
    let verbose = !cfg.quiet;
    let t_all = Instant::now();
    if !enabled(cfg) {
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
            // A full window can use the same fusion and guard retries as
            // JIT. Small row kernels also require the indexed entry path.
            let indexed = nops >= JIT_WINDOW_OPS
                || (0..nops).any(|pc| RowLoop::recognize(prog, pc, nops).is_some());
            if let Some(code) = compile_range(prog, 0, nops, indexed, verbose) {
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
                    !indexed,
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
    let (blob, regions, covered_ops) = aot::compile_regions(prog, aot::BUDGET, verbose);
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

/// Resolve the relocation-free trailing offset table only after checking all
/// offsets. A malformed region must never leave a partially populated table.
fn install_entries(entries: &mut [*const u8], code: &[u8], base: *const u8) -> bool {
    let Some(end) = code.len().checked_sub(entries.len().div_ceil(8)) else {
        return false;
    };
    let bitmap = &code[end..];
    if bitmap.first().is_none_or(|bits| bits & 1 == 0)
        || (!entries.len().is_multiple_of(8) && bitmap[bitmap.len() - 1] >> (entries.len() % 8) != 0)
    {
        return false;
    }
    let count: usize = bitmap.iter().map(|b| b.count_ones() as usize).sum();
    let Some(table) = end.checked_sub(count * 4) else {
        return false;
    };
    let mut offsets = code[table..end]
        .chunks_exact(4)
        .map(|chunk| u32::from_le_bytes(chunk.try_into().unwrap()) as usize);
    if offsets.clone().any(|offset| offset == 0 || offset >= table) {
        return false;
    }
    for (pc, slot) in entries.iter_mut().enumerate() {
        *slot = if bitmap[pc / 8] & (1 << (pc % 8)) != 0 {
            base.wrapping_add(offsets.next().unwrap())
        } else {
            std::ptr::null()
        };
    }
    true
}

#[cfg(test)]
mod entry_tests {
    use super::*;

    #[test]
    fn mismatched_abi_or_backend_cannot_install_native_code() {
        let region = NativeRegion { start: 0, end: 1, offset: 0 };
        let mut blob = encode_image(&[0xc3], &[region], true);
        assert!(decode_image(&blob, Backend::Aot).unwrap().whole);
        assert!(decode_image(&blob, Backend::Jit).is_none());
        blob[8] ^= 2; // Other x86-64 calling convention.
        assert!(decode_image(&blob, Backend::Aot).is_none());
        blob[8] = IMAGE_ABI | IMAGE_JIT | 1;
        assert!(decode_image(&blob, Backend::Jit).is_none());
    }

    #[test]
    fn fused_interior_has_no_entry_but_branch_destinations_do() {
        let mut prog = crate::optimizer::build_program(Vec::new(), ParseInfo::default(), true, false);
        prog.ops = vec![
            Op::new(OP_JZ, 0, 3, 1),
            Op::new(OP_ADD, 0, 1, 1),
            Op::new(OP_CLEAR, 1, 0, 1),
            Op::new(OP_CLEAR, 2, 0, 1),
            Op::new(OP_ADD, 3, 1, 1),
        ];
        let code = compile_range(&prog, 0, 5, true, false).unwrap();
        let mut entries = [std::ptr::null(); 5];
        assert!(install_entries(&mut entries, &code, code.as_ptr()));
        assert_eq!(entries.map(|entry| !entry.is_null()), [true, true, false, true, false]);

        // A branch from a different window is unknown when compiling
        // this one. Its unbound target must resume through the interpreter.
        let code = compile_range(&prog, 1, 5, true, false).unwrap();
        assert!(install_entries(&mut entries[1..], &code, code.as_ptr()));
        assert!(entries[3].is_null());
    }

    #[test]
    fn invalid_bitmap_or_offset_cannot_publish_partial_entries() {
        let mut entries = [std::ptr::null(); 3];
        for code in [
            &[0x05][..], // missing offsets
            &[0, 0, 1, 0, 0, 0, 0x02], // missing region start
            &[0, 0, 1, 0, 0, 0, 0x81], // bit past the last PC
            &[0, 0, 1, 0, 0, 0, 2, 0, 0, 0, 0x05], // second offset in table
        ] {
            assert!(!install_entries(&mut entries, code, code.as_ptr()));
            assert!(entries.iter().all(|entry| entry.is_null()));
        }
    }
}

/// Executable native regions plus per-region entry map for interpreter
/// re-entry. Supports a precompiled AOT image or runtime JIT compilation of
/// candidate loop regions when their interpreted work crosses a threshold.
pub struct RegionEngine {
    ctx: JitCtx,
    allocs: Vec<(*mut u8, usize)>,
    regions: Vec<RegionEntry>,
    /// Absolute entry addresses for native branches. The last slot is a
    /// sentinel for program exit. The allocation is fixed for the entire run.
    entries: Vec<*const u8>,
    /// Interpreted ops per aligned window. Empty for static AOT regions.
    hits: Vec<u32>,
    threshold: u32,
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
    pub interpret_one: bool,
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
            entries: std::ptr::null(),
            fn_rows: rows::execute,
            row_plans: rows::Plans::default(),
        };
        (ctx, tape_mem, base_off, tape_cap)
    }

    pub fn new(
        prog: *const Program,
        tape: *mut Tape,
        out: *mut OutBuf,
        input: *mut InBuf,
        sys: *mut LinuxIo,
        cached: Option<NativeImage<'_>>,
        jit_mode: bool,
        verbose: bool,
    ) -> RegionEngine {
        let p = unsafe { &*prog };
        let nops = p.ops.len();
        let mut entries = vec![std::ptr::null(); nops + 1];
        let mut allocs = Vec::new();
        let mut regions = Vec::new();
        let mut total_code = 0usize;
        if let Some(img) = cached {
            if let Some(base) = exec_mem::alloc_exec(img.code) {
                total_code = img.code.len();
                allocs.push((base, total_code));
                for (i, r) in img.regions.iter().enumerate() {
                    let next_off = img.regions.get(i + 1).map_or(total_code, |n| n.offset);
                    if r.start >= r.end || r.end > nops || next_off <= r.offset {
                        continue;
                    }
                    if !install_entries(
                        &mut entries[r.start..r.end],
                        &img.code[r.offset..next_off],
                        base.wrapping_add(r.offset),
                    ) {
                        continue;
                    }
                    regions.push(RegionEntry {
                        start: r.start,
                        end: r.end,
                        alloc: 0,
                        offset: r.offset,
                        code_len: next_off - r.offset,
                    });
                }
            }
        }
        let hits = if jit_mode {
            vec![0; nops.div_ceil(JIT_WINDOW_OPS)]
        } else {
            Vec::new()
        };
        if jit_mode && verbose {
            eprintln!(
                "[bfr] jit: {} cached regions, {} candidate hot regions",
                regions.len(), hits.len()
            );
        }
        let (ctx, tape_mem, tape_base, tape_cap) = Self::make_ctx(prog, tape, out, input, sys);
        RegionEngine {
            ctx,
            allocs,
            regions,
            entries,
            hits,
            threshold: jit_threshold(total_code),
            jit_mode,
            dirty: false,
            verbose,
            total_code,
            tape_mem,
            tape_base,
            tape_cap,
        }
    }

    /// Any instruction can be an entry point, including a branch into the
    /// middle of a window or fall-through from a neighboring native region.
    #[inline(always)]
    pub fn should_enter(&mut self, pc: usize) -> bool {
        if !self.entries[pc].is_null() {
            return true;
        }
        if !self.jit_mode {
            return false;
        }
        let window = pc / JIT_WINDOW_OPS;
        let hits = &mut self.hits[window];
        if *hits < self.threshold {
            *hits += 1;
            if *hits == self.threshold {
                *hits = u32::MAX;
                self.compile_candidate(window);
                return !self.entries[pc].is_null();
            }
        }
        false
    }

    // A failed or over-budget window stays marked even if the threshold rises.
    #[cold]
    fn compile_candidate(&mut self, window: usize) {
        let start = window * JIT_WINDOW_OPS;
        let end = (start + JIT_WINDOW_OPS).min(self.entries.len() - 1);
        // An installed window can still have holes inside fused runs.
        if self.total_code >= JIT_CODE_LIMIT
            || self.entries[start..end].iter().any(|entry| !entry.is_null())
        {
            return;
        }
        let prog = unsafe { &*self.ctx.prog };
        let t0 = Instant::now();
        let Some(code) = compile_range(prog, start, end, true, false) else {
            if self.verbose {
                eprintln!("[bfr] jit: region {}..{} cannot compile", start, end);
            }
            return;
        };
        if self.total_code + code.len() > JIT_CODE_LIMIT {
            return;
        }
        let Some(base) = exec_mem::alloc_exec(&code) else {
            return;
        };
        if !install_entries(&mut self.entries[start..end], &code, base) {
            exec_mem::free_exec(base, code.len());
            return;
        }
        let alloc = self.allocs.len();
        self.allocs.push((base, code.len()));
        self.regions.push(RegionEntry {
            start,
            end,
            alloc,
            offset: 0,
            code_len: code.len(),
        });
        self.total_code += code.len();
        self.dirty = true;
        if self.verbose {
            eprintln!(
                "[bfr] jit: hot region triggered {}..{} ops={} hits={} code_bytes={} in {:.3}s",
                start,
                end,
                end - start,
                self.threshold,
                code.len(),
                t0.elapsed().as_secs_f64()
            );
        }
        self.threshold = jit_threshold(self.total_code);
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
        let mut regs = Vec::with_capacity(self.regions.len());
        let mut offset = 0;
        for r in &self.regions {
            regs.push(NativeRegion {
                start: r.start,
                end: r.end,
                offset,
            });
            offset += r.code_len;
        }
        // Copy each region straight into the final image. A second code
        // buffer could otherwise add the entire JIT budget to peak memory.
        let mut blob = image_header(offset, &regs, IMAGE_JIT);
        for r in &self.regions {
            let (base, _) = self.allocs[r.alloc];
            let slice = unsafe { std::slice::from_raw_parts(base.add(r.offset), r.code_len) };
            blob.extend_from_slice(slice);
        }
        Some(blob)
    }
    #[allow(clippy::too_many_arguments)]
    pub fn enter(
        &mut self,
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
        // Every region has the same prologue and stack layout. Enter through
        // the first one and jump to the requested instruction with live state.
        let entry = self.entries[pc];
        debug_assert!(!entry.is_null());
        let first = &self.regions[0];
        let base = self.allocs[first.alloc].0;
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
        self.ctx.entries = self.entries.as_ptr();
        let f: extern "C" fn(*mut JitCtx, *const u8) -> i32 =
            unsafe { std::mem::transmute(base.add(first.offset)) };
        let _ = f(&mut self.ctx, entry);
        let next_pc = self.ctx.next_pc as usize;
        RegionOutcome {
            next_pc,
            interpret_one: self.entries.get(next_pc).is_some_and(|entry| !entry.is_null()),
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
pub(crate) mod exec_mem {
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
    pub fn free_exec(p: *mut u8, _size: usize) {
        unsafe {
            VirtualFree(p as *mut c_void, 0, 0x8000);
        }
    }
}

#[cfg(not(windows))]
pub(crate) mod exec_mem {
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
            // The x86-64 backend writes fresh mappings before first execution.
            // Instruction and data caches are coherent on this architecture.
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
    image: &NativeImage<'_>,
    prog: &Program,
    cfg: &Config,
    tape: &mut Tape,
    out: &mut OutBuf,
    input: &mut InBuf,
    sys: &mut Option<LinuxIo>,
) -> Option<RunStats> {
    let code = image.code;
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
        entries: std::ptr::null(),
        fn_rows: rows::execute,
        row_plans: rows::Plans::default(),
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
