//! Optimizing interpreter for the optimized IR.
//!
//! The main dispatch loop runs `Program` ops with raw tape pointers. Hot paths
//! handle `Add`/`Move`/`Out`/`In`/`Clear` directly and use closed-form
//! execution for classified loops (Linear/Even, Clear, IfClear, Scan, Byte,
//! Walk, Cache), falling back to an exact step-by-step body execution when
//! flags, step budget or tape range prevent the fast path. Loop result caches
//! store input/output/step counts for repeated loop shapes. Statistics and
//! syscall state are updated through the shared context types.

use crate::cli::Config;
use crate::io::{InBuf, OutBuf};
use crate::op::*;
use crate::optimizer::Program;
use crate::stats::{RunStats, StopReason};
use crate::syscall::LinuxIo;
use crate::tape::Tape;

/// Run a retained loop body from a logical address. A walk can cross the
/// current allocation after some iterations have already committed. Grow
/// at the actual move and resume there, even if growth recenters the tape.
/// Both execution engines refresh their cached pointers after this call.
#[allow(clippy::too_many_arguments)]
pub(crate) fn run_raw_body(
    tape: &mut Tape,
    mut addr: i64,
    body: &[(u8, i32, u32)],
    mut pc: usize,
    steps: &mut u64,
    limit: u64,
    min_addr: &mut i64,
    max_addr: &mut i64,
) -> (i64, StopReason) {
    while pc < body.len() {
        let (kind, val, weight) = body[pc];
        pc += 1;
        if kind == RAW_MOVE {
            addr += val as i64;
        }
        if kind != RAW_NOP {
            let index = tape.addr_to_index(addr).or_else(|| {
                tape.grow_for_range(addr, addr)?;
                tape.addr_to_index(addr)
            });
            let Some(index) = index else {
                return (addr, StopReason::Tape);
            };
            *min_addr = (*min_addr).min(addr);
            *max_addr = (*max_addr).max(addr);
            let cell = &mut tape.mem[index];
            match kind {
                RAW_ADD => *cell = cell.wrapping_add(val as u8),
                RAW_JZ | RAW_JNZ if (kind == RAW_JZ) == (*cell == 0) => {
                    let Ok(target) = usize::try_from(val) else {
                        return (addr, StopReason::Tape);
                    };
                    pc = target;
                }
                _ => {}
            }
        }
        *steps = steps.saturating_add(weight as u64);
        if *steps > limit {
            *steps = limit;
            return (addr, StopReason::Limit);
        }
    }
    (addr, StopReason::Normal)
}

#[repr(C)]
#[derive(Clone, Copy)]
pub(crate) struct CacheEntry {
    pub(crate) shape: u16,
    pub(crate) input: u64,
    pub(crate) output: u64,
    pub(crate) steps: u64,
}

pub(crate) const CACHE_BITS: u32 = 16;
pub(crate) const CACHE_SIZE: usize = 1 << CACHE_BITS;

pub fn run_interp(
    prog: &Program,
    cfg: &Config,
    tape: &mut Tape,
    out: &mut OutBuf,
    input: &mut InBuf,
    sys: &mut Option<LinuxIo>,
    native: Option<crate::jit::NativeImage<'_>>,
) -> RunStats {
    let mut stats = RunStats {
        program_ops: prog.folded_ops,
        optimized_ops: prog.ops.len(),
        program_cmds: prog.info.n_cmd,
        max_depth: prog.info.max_depth,
        backend: "interp",
        ..RunStats::default()
    };
    let t0 = std::time::Instant::now();
    let mut cap = tape.cap as isize;
    let mut base_off = tape.base_off as i64;
    let mut mem = tape.mem.as_mut_ptr();
    let mut ptr: isize = tape.base_off;
    let mut min_addr: i64 = 0;
    let mut max_addr: i64 = 0;
    let mut steps: u64 = 0;
    let mut dispatched: u64 = 0;
    let limit = if cfg.max_steps == 0 {
        u64::MAX
    } else {
        cfg.max_steps
    };
    let ops = &prog.ops;
    let nops = ops.len();
    let mut pc: usize = 0;
    let mut cache: Vec<CacheEntry> = vec![
        CacheEntry {
            shape: u16::MAX,
            input: 0,
            output: 0,
            steps: 0,
        };
        CACHE_SIZE
    ];
    let mut pending_exit: usize = usize::MAX;
    let mut pending_shape: u16 = 0;
    let mut pending_input: u64 = 0;
    let mut pending_start: u64 = 0;
    let mut stop = StopReason::Normal;
    let mut tape_err_at: Option<(usize, i64)> = None;

    let sys_ptr = match sys.as_mut() {
        Some(s) => s as *mut LinuxIo,
        None => std::ptr::null_mut(),
    };
    let is_jit = matches!(cfg.backend, crate::cli::Backend::Jit) && crate::jit::enabled(cfg);
    let mut engine = (is_jit || native.is_some()).then(|| {
        crate::jit::RegionEngine::new(
            prog as *const Program,
            tape as *mut Tape,
            out as *mut OutBuf,
            input as *mut InBuf,
            sys_ptr,
            native,
            is_jit,
            !cfg.quiet,
        )
    });

    // Check once before dispatch, including fall-through and native exits.
    'outer: while pc < nops {
        if let Some(eng) = engine.as_mut() {
            if eng.should_enter(pc) {
                let a = ptr as i64 - base_off;
                let outcome = eng.enter(
                    pc,
                    a,
                    steps,
                    dispatched,
                    min_addr,
                    max_addr,
                    pending_exit,
                    pending_shape,
                    pending_input,
                    pending_start,
                    &mut cache,
                );
                mem = tape.mem.as_mut_ptr();
                cap = tape.cap as isize;
                base_off = tape.base_off as i64;
                ptr = (outcome.a + base_off) as isize;
                steps = outcome.steps;
                dispatched = outcome.dispatched;
                min_addr = outcome.min_addr;
                max_addr = outcome.max_addr;
                pending_exit = outcome.pending_exit;
                pending_shape = outcome.pending_shape;
                pending_input = outcome.pending_input;
                pending_start = outcome.pending_start;
                if outcome.stop != 0 {
                    if outcome.stop == 1 {
                        tape_err_at = Some((outcome.next_pc, outcome.fail_addr));
                        stop = StopReason::Tape;
                    } else {
                        stop = StopReason::Io;
                    }
                    break 'outer;
                }
                if outcome.guest_exited {
                    stop = StopReason::Normal;
                    break 'outer;
                }
                pc = outcome.next_pc;
                if !outcome.interpret_one {
                    continue 'outer;
                }
            }
        }
        macro_rules! tape_fail_at {
            ($lo:expr, $hi:expr) => {{
                let alo = ($lo as i64) - base_off;
                let ahi = ($hi as i64) - base_off;
                if let Some(shift) = tape.grow_for_range(alo, ahi) {
                    mem = tape.mem.as_mut_ptr();
                    cap = tape.cap as isize;
                    base_off = tape.base_off as i64;
                    ptr += shift;
                    dispatched -= 1;
                    continue 'outer;
                }
                tape_err_at = Some((pc, if alo < 0 { alo } else { ahi }));
                stop = StopReason::Tape;
                break 'outer;
            }};
        }
        macro_rules! tape_fail {
            ($idx:expr) => {
                tape_fail_at!($idx, $idx)
            };
        }

        macro_rules! run_body {
            ($addr:expr, $body:expr, $start:expr, $walk:expr) => {{
                let (end_addr, reason) = run_raw_body(
                    tape, $addr, $body, $start, &mut steps, limit, &mut min_addr, &mut max_addr,
                );
                if reason != StopReason::Normal {
                    if reason == StopReason::Tape {
                        tape_err_at = Some((pc, end_addr));
                    }
                    stop = reason;
                    break 'outer;
                }
                mem = tape.mem.as_mut_ptr();
                cap = tape.cap as isize;
                // Balanced loops may operate at an offset from the IR pointer.
                // Only a walk changes the pointer's logical address.
                let next = if $walk { end_addr } else { ptr as i64 - base_off };
                base_off = tape.base_off as i64;
                ptr = (next + base_off) as isize;
            }};
        }

        let op = unsafe { *ops.get_unchecked(pc) };
        dispatched += 1;
        match op.tag {
            OP_ADD => {
                let idx = ptr + op.a as isize;
                if (idx as usize) >= cap as usize {
                    tape_fail!(idx);
                }
                let addr = idx as i64 - base_off;
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                unsafe {
                    let cell = mem.offset(idx);
                    *cell = (*cell).wrapping_add(op.b as u8);
                }
                steps = steps.saturating_add(op.w as u64);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                pc += 1;
            }
            OP_MOVE => {
                let nptr = ptr + op.a as isize;
                if (nptr as usize) >= cap as usize {
                    tape_fail!(nptr);
                }
                ptr = nptr;
                let addr = ptr as i64 - base_off;
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                steps = steps.saturating_add(op.w as u64);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                pc += 1;
            }
            OP_OUT => {
                let idx = ptr + op.a as isize;
                if (idx as usize) >= cap as usize {
                    tape_fail!(idx);
                }
                let addr = idx as i64 - base_off;
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                let b = unsafe { *mem.offset(idx) };
                let res = match sys {
                    Some(ls) => ls.out_byte(out, input, b),
                    None => out.push_byte(b),
                };
                if res.is_err() {
                    stop = StopReason::Io;
                    break;
                }
                steps = steps.saturating_add(op.w as u64);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                pc += 1;
                if let Some(ls) = sys.as_ref() {
                    if ls.exited {
                        stop = StopReason::Normal;
                        break;
                    }
                }
            }
            OP_IN => {
                let idx = ptr + op.a as isize;
                if (idx as usize) >= cap as usize {
                    tape_fail!(idx);
                }
                let addr = idx as i64 - base_off;
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                let _ = out.flush_buf();
                let b = if let Some(ls) = sys.as_mut() {
                    if let Some(r) = ls.take_reply() {
                        r as u8
                    } else {
                        let c = input.getc();
                        if c < 0 { 0 } else { c as u8 }
                    }
                } else {
                    let c = input.getc();
                    if c < 0 { 0 } else { c as u8 }
                };
                unsafe {
                    *mem.offset(idx) = b;
                }
                steps = steps.saturating_add(op.w as u64);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                pc += 1;
            }
            OP_CLEAR => {
                let idx = ptr + op.a as isize;
                if (idx as usize) >= cap as usize {
                    tape_fail!(idx);
                }
                let addr = idx as i64 - base_off;
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                let x = unsafe { *mem.offset(idx) };
                let iter_w = if op.aux != 0 { op.aux as u64 } else { 2 };
                let cost = if x == 0 {
                    op.w as u64
                } else {
                    op.w as u64 + x as u64 * iter_w
                };
                if steps.saturating_add(cost) <= limit {
                    if x != 0 {
                        unsafe {
                            *mem.offset(idx) = 0;
                        }
                    }
                    steps += cost;
                    pc += 1;
                } else {
                    // Exact-ish fallback: run the clear loop one decrement at a time.
                    steps = steps.saturating_add(op.w as u64);
                    if steps > limit {
                        steps = limit;
                        stop = StopReason::Limit;
                        break;
                    }
                    let mut cur = x;
                    while cur != 0 {
                        if steps.saturating_add(iter_w) <= limit {
                            cur = cur.wrapping_sub(1);
                            unsafe {
                                *mem.offset(idx) = cur;
                            }
                            steps += iter_w;
                        } else {
                            // Execute the '-' op if it fits, then stop at the limit.
                            if steps < limit {
                                cur = cur.wrapping_sub(1);
                                unsafe {
                                    *mem.offset(idx) = cur;
                                }
                                steps = limit;
                            } else {
                                steps = limit;
                            }
                            stop = StopReason::Limit;
                            break;
                        }
                    }
                    if stop == StopReason::Limit {
                        break;
                    }
                    pc += 1;
                }
            }
            OP_LINEAR => {
                let idx = ptr + op.a as isize;
                if (idx as usize) >= cap as usize {
                    tape_fail!(idx);
                }
                let addr = idx as i64 - base_off;
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                let x = unsafe { *mem.offset(idx) };
                let info = unsafe { prog.linear.get_unchecked(op.b as usize) };
                if x == 0 {
                    let cost = op.w as u64;
                    if steps.saturating_add(cost) <= limit {
                        steps += cost;
                        pc += 1;
                    } else {
                        steps = limit;
                        stop = StopReason::Limit;
                        break;
                    }
                    continue;
                }
                let n: u8 = if info.even {
                    if x % info.divisor != 0 {
                        0
                    } else {
                        ((x / info.divisor).wrapping_mul(info.factor)) & (255 / info.divisor)
                    }
                } else {
                    x.wrapping_mul(info.factor)
                };
                let can_closed = n != 0;
                if can_closed {
                    let cost = op.w as u64 + n as u64 * info.iter_weight;
                    let lo_addr = addr + info.low as i64;
                    let hi_addr = addr + info.high as i64;
                    let lo_idx = idx + info.low as isize;
                    let hi_idx = idx + info.high as isize;
                    if (lo_idx as usize) >= cap as usize || (hi_idx as usize) >= cap as usize {
                        tape_fail_at!(lo_idx, hi_idx);
                    }
                    if steps.saturating_add(cost) <= limit {
                        unsafe {
                            for &(toff, td) in &info.targets {
                                let ti = idx + toff as isize;
                                let c = mem.offset(ti);
                                *c = (*c).wrapping_add((n as i32).wrapping_mul(td) as u8);
                            }
                            *mem.offset(idx) = 0;
                        }
                        if lo_addr < min_addr {
                            min_addr = lo_addr;
                        }
                        if hi_addr > max_addr {
                            max_addr = hi_addr;
                        }
                        steps += cost;
                        pc += 1;
                        continue;
                    }
                }
                // Fallback: execute the linear body one iteration at a time.
                steps = steps.saturating_add(op.w as u64);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                run_body!(addr, &info.body, 0, false);
                pc += 1;
            }
            OP_SCAN => {
                let dir = op.b as isize;
                let mut idx = ptr + op.a as isize;
                if (idx as usize) >= cap as usize {
                    tape_fail!(idx);
                }
                let start_addr = idx as i64 - base_off;
                if start_addr < min_addr {
                    min_addr = start_addr;
                }
                if start_addr > max_addr {
                    max_addr = start_addr;
                }
                steps = steps.saturating_add(op.w as u64);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                let iter_w = op.aux as u64;
                loop {
                    let cell = unsafe { *mem.offset(idx) };
                    if cell == 0 || dir == 0 {
                        break;
                    }
                    if steps.saturating_add(iter_w) > limit {
                        steps = limit;
                        stop = StopReason::Limit;
                        break;
                    }
                    steps += iter_w;
                    let nidx = idx + dir;
                    if (nidx as usize) >= cap as usize {
                        let lo = idx.min(nidx);
                        let hi = idx.max(nidx);
                        let alo = lo as i64 - base_off;
                        let ahi = hi as i64 - base_off;
                        if let Some(shift) = tape.grow_for_range(alo, ahi) {
                            mem = tape.mem.as_mut_ptr();
                            cap = tape.cap as isize;
                            base_off = tape.base_off as i64;
                            ptr += shift;
                            idx += shift;
                        } else {
                            tape_err_at = Some((pc, if alo < 0 { alo } else { ahi }));
                            stop = StopReason::Tape;
                            break;
                        }
                    }
                    idx += dir;
                }
                let end_addr = idx as i64 - base_off;
                let lo = start_addr.min(end_addr);
                let hi = start_addr.max(end_addr);
                if lo < min_addr {
                    min_addr = lo;
                }
                if hi > max_addr {
                    max_addr = hi;
                }
                ptr = idx;
                if stop != StopReason::Normal {
                    break;
                }
                pc += 1;
            }
            OP_BYTE => {
                let idx = ptr + op.a as isize;
                if (idx as usize) >= cap as usize {
                    tape_fail!(idx);
                }
                let addr = idx as i64 - base_off;
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                let info = unsafe { prog.byte.get_unchecked(op.b as usize) };
                let x = unsafe { *mem.offset(idx) };
                if x == 0 {
                    let cost = op.w as u64;
                    if steps.saturating_add(cost) <= limit {
                        steps += cost;
                        pc += 1;
                        continue;
                    }
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                let flag_idx = idx + info.flag as isize;
                let join_idx = idx + info.join as isize;
                let lo_idx = idx + info.low as isize;
                let hi_idx = idx + info.high as isize;
                if (lo_idx as usize) >= cap as usize || (hi_idx as usize) >= cap as usize {
                    tape_fail_at!(lo_idx, hi_idx);
                }
                let mut fast =
                    unsafe { *mem.offset(flag_idx) == 0 && *mem.offset(join_idx) == 0 };
                if fast {
                    let y = unsafe { *mem.offset(idx + info.operand as isize) };
                    let result = unsafe { *mem.offset(idx + info.result as isize) };
                    let mut cost: u64;
                    if info.kind == 1 {
                        // BYTE_LOOP_HALF
                        cost = op.w as u64
                            + (x >> 1) as u64 * info.pair_cost as u64
                            + (x & 1) as u64 * info.tail_cost as u64;
                        if steps.saturating_add(cost) <= limit {
                            unsafe {
                                let oc = mem.offset(idx + info.operand as isize);
                                *oc = (*oc).wrapping_add(x >> 1);
                                let rc = mem.offset(idx + info.result as isize);
                                *rc = (*rc).wrapping_add(x & 1);
                                *mem.offset(idx) = 0;
                            }
                            if (addr + info.low as i64) < min_addr {
                                min_addr = addr + info.low as i64;
                            }
                            if (addr + info.high as i64) > max_addr {
                                max_addr = addr + info.high as i64;
                            }
                            steps += cost;
                            pc += 1;
                            continue;
                        }
                        fast = false;
                    } else {
                        let pairs = x.min(y);
                        cost = op.w as u64 + pairs as u64 * info.pair_cost as u64;
                        if x > y {
                            cost = cost
                                + info.tail_cost as u64
                                + 2 * (x as i64 - y as i64 - 1 + result as i64) as u64;
                        }
                        if steps.saturating_add(cost) <= limit {
                            unsafe {
                                let oc = mem.offset(idx + info.operand as isize);
                                *oc = y.wrapping_sub(pairs);
                                if x > y {
                                    let rc = mem.offset(idx + info.result as isize);
                                    *rc = if info.kind == 2 { 1 } else { 0 };
                                }
                                *mem.offset(idx) = 0;
                            }
                            if (addr + info.low as i64) < min_addr {
                                min_addr = addr + info.low as i64;
                            }
                            if (addr + info.high as i64) > max_addr {
                                max_addr = addr + info.high as i64;
                            }
                            steps += cost;
                            pc += 1;
                            continue;
                        }
                        fast = false;
                    }
                }
                if !fast {
                    // Fallback: raw body from pc=1.
                    steps = steps.saturating_add(op.w as u64);
                    if steps > limit {
                        steps = limit;
                        stop = StopReason::Limit;
                        break;
                    }
                    run_body!(addr, &info.body, 1, false);
                    pc += 1;
                }
            }
            OP_WALK => {
                let idx = ptr;
                if (idx as usize) >= cap as usize {
                    tape_fail!(idx);
                }
                let addr = idx as i64 - base_off;
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                let info = unsafe { prog.walk.get_unchecked(op.b as usize) };
                let x = unsafe { *mem.offset(idx) };
                if x == 0 {
                    let cost = op.w as u64;
                    if steps.saturating_add(cost) <= limit {
                        steps += cost;
                        pc += 1;
                        continue;
                    }
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                // Optimistic walk acceleration.
                let mut lp: isize = 0;
                let mut cost = op.w as u64;
                let mut completed = false;
                loop {
                    let cur = idx + lp;
                    if unsafe { *mem.offset(cur) } == 0 {
                        completed = true;
                        break;
                    }
                    if cost.saturating_add(info.max_steps) > limit.saturating_sub(steps) {
                        break;
                    }
                    let lo = cur + info.low as isize;
                    let hi = cur + info.high as isize;
                    if (lo as usize) >= cap as usize || (hi as usize) >= cap as usize {
                        break;
                    }
                    cost += info.base_steps;
                    unsafe {
                        for i in 0..info.count as usize {
                            let e = info.effects[i];
                            if e.transfer_steps == 0 {
                                let cell = mem.offset(cur + e.source as isize);
                                *cell = (*cell).wrapping_add(e.amount as u8);
                            } else {
                                let src = mem.offset(cur + e.source as isize);
                                let dst = mem.offset(cur + e.dest as isize);
                                let v = *src;
                                *dst = (*dst).wrapping_add(v);
                                *src = 0;
                                cost += v as u64 * e.transfer_steps;
                            }
                        }
                    }
                    let la = cur as i64 - base_off;
                    if (la + info.low as i64) < min_addr {
                        min_addr = la + info.low as i64;
                    }
                    if (la + info.high as i64) > max_addr {
                        max_addr = la + info.high as i64;
                    }
                    lp += info.stride as isize;
                }
                if completed {
                    let cur = idx + lp;
                    if (cur as usize) >= cap as usize {
                        tape_fail!(cur);
                    }
                    let la = cur as i64 - base_off;
                    if la < min_addr {
                        min_addr = la;
                    }
                    if la > max_addr {
                        max_addr = la;
                    }
                    steps += cost;
                    ptr = cur;
                    pc += 1;
                    continue;
                }
                // Partial: apply already-accounted cost, then fall back to raw body
                // starting from the current pointer position.
                steps = steps.saturating_add(cost);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                let resume_addr = addr + lp as i64;
                run_body!(resume_addr, &info.body, 1, true);
                pc += 1;
            }
            OP_IF_CLEAR => {
                let idx = ptr + op.a as isize;
                let d = op.b;
                if (idx as usize) >= cap as usize {
                    tape_fail!(idx);
                }
                let addr = idx as i64 - base_off;
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                let x = unsafe { *mem.offset(idx) };
                if x == 0 {
                    let cost = op.w as u64;
                    if steps.saturating_add(cost) <= limit {
                        steps += cost;
                        pc += 1;
                    } else {
                        steps = limit;
                        stop = StopReason::Limit;
                        break;
                    }
                } else {
                    let didx = idx + d as isize;
                    if (didx as usize) >= cap as usize {
                        tape_fail_at!(idx.min(didx), idx.max(didx));
                    }
                    min_addr = min_addr.min(addr + d as i64);
                    max_addr = max_addr.max(addr + d as i64);
                    let y = unsafe { *mem.offset(didx) };
                    let cost = op.w as u64 + 3 + 2 * x as u64 + 2 * y as u64 + 2 * d.unsigned_abs() as u64;
                    if steps.saturating_add(cost) <= limit {
                        unsafe {
                            *mem.offset(idx) = 0;
                            *mem.offset(didx) = 0;
                        }
                        steps += cost;
                        pc += 1;
                    } else {
                        steps = limit;
                        stop = StopReason::Limit;
                        break;
                    }
                }
            }
            OP_CACHE_JZ => {
                let idx = ptr + op.a as isize;
                if (idx as usize) >= cap as usize {
                    tape_fail!(idx);
                }
                let addr = idx as i64 - base_off;
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                let x = unsafe { *mem.offset(idx) };
                if pending_exit == usize::MAX && x != 0 {
                    let shape = unsafe { prog.cache.get_unchecked(op.aux as usize) };
                    let lo = idx + shape.low as isize;
                    let hi = idx + shape.high as isize;
                    if (lo as usize) >= cap as usize || (hi as usize) >= cap as usize {
                        tape_fail_at!(lo, hi);
                    }
                    {
                        let mut input: u64 = 0;
                        unsafe {
                            for j in 0..shape.count as usize {
                                input = (input << 8)
                                    | *mem.offset(idx + shape.offsets[j] as isize) as u64;
                            }
                        }
                        let h = input
                            .wrapping_add(op.aux as u64)
                            .wrapping_mul(0x9e3779b97f4a7c15);
                        let ci = (h >> (64 - CACHE_BITS)) as usize;
                        let e = cache[ci];
                        if e.shape == op.aux && e.input == input {
                            // The header can include pointer moves specific to
                            // this site. Only the body cost is shared.
                            let cost = (op.w as u64).saturating_add(e.steps);
                            if steps.saturating_add(cost) <= limit {
                                let mut output = e.output;
                                unsafe {
                                    for j in (0..shape.count as usize).rev() {
                                        *mem.offset(idx + shape.offsets[j] as isize) =
                                            output as u8;
                                        output >>= 8;
                                    }
                                }
                                if (addr + shape.low as i64) < min_addr {
                                    min_addr = addr + shape.low as i64;
                                }
                                if (addr + shape.high as i64) > max_addr {
                                    max_addr = addr + shape.high as i64;
                                }
                                steps += cost;
                                pc = op.b as usize;
                                continue;
                            }
                        } else {
                            pending_exit = (op.b as usize).wrapping_sub(1);
                            pending_shape = op.aux;
                            pending_input = input;
                            pending_start = steps.saturating_add(op.w as u64);
                        }
                    }
                }
                steps = steps.saturating_add(op.w as u64);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                if x == 0 {
                    pc = op.b as usize;
                } else {
                    pc += 1;
                }
            }
            OP_CACHE_JNZ => {
                let idx = ptr + op.a as isize;
                if (idx as usize) >= cap as usize {
                    tape_fail!(idx);
                }
                let addr = idx as i64 - base_off;
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                {
                    let shape = unsafe { prog.cache.get_unchecked(op.aux as usize) };
                    let lo = idx + shape.low as isize;
                    let hi = idx + shape.high as isize;
                    if (lo as usize) >= cap as usize || (hi as usize) >= cap as usize {
                        tape_fail_at!(lo, hi);
                    }
                }
                let z = unsafe { *mem.offset(idx) == 0 };
                steps = steps.saturating_add(op.w as u64);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                if !z {
                    pc = op.b as usize;
                } else {
                    if pending_exit == pc {
                        let shape = unsafe { prog.cache.get_unchecked(op.aux as usize) };
                        let mut output: u64 = 0;
                        unsafe {
                            for j in 0..shape.count as usize {
                                output = (output << 8)
                                    | *mem.offset(idx + shape.offsets[j] as isize) as u64;
                            }
                        }
                        let h = pending_input
                            .wrapping_add(pending_shape as u64)
                            .wrapping_mul(0x9e3779b97f4a7c15);
                        let ci = (h >> (64 - CACHE_BITS)) as usize;
                        cache[ci] = CacheEntry {
                            shape: pending_shape,
                            input: pending_input,
                            output,
                            steps: steps - pending_start,
                        };
                        pending_exit = usize::MAX;
                    }
                    pc += 1;
                }
            }
            OP_JZ => {
                let idx = ptr + op.a as isize;
                if (idx as usize) >= cap as usize {
                    tape_fail!(idx);
                }
                let addr = idx as i64 - base_off;
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                let z = unsafe { *mem.offset(idx) == 0 };
                steps = steps.saturating_add(op.w as u64);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                if z {
                    pc = op.b as usize;
                } else {
                    pc += 1;
                }
            }
            OP_JNZ => {
                let idx = ptr + op.a as isize;
                if (idx as usize) >= cap as usize {
                    tape_fail!(idx);
                }
                let addr = idx as i64 - base_off;
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                let nz = unsafe { *mem.offset(idx) != 0 };
                steps = steps.saturating_add(op.w as u64);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                if nz {
                    pc = op.b as usize;
                } else {
                    pc += 1;
                }
            }
            OP_SET => {
                let idx = ptr + op.a as isize;
                if (idx as usize) >= cap as usize {
                    tape_fail!(idx);
                }
                let addr = idx as i64 - base_off;
                if addr < min_addr {
                    min_addr = addr;
                }
                if addr > max_addr {
                    max_addr = addr;
                }
                unsafe {
                    *mem.offset(idx) = op.b as u8;
                }
                steps = steps.saturating_add(op.w as u64);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                pc += 1;
            }
            OP_NOP => {
                steps = steps.saturating_add(op.w as u64);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                pc += 1;
            }
            _ => {
                pc += 1;
            }
        }
    }

    if let Some((opc, addr)) = tape_err_at {
        if addr < 0 && !cfg.allow_negative {
            eprintln!(
                "[bfr] error: data pointer moved below address 0 (address {addr}, op #{opc})"
            );
        } else {
            eprintln!(
                "[bfr] error: data pointer out of tape bounds (address {addr}, op #{opc}, --max-tape {})",
                tape.max_cap
            );
        }
    }
    if let Some(eng) = engine.as_mut() {
        stats.jit_code_bytes = eng.code_bytes();
        stats.jit_chunks = eng.region_count();
        stats.jit_entries = eng.region_count();
        if !cfg.no_cache && cfg.optimize && cfg.fold && eng.is_jit() && eng.is_dirty() {
            stats.jit_image = eng.export_image();
        }
    }
    tape.min_addr = min_addr;
    tape.max_addr = max_addr;
    stats.steps = steps;
    stats.dispatched = dispatched;
    stats.min_addr = min_addr;
    stats.max_addr = max_addr;
    stats.tape_cap = tape.cap;
    stats.output_bytes = out.total;
    stats.stop = stop;
    if let Some(ls) = sys.as_ref() {
        stats.guest_exited = ls.exited;
        stats.guest_status = ls.exit_status;
    }
    stats.run_seconds = t0.elapsed().as_secs_f64();
    stats
}
