//! Optimization passes and loop classification.
//!
//! Input is the folded raw operation stream from `parse.rs`. Passes include
//! lexical cleanup, dead-store elimination inside straight-line blocks,
//! constant propagation, loop classification (Clear, Linear/Even, IfClear,
//! Scan, Byte, Walk, Cache) and loop deduplication/caching. Output is the
//! optimized `Program` IR consumed by the interpreter, JIT/AOT and trace
//! backends. Every optimized op keeps the original command weight so step
//! counts stay equal to the folded program. See `README.md` for the pass list.

use crate::op::*;
use std::collections::HashMap;
use std::hash::{BuildHasherDefault, Hasher};

#[derive(Default)]
struct FxHasher(u64);
impl Hasher for FxHasher {
    #[inline]
    fn finish(&self) -> u64 { self.0 }
    #[inline]
    fn write(&mut self, bytes: &[u8]) {
        let mut h = self.0;
        for &b in bytes { h = (h.rotate_left(5) ^ b as u64).wrapping_mul(0x517cc1b727220a95); }
        self.0 = h;
    }
    #[inline]
    fn write_u64(&mut self, v: u64) { self.0 = (self.0.rotate_left(5) ^ v).wrapping_mul(0x517cc1b727220a95); }
    #[inline]
    fn write_u32(&mut self, v: u32) { self.write_u64(v as u64); }
    #[inline]
    fn write_usize(&mut self, v: usize) { self.write_u64(v as u64); }
}
type FastMap<K, V> = HashMap<K, V, BuildHasherDefault<FxHasher>>;

pub struct Program {
    pub ops: Vec<Op>,
    pub linear: Vec<LinearInfo>,
    pub byte: Vec<ByteLoopInfo>,
    pub walk: Vec<WalkInfo>,
    pub cache: Vec<CacheInfo>,
    pub info: ParseInfo,
    pub folded_ops: usize,
}

#[derive(Default)]
struct Sides {
    linear: Vec<LinearInfo>,
    byte: Vec<ByteLoopInfo>,
    walk: Vec<WalkInfo>,
    cache: Vec<CacheInfo>,
    linear_map: FastMap<u64, Vec<u32>>,
    byte_map: FastMap<u64, Vec<u32>>,
    walk_map: FastMap<u64, Vec<u32>>,
    cache_map: FastMap<u64, Vec<u32>>,
}

fn fnv_u64(mut h: u64, v: u64) -> u64 {
    h ^= v;
    h = h.wrapping_mul(0x100000001b3);
    h
}

fn tombstone() -> RawOp {
    RawOp {
        val: 0,
        w: 0,
        kind: RAW_NOP,
        kind2: 0,
        aux: 0,
    }
}

fn lexical_pass(ops: &mut [RawOp]) {
    let mut last: Option<usize> = None;
    for i in 0..ops.len() {
        match ops[i].kind {
            RAW_ADD | RAW_MOVE => {
                if let Some(li) = last {
                    if ops[li].kind == ops[i].kind {
                        let s = ops[li].val as i64 + ops[i].val as i64;
                        if s >= i32::MIN as i64 && s <= i32::MAX as i64 {
                            ops[li].val = s as i32;
                            ops[li].w = ops[li].w.saturating_add(ops[i].w);
                            ops[i] = tombstone();
                            if ops[li].val == 0 {
                                ops[li].kind = RAW_NOP;
                                last = None;
                            }
                            continue;
                        }
                    }
                }
                last = Some(i);
            }
            RAW_NOP => {
                if ops[i].w > 0 {
                    if let Some(li) = last {
                        if ops[li].kind == RAW_ADD || ops[li].kind == RAW_MOVE {
                            ops[li].w = ops[li].w.saturating_add(ops[i].w);
                            ops[i].w = 0;
                        } else {
                            last = None;
                        }
                    } else {
                        last = None;
                    }
                }
            }
            _ => {
                last = None;
            }
        }
    }
}

fn dead_store_pass(ops: &mut [RawOp]) {
    let mut p: i64 = 0;
    // Small linear maps: blocks between loops are short.
    let mut pending: Vec<(i64, usize, u32)> = Vec::with_capacity(16);
    for i in 0..ops.len() {
        match ops[i].kind {
            RAW_MOVE => {
                p += ops[i].val as i64;
            }
            RAW_ADD => {
                if ops[i].val == 0 {
                    ops[i].kind = RAW_NOP;
                    continue;
                }
                if let Some(pos) = pending.iter().position(|e| e.0 == p) {
                    let (_, old_idx, old_w) = pending.swap_remove(pos);
                    let old_val = ops[old_idx].val;
                    ops[old_idx] = tombstone();
                    ops[i].val = old_val.wrapping_add(ops[i].val);
                    ops[i].w = ops[i].w.saturating_add(old_w);
                }
                pending.push((p, i, ops[i].w));
            }
            RAW_IN => {
                if let Some(pos) = pending.iter().position(|e| e.0 == p) {
                    let (_, old_idx, old_w) = pending.swap_remove(pos);
                    ops[old_idx] = tombstone();
                    ops[i].w = ops[i].w.saturating_add(old_w);
                }
            }
            RAW_OUT => {
                if let Some(pos) = pending.iter().position(|e| e.0 == p) {
                    pending.swap_remove(pos);
                }
            }
            RAW_JZ | RAW_JNZ => {
                pending.clear();
            }
            _ => {}
        }
    }
}

fn compute_loop_balance(ops: &[RawOp]) -> Vec<bool> {
    let mut bal = vec![false; ops.len()];
    struct Frame {
        open: usize,
        net: i64,
        ok: bool,
    }
    let mut stack: Vec<Frame> = Vec::new();
    for (i, op) in ops.iter().enumerate() {
        match op.kind {
            RAW_MOVE => {
                if let Some(f) = stack.last_mut() {
                    f.net += op.val as i64;
                }
            }
            RAW_JZ => {
                stack.push(Frame {
                    open: i,
                    net: 0,
                    ok: true,
                });
            }
            RAW_JNZ => {
                if let Some(f) = stack.pop() {
                    let b = f.ok && f.net == 0;
                    bal[f.open] = b;
                    if !b {
                        if let Some(parent) = stack.last_mut() {
                            parent.ok = false;
                        }
                    }
                }
            }
            _ => {}
        }
    }
    bal
}

fn known_get(known: &[(i64, u8)], p: i64) -> Option<u8> {
    known.iter().find(|e| e.0 == p).map(|e| e.1)
}

fn known_set(known: &mut Vec<(i64, u8)>, p: i64, v: u8) {
    if let Some(e) = known.iter_mut().find(|e| e.0 == p) {
        e.1 = v;
    } else {
        known.push((p, v));
    }
}

fn known_remove(known: &mut Vec<(i64, u8)>, p: i64) {
    if let Some(pos) = known.iter().position(|e| e.0 == p) {
        known.swap_remove(pos);
    }
}

fn const_prop_pass(ops: &mut [RawOp]) {
    let bal = compute_loop_balance(ops);
    let mut known: Vec<(i64, u8)> = Vec::with_capacity(16);
    let mut p: i64 = 0;
    let mut stack: Vec<(i64, bool)> = Vec::new();
    let mut i = 0usize;
    while i < ops.len() {
        match ops[i].kind {
            RAW_NOP => {
                i += 1;
            }
            RAW_MOVE => {
                p += ops[i].val as i64;
                i += 1;
            }
            RAW_ADD => {
                if ops[i].val == 0 {
                    ops[i].kind = RAW_NOP;
                } else if let Some(k) = known_get(&known, p) {
                    let nv = k.wrapping_add(ops[i].val as u8);
                    known_set(&mut known, p, nv);
                }
                i += 1;
            }
            RAW_OUT => {
                i += 1;
            }
            RAW_IN => {
                known_remove(&mut known, p);
                i += 1;
            }
            RAW_JZ => {
                let exit = ops[i].val as usize;
                let balanced = bal[i];
                match known_get(&known, p) {
                    Some(0) => {
                        // Loop is provably skipped: keep only its entry weight.
                        ops[i].kind = RAW_NOP;
                        for k in (i + 1)..exit.min(ops.len()) {
                            ops[k] = tombstone();
                        }
                        i = exit.min(ops.len());
                    }
                    Some(_) => {
                        // Condition is known nonzero: the first check always enters.
                        ops[i].aux |= RAW_ALWAYS;
                        stack.push((p, balanced));
                        known.clear();
                        i += 1;
                    }
                    None => {
                        stack.push((p, balanced));
                        known.clear();
                        i += 1;
                    }
                }
            }
            RAW_JNZ => {
                if let Some((entry_p, balanced)) = stack.pop() {
                    if balanced {
                        p = entry_p;
                        known.clear();
                        known_set(&mut known, p, 0);
                    } else {
                        known.clear();
                        p = 0;
                    }
                }
                i += 1;
            }
            _ => {
                i += 1;
            }
        }
    }
}

fn compact_raw(mut ops: Vec<RawOp>) -> Vec<RawOp> {
    let n = ops.len();
    let mut map = vec![0u32; n + 1];
    let mut w = 0usize;
    let mut carry_w: u32 = 0;
    for r in 0..n {
        map[r] = w as u32;
        let mut op = ops[r];
        if op.kind == RAW_NOP {
            // Keep the step weight but drop the no-op so it does not break loop pattern matching.
            carry_w = carry_w.saturating_add(op.w);
            continue;
        }
        if carry_w != 0 {
            op.w = op.w.saturating_add(carry_w);
            carry_w = 0;
        }
        ops[w] = op;
        w += 1;
    }
    if carry_w != 0 {
        ops[w] = RawOp {
            val: 0,
            w: carry_w,
            kind: RAW_NOP,
            kind2: 0,
            aux: 0,
        };
        w += 1;
    }
    map[n] = w as u32;
    ops.truncate(w);
    for i in 0..w {
        if ops[i].kind == RAW_JZ || ops[i].kind == RAW_JNZ {
            let old = ops[i].val as usize;
            let newv = if old <= n { map[old] } else { map[n] };
            ops[i].val = newv as i32;
        }
    }
    ops
}

// ---------------------------------------------------------------------------
// Loop classification (clear / linear / byte / walk decoders)
// ---------------------------------------------------------------------------

fn classify_linear(
    ops: &[RawOp],
    open: usize,
    close: usize,
    sides: &mut Sides,
) -> Option<(u16, bool)> {
    let mut pos: i32 = 0;
    let mut low: i32 = 0;
    let mut high: i32 = 0;
    let mut delta: u8 = 0;
    let mut iter_weight: u64 = ops[close].w as u64;
    let mut h: u64 = 0xcbf29ce484222325;
    for j in (open + 1)..close {
        let op = &ops[j];
        iter_weight = iter_weight.saturating_add(op.w as u64);
        h = fnv_u64(fnv_u64(fnv_u64(h, op.kind as u64), op.val as u64), op.w as u64);
        match op.kind {
            RAW_MOVE => {
                pos = pos.checked_add(op.val)?;
                if pos < low {
                    low = pos;
                }
                if pos > high {
                    high = pos;
                }
            }
            RAW_ADD => {
                if pos == 0 {
                    delta = delta.wrapping_add(op.val as u8);
                }
            }
            _ => return None,
        }
    }
    if pos != 0 || delta == 0 {
        return None;
    }
    let close_op = &ops[close];
    h = fnv_u64(fnv_u64(fnv_u64(h, close_op.kind as u64), 0), close_op.w as u64);
    let even = (delta & 1) == 0;
    if let Some(list) = sides.linear_map.get(&h) {
        for &idx in list {
            let info = &sides.linear[idx as usize];
            if info.delta != delta
                || info.iter_weight != iter_weight
                || info.low != low
                || info.high != high
                || info.body.len() != close - open
            {
                continue;
            }
            let mut ok = true;
            for (k, j) in ((open + 1)..=close).enumerate() {
                let (rk, rv, rw) = if j == close {
                    (close_op.kind, 0, close_op.w)
                } else {
                    (ops[j].kind, ops[j].val, ops[j].w)
                };
                if info.body[k] != (rk, rv, rw) {
                    ok = false;
                    break;
                }
            }
            if ok {
                return Some((idx as u16, info.even));
            }
        }
    }
    if sides.linear.len() >= (u16::MAX as usize >> 1) {
        return None;
    }
    let divisor = if even {
        delta & delta.wrapping_neg()
    } else {
        0
    };
    let factor = if even {
        iteration_factor(delta / divisor)
    } else {
        iteration_factor(delta)
    };
    let mut targets: Vec<(i32, i32)> = Vec::new();
    let mut p2: i32 = 0;
    for j in (open + 1)..close {
        let op = &ops[j];
        if op.kind == RAW_MOVE {
            p2 = p2.checked_add(op.val)?;
        } else if p2 != 0 {
            if let Some(t) = targets.iter_mut().find(|t| t.0 == p2) {
                t.1 = t.1.wrapping_add(op.val);
            } else {
                targets.push((p2, op.val));
            }
        }
    }
    targets.retain(|t| (t.1 as u8) != 0);
    let mut body = Vec::with_capacity(close - open);
    for j in (open + 1)..close {
        body.push((ops[j].kind, ops[j].val, ops[j].w));
    }
    body.push((ops[close].kind, 0, ops[close].w));
    let info = LinearInfo {
        delta,
        factor,
        even,
        divisor,
        iter_weight,
        low,
        high,
        targets,
        body,
    };
    let idx = sides.linear.len() as u32;
    sides.linear.push(info);
    sides.linear_map.entry(h).or_default().push(idx);
    Some((idx as u16, even))
}

fn decode_walk(ops: &[RawOp], open: usize, close: usize) -> Option<WalkInfo> {
    let mut pos: i64 = 0;
    let mut low: i64 = 0;
    let mut high: i64 = 0;
    let mut base: u64 = ops[close].w as u64;
    let mut extra: u64 = 0;
    let mut effects: [WalkEffect; 12] = [WalkEffect::default(); 12];
    let mut count: usize = 0;
    let mut j = open + 1;
    while j < close {
        let op = &ops[j];
        if op.kind == RAW_MOVE {
            pos += op.val as i64;
            base = base.saturating_add(op.w as u64);
            if pos < low {
                low = pos;
            }
            if pos > high {
                high = pos;
            }
            if pos < i32::MIN as i64 || pos > i32::MAX as i64 {
                return None;
            }
            j += 1;
            continue;
        }
        if count == 12 {
            return None;
        }
        if op.kind == RAW_ADD {
            effects[count] = WalkEffect {
                source: pos as i32,
                dest: 0,
                amount: op.val,
                transfer_steps: 0,
            };
            count += 1;
            base = base.saturating_add(op.w as u64);
            j += 1;
            continue;
        }
        // Nested transfer loop: [ - > + < ]
        if op.kind != RAW_JZ
            || j + 5 >= close
            || ops[j + 1].kind != RAW_ADD
            || ops[j + 1].val != -1
            || ops[j + 2].kind != RAW_MOVE
            || ops[j + 3].kind != RAW_ADD
            || ops[j + 3].val != 1
            || ops[j + 4].kind != RAW_MOVE
            || ops[j + 4].val != -ops[j + 2].val
            || ops[j + 5].kind != RAW_JNZ
        {
            return None;
        }
        let dest = pos + ops[j + 2].val as i64;
        if dest < i32::MIN as i64 || dest > i32::MAX as i64 {
            return None;
        }
        if dest < low {
            low = dest;
        }
        if dest > high {
            high = dest;
        }
        let mut transfer_steps: u64 = 0;
        for k in (j + 1)..=(j + 5) {
            transfer_steps = transfer_steps.saturating_add(ops[k].w as u64);
        }
        effects[count] = WalkEffect {
            source: pos as i32,
            dest: dest as i32,
            amount: 0,
            transfer_steps,
        };
        count += 1;
        extra = extra.saturating_add(255 * transfer_steps);
        base = base.saturating_add(ops[j].w as u64);
        j += 6;
    }
    if pos == 0 || extra == 0 {
        return None;
    }
    let mut body = Vec::with_capacity(close - open + 1);
    for k in open..=close {
        let v = if ops[k].kind == RAW_JZ || ops[k].kind == RAW_JNZ {
            ops[k].val - open as i32
        } else {
            ops[k].val
        };
        body.push((ops[k].kind, v, ops[k].w));
    }
    Some(WalkInfo {
        stride: pos as i32,
        low: low as i32,
        high: high as i32,
        effects,
        count: count as u8,
        base_steps: base,
        max_steps: base.saturating_add(extra),
        body,
    })
}

#[derive(Clone, Copy)]
struct ByteToken {
    op: u8,
    cell: u8,
    delta: i32,
}

const BYTE_LOOP_NONE: u8 = 0;
const BYTE_LOOP_HALF: u8 = 1;
const BYTE_LOOP_LT: u8 = 2;
const BYTE_LOOP_GE: u8 = 3;

fn match_byte_loop(
    ops: &[RawOp],
    open: usize,
    close: usize,
    pattern: &[ByteToken],
) -> Option<[i32; 5]> {
    let mut cells = [128i32; 5];
    let mut token = 0usize;
    let mut pos: i32 = 0;
    for j in (open + 1)..close {
        let op = &ops[j];
        if op.kind == RAW_MOVE {
            if op.val < -127 || op.val > 127 {
                return None;
            }
            pos += op.val;
            if pos < -127 || pos > 127 {
                return None;
            }
            continue;
        }
        if token == pattern.len() || op.kind != pattern[token].op {
            return None;
        }
        if op.kind == RAW_ADD && op.val != pattern[token].delta {
            return None;
        }
        let symbol = pattern[token].cell as usize;
        token += 1;
        if cells[symbol] == 128 {
            cells[symbol] = pos;
        }
        if cells[symbol] != pos {
            return None;
        }
        if op.kind == RAW_JZ && symbol == 2 {
            pos -= 1;
        }
    }
    if token != pattern.len() || pos != 0 || cells[0] != 0 {
        return None;
    }
    for i in 0..5 {
        for j in 0..i {
            if cells[i] == cells[j] {
                return None;
            }
        }
    }
    Some(cells)
}

fn byte_loop_cost(
    ops: &[RawOp],
    open: usize,
    close: usize,
    operand: i32,
    input: u8,
    other: u8,
) -> u32 {
    let mut tape = [0u8; 255];
    let mut steps: u32 = 0;
    let mut pos: usize = 127;
    tape[pos] = input;
    tape[(pos as i32 + operand) as usize] = other;
    let count = close - open + 1;
    let start = open;
    let mut pc: usize = 0;
    let mut ticks: u32 = 0;
    while pc < count && ticks < count as u32 * 2 {
        ticks += 1;
        let op = &ops[open + pc];
        pc += 1;
        if op.kind == RAW_ADD || op.kind == RAW_MOVE {
            steps = steps.wrapping_add(op.w);
            if op.kind == RAW_ADD {
                tape[pos] = tape[pos].wrapping_add(op.val as u8);
            } else {
                pos = (pos as i32 + op.val) as usize;
            }
        } else {
            steps = steps.wrapping_add(op.w);
            if (op.kind == RAW_JZ) == (tape[pos] == 0) {
                pc = (op.val as usize).wrapping_sub(start);
            }
        }
        if pc == count {
            return steps;
        }
    }
    0
}

fn decode_byte_loop(ops: &[RawOp], open: usize, close: usize) -> Option<ByteLoopInfo> {
    const DEC: i32 = -1;
    const INC: i32 = 1;
    let tok = |op: u8, cell: u8, delta: i32| ByteToken { op, cell, delta };
    let open_b = |cell: u8| tok(RAW_JZ, cell, 0);
    let close_b = |cell: u8| tok(RAW_JNZ, cell, 0);
    // ZERO(i) expands to OPEN(i), DEC(i), CLOSE(i)
    let half: Vec<ByteToken> = vec![
        tok(RAW_ADD, 0, DEC),
        open_b(1),
        tok(RAW_ADD, 1, DEC),
        close_b(1),
        tok(RAW_ADD, 1, INC),
        open_b(0),
        tok(RAW_ADD, 0, DEC),
        tok(RAW_ADD, 3, INC),
        open_b(1),
        tok(RAW_ADD, 1, DEC),
        close_b(1),
        close_b(1),
        open_b(2),
        open_b(1),
        tok(RAW_ADD, 1, DEC),
        close_b(1),
        tok(RAW_ADD, 4, INC),
        close_b(2),
    ];
    let compare: Vec<ByteToken> = vec![
        tok(RAW_ADD, 0, DEC),
        open_b(1),
        tok(RAW_ADD, 1, DEC),
        close_b(1),
        tok(RAW_ADD, 1, INC),
        open_b(3),
        tok(RAW_ADD, 3, DEC),
        open_b(1),
        tok(RAW_ADD, 1, DEC),
        close_b(1),
        close_b(1),
        open_b(2),
        open_b(1),
        tok(RAW_ADD, 1, DEC),
        close_b(1),
        open_b(0),
        tok(RAW_ADD, 0, DEC),
        close_b(0),
        open_b(4),
        tok(RAW_ADD, 4, DEC),
        close_b(4),
        tok(RAW_ADD, 4, INC),
        close_b(2),
    ];
    let compare_inverse: Vec<ByteToken> = vec![
        tok(RAW_ADD, 0, DEC),
        open_b(1),
        tok(RAW_ADD, 1, DEC),
        close_b(1),
        tok(RAW_ADD, 1, INC),
        open_b(3),
        tok(RAW_ADD, 3, DEC),
        open_b(1),
        tok(RAW_ADD, 1, DEC),
        close_b(1),
        close_b(1),
        open_b(2),
        open_b(1),
        tok(RAW_ADD, 1, DEC),
        close_b(1),
        open_b(0),
        tok(RAW_ADD, 0, DEC),
        close_b(0),
        open_b(4),
        tok(RAW_ADD, 4, DEC),
        close_b(4),
        close_b(2),
    ];
    let count = close - open + 1;
    if count < 23 || count > 64 {
        return None;
    }
    let (kind, cells, pair, tail) =
        if let Some(cells) = match_byte_loop(ops, open, close, &half) {
            if cells[1] != 1 || cells[2] != 2 {
                return None;
            }
            let pair = byte_loop_cost(ops, open, close, cells[3], 2, 0);
            let tail = byte_loop_cost(ops, open, close, cells[3], 1, 0);
            (BYTE_LOOP_HALF, cells, pair, tail)
        } else {
            let (kind, cells) = if let Some(c) = match_byte_loop(ops, open, close, &compare) {
                (BYTE_LOOP_LT, c)
            } else if let Some(c) = match_byte_loop(ops, open, close, &compare_inverse) {
                (BYTE_LOOP_GE, c)
            } else {
                return None;
            };
            if cells[1] != cells[3] + 1 || cells[2] != cells[3] + 2 {
                return None;
            }
            let pair = byte_loop_cost(ops, open, close, cells[3], 1, 1);
            let tail = byte_loop_cost(ops, open, close, cells[3], 1, 0);
            (kind, cells, pair, tail)
        };
    let entry = ops[open].w.max(1);
    if pair < entry + 1 || tail < entry + 1 || pair > 65535 || tail > 65535 {
        return None;
    }
    let mut lo = i32::MAX;
    let mut hi = i32::MIN;
    for c in cells {
        lo = lo.min(c);
        hi = hi.max(c);
    }
    let mut body = Vec::with_capacity(count);
    for k in open..=close {
        let v = if ops[k].kind == RAW_JZ || ops[k].kind == RAW_JNZ {
            ops[k].val - open as i32
        } else {
            ops[k].val
        };
        body.push((ops[k].kind, v, ops[k].w));
    }
    Some(ByteLoopInfo {
        kind,
        pair_cost: (pair - entry) as u16,
        tail_cost: (tail - entry) as u16,
        flag: cells[1] as i8,
        join: cells[2] as i8,
        operand: cells[3] as i8,
        result: cells[4] as i8,
        low: lo - 1,
        high: hi,
        body,
    })
}

fn dedup_byte(sides: &mut Sides, info: ByteLoopInfo) -> Option<u16> {
    let h = fnv_u64(
        fnv_u64(
            fnv_u64(info.kind as u64, info.pair_cost as u64),
            info.tail_cost as u64,
        ),
        (info.flag as u64) | ((info.join as u64) << 8) | ((info.operand as u64) << 16) | ((info.result as u64) << 24),
    );
    let mut h = fnv_u64(fnv_u64(h, info.low as u64), info.high as u64);
    for &(k, v, w) in &info.body {
        h = fnv_u64(fnv_u64(fnv_u64(h, k as u64), v as u64), w as u64);
    }
    if let Some(list) = sides.byte_map.get(&h) {
        for &idx in list {
            if sides.byte[idx as usize] == info {
                return Some(idx as u16);
            }
        }
    }
    if sides.byte.len() >= (u16::MAX as usize >> 1) {
        return None;
    }
    let idx = sides.byte.len() as u32;
    sides.byte.push(info);
    sides.byte_map.entry(h).or_default().push(idx);
    Some(idx as u16)
}

fn dedup_walk(sides: &mut Sides, info: WalkInfo) -> Option<u16> {
    let mut h = 0xcbf29ce484222325u64;
    h = fnv_u64(h, info.stride as u64);
    h = fnv_u64(h, info.low as u64);
    h = fnv_u64(h, info.high as u64);
    h = fnv_u64(h, info.base_steps);
    h = fnv_u64(h, info.max_steps);
    for i in 0..info.count as usize {
        let e = info.effects[i];
        h = fnv_u64(h, e.source as u64);
        h = fnv_u64(h, e.dest as u64);
        h = fnv_u64(h, e.amount as u64);
        h = fnv_u64(h, e.transfer_steps);
    }
    for &(k, v, w) in &info.body {
        h = fnv_u64(fnv_u64(fnv_u64(h, k as u64), v as u64), w as u64);
    }
    if let Some(list) = sides.walk_map.get(&h) {
        for &idx in list {
            if sides.walk[idx as usize] == info {
                return Some(idx as u16);
            }
        }
    }
    if sides.walk.len() >= (u16::MAX as usize >> 1) {
        return None;
    }
    let idx = sides.walk.len() as u32;
    sides.walk.push(info);
    sides.walk_map.entry(h).or_default().push(idx);
    Some(idx as u16)
}


fn classify_cache(
    ops: &[RawOp],
    open: usize,
    close: usize,
    sides: &mut Sides,
) -> Option<u16> {
    let count = close - open + 1;
    if count < 6 || count > 128 {
        return None;
    }
    let mut pos: i32 = 0;
    let mut low: i32 = 0;
    let mut high: i32 = 0;
    let mut offsets = [0i32; 8];
    let mut ncells = 0usize;
    let mut depth = 0usize;
    let mut stack = [0i32; 128];
    let mut h: u64 = 0xcbf29ce484222325;
    for j in open..=close {
        let op = &ops[j];
        if op.kind == RAW_OUT || op.kind == RAW_IN {
            return None;
        }
        match op.kind {
            RAW_MOVE => {
                pos = pos.checked_add(op.val)?;
                if pos < low {
                    low = pos;
                }
                if pos > high {
                    high = pos;
                }
                h = fnv_u64(fnv_u64(h, op.kind as u64), op.val as u64);
                continue;
            }
            RAW_JZ => {
                if depth >= 128 {
                    return None;
                }
                stack[depth] = pos;
                depth += 1;
                h = fnv_u64(h, op.kind as u64);
            }
            RAW_JNZ => {
                if depth == 0 {
                    return None;
                }
                depth -= 1;
                if stack[depth] != pos {
                    return None;
                }
                h = fnv_u64(h, op.kind as u64);
            }
            RAW_ADD => {
                h = fnv_u64(fnv_u64(h, op.kind as u64), op.val as u64);
            }
            _ => {}
        }
        let mut k = 0usize;
        while k < ncells && offsets[k] != pos {
            k += 1;
        }
        if k == ncells {
            if ncells == 8 {
                return None;
            }
            offsets[ncells] = pos;
            ncells += 1;
        }
    }
    if depth != 0 || pos != 0 || ncells == 0 {
        return None;
    }
    h = fnv_u64(fnv_u64(h, ncells as u64), low as u64);
    h = fnv_u64(h, high as u64);
    for i in 0..ncells {
        h = fnv_u64(h, offsets[i] as u64);
    }
    if let Some(list) = sides.cache_map.get(&h) {
        for &idx in list {
            let info = &sides.cache[idx as usize];
            if info.count as usize != ncells || info.sig.len() != count || info.low != low || info.high != high {
                continue;
            }
            let mut ok = true;
            for k in 0..ncells {
                if info.offsets[k] != offsets[k] {
                    ok = false;
                    break;
                }
            }
            if !ok {
                continue;
            }
            for (k, j) in (open..=close).enumerate() {
                let op = &ops[j];
                let sv = if op.kind == RAW_ADD || op.kind == RAW_MOVE { op.val } else { 0 };
                if info.sig[k] != (op.kind, sv) {
                    ok = false;
                    break;
                }
            }
            if ok {
                return Some(idx as u16);
            }
        }
    }
    if sides.cache.len() >= (u16::MAX as usize >> 1) {
        return None;
    }
    let mut sig = Vec::with_capacity(count);
    for j in open..=close {
        let op = &ops[j];
        let sv = if op.kind == RAW_ADD || op.kind == RAW_MOVE { op.val } else { 0 };
        sig.push((op.kind, sv));
    }
    let info = CacheInfo {
        offsets,
        count: ncells as u8,
        low,
        high,
        sig,
    };
    let idx = sides.cache.len() as u32;
    sides.cache.push(info);
    sides.cache_map.entry(h).or_default().push(idx);
    Some(idx as u16)
}

fn classify_loops(ops: &mut [RawOp], sides: &mut Sides, _max_steps: u64, protected: &[bool]) {
    // Classify in closing order so nested inner loops are known.
    let mut close_list: Vec<(usize, usize)> = Vec::new();
    for i in 0..ops.len() {
        if ops[i].kind == RAW_JNZ {
            let open = (ops[i].val as usize).saturating_sub(1);
            if open < i && ops[open].kind == RAW_JZ {
                close_list.push((open, i));
            }
        }
    }
    for (open, close) in close_list {
        if protected.get(open).copied().unwrap_or(false) {
            continue;
        }
        let count = close - open + 1;
        // Clear / scan / if-clear fast patterns.
        if count == 3 && ops[open + 1].kind == RAW_ADD && ops[open + 1].val == -1 {
            ops[open].kind2 = LOOP_CLEAR;
            continue;
        }
        if count == 3 && ops[open + 1].kind == RAW_MOVE {
            ops[open].kind2 = LOOP_SCAN;
            continue;
        }
        if count == 10
            && ops[open + 1].kind == RAW_JZ
            && ops[open + 1].kind2 == LOOP_CLEAR
            && ops[open + 4].kind == RAW_MOVE
            && ops[open + 5].kind == RAW_JZ
            && ops[open + 5].kind2 == LOOP_CLEAR
            && ops[open + 8].kind == RAW_MOVE
            && ops[open + 8].val == -ops[open + 4].val
        {
            ops[open].kind2 = LOOP_IF_CLEAR;
            continue;
        }
        if let Some((idx, even)) = classify_linear(ops, open, close, sides) {
            ops[open].kind2 = if even { LOOP_EVEN } else { LOOP_LINEAR };
            ops[open].aux = (ops[open].aux & RAW_ALWAYS) | idx;
            continue;
        }
        if let Some(info) = decode_walk(ops, open, close) {
            if let Some(idx) = dedup_walk(sides, info) {
                ops[open].kind2 = LOOP_WALK;
                ops[open].aux = (ops[open].aux & RAW_ALWAYS) | idx;
                continue;
            }
        }
        if let Some(info) = decode_byte_loop(ops, open, close) {
            if let Some(idx) = dedup_byte(sides, info) {
                ops[open].kind2 = LOOP_BYTE;
                ops[open].aux = (ops[open].aux & RAW_ALWAYS) | idx;
                continue;
            }
        }
        if let Some(idx) = classify_cache(ops, open, close, sides) {
            ops[open].kind2 = LOOP_CACHE;
            ops[open].aux = (ops[open].aux & RAW_ALWAYS) | idx;
            continue;
        }
        ops[open].kind2 = LOOP_NORMAL;
    }
}

/// Emit optimized IR with pointer-offset folding.
fn emit_optimized(raw: &[RawOp], _sides: &Sides, bal: &[bool]) -> Vec<Op> {
    let n = raw.len();
    let mut out: Vec<Op> = Vec::with_capacity(n / 2 + 16);
    let mut raw_to_ir: Vec<u32> = vec![u32::MAX; n + 1];
    let mut fixups: Vec<(usize, usize)> = Vec::new(); // (ir index, raw target)
    let mut pending: i64 = 0;
    let mut pending_w: u32 = 0;
    let mut i = 0usize;
    while i < n {
        let op = raw[i];
        match op.kind {
            RAW_NOP => {
                if op.w > 0 {
                    raw_to_ir[i] = out.len() as u32;
                    pending_w = pending_w.saturating_add(op.w);
                } else {
                    raw_to_ir[i] = out.len() as u32;
                }
                i += 1;
            }
            RAW_MOVE => {
                raw_to_ir[i] = out.len() as u32;
                pending += op.val as i64;
                pending_w = pending_w.saturating_add(op.w);
                i += 1;
            }
            RAW_ADD => {
                let off = pending as i32;
                let w = op.w.saturating_add(pending_w);
                pending_w = 0;
                if let Some(last) = out.last_mut() {
                    if last.tag == OP_ADD && last.a == off && last.flags == 0 {
                        last.b = (last.b as u8).wrapping_add(op.val as u8) as i32;
                        last.w = last.w.saturating_add(w);
                        if last.b == 0 {
                            last.tag = OP_NOP;
                            last.a = 0;
                        }
                        raw_to_ir[i] = (out.len() - 1) as u32;
                        i += 1;
                        continue;
                    }
                }
                raw_to_ir[i] = out.len() as u32;
                out.push(Op::new(OP_ADD, off, op.val, w));
                i += 1;
            }
            RAW_OUT => {
                let off = pending as i32;
                let w = op.w.saturating_add(pending_w);
                pending_w = 0;
                raw_to_ir[i] = out.len() as u32;
                out.push(Op::new(OP_OUT, off, 0, w));
                i += 1;
            }
            RAW_IN => {
                let off = pending as i32;
                let w = op.w.saturating_add(pending_w);
                pending_w = 0;
                raw_to_ir[i] = out.len() as u32;
                out.push(Op::new(OP_IN, off, 0, w));
                i += 1;
            }
            RAW_JZ => {
                let exit = op.val as usize;
                raw_to_ir[i] = out.len() as u32;
                match op.kind2 {
                    LOOP_CLEAR => {
                        let off = pending as i32;
                        let w = op.w.saturating_add(pending_w);
                        pending_w = 0;
                        let iter_w = raw[i + 1].w.saturating_add(raw[exit - 1].w);
                        let mut o = Op::new(OP_CLEAR, off, 0, w);
                        o.aux = iter_w.min(u16::MAX as u32) as u16;
                        out.push(o);
                        i = exit;
                    }
                    LOOP_LINEAR | LOOP_EVEN => {
                        let off = pending as i32;
                        let w = op.w.saturating_add(pending_w);
                        pending_w = 0;
                        out.push(Op::new(OP_LINEAR, off, (op.aux & !RAW_ALWAYS) as i32, w));
                        i = exit;
                    }
                    LOOP_IF_CLEAR => {
                        let off = pending as i32;
                        let w = op.w.saturating_add(pending_w);
                        pending_w = 0;
                        let d = raw[i + 4].val;
                        out.push(Op {
                            tag: OP_IF_CLEAR,
                            flags: 0,
                            aux: 0,
                            a: off,
                            b: d,
                            w,
                        });
                        i = exit;
                    }
                    LOOP_BYTE => {
                        let off = pending as i32;
                        let w = op.w.saturating_add(pending_w);
                        pending_w = 0;
                        out.push(Op::new(OP_BYTE, off, (op.aux & !RAW_ALWAYS) as i32, w));
                        i = exit;
                    }
                    LOOP_SCAN => {
                        let mut first_ir = u32::MAX;
                        if pending != 0 || pending_w > 0 {
                            first_ir = out.len() as u32;
                            out.push(Op::new(OP_MOVE, pending as i32, 0, pending_w));
                            pending = 0;
                            pending_w = 0;
                        }
                        if first_ir == u32::MAX {
                            first_ir = out.len() as u32;
                        }
                        raw_to_ir[i] = first_ir;
                        let dir = raw[i + 1].val;
                        let w = op.w;
                        let iter_w = raw[i + 1].w.saturating_add(raw[exit - 1].w);
                        let mut o = Op::new(OP_SCAN, 0, dir, w);
                        o.aux = iter_w.min(u16::MAX as u32) as u16;
                        out.push(o);
                        i = exit;
                    }
                    LOOP_WALK => {
                        let mut first_ir = u32::MAX;
                        if pending != 0 || pending_w > 0 {
                            first_ir = out.len() as u32;
                            out.push(Op::new(OP_MOVE, pending as i32, 0, pending_w));
                            pending = 0;
                            pending_w = 0;
                        }
                        if first_ir == u32::MAX {
                            first_ir = out.len() as u32;
                        }
                        raw_to_ir[i] = first_ir;
                        let w = op.w;
                        out.push(Op::new(OP_WALK, 0, (op.aux & !RAW_ALWAYS) as i32, w));
                        i = exit;
                    }
                    LOOP_CACHE => {
                        let off = pending as i32;
                        let w = op.w.saturating_add(pending_w);
                        pending_w = 0;
                        let ir_idx = out.len();
                        raw_to_ir[i] = ir_idx as u32;
                        let mut o = Op::new(OP_CACHE_JZ, off, exit as i32, w);
                        o.aux = op.aux & !RAW_ALWAYS;
                        out.push(o);
                        fixups.push((ir_idx, exit));
                        i += 1;
                    }
                    _ => {
                        let balanced = bal[i];
                        let mut first_ir = u32::MAX;
                        if !balanced {
                            if pending != 0 || pending_w > 0 {
                                first_ir = out.len() as u32;
                                out.push(Op::new(OP_MOVE, pending as i32, 0, pending_w));
                                pending = 0;
                                pending_w = 0;
                            }
                        }
                        let off = pending as i32;
                        let w = op.w.saturating_add(pending_w);
                        pending_w = 0;
                        if first_ir == u32::MAX {
                            first_ir = out.len() as u32;
                        }
                        raw_to_ir[i] = first_ir;
                        if (op.aux & RAW_ALWAYS) != 0 {
                            out.push(Op::new(OP_NOP, 0, 0, w));
                        } else {
                            let ir_idx = out.len();
                            out.push(Op::new(OP_JZ, off, exit as i32, w));
                            fixups.push((ir_idx, exit));
                        }
                        i += 1;
                    }
                }
            }
            RAW_JNZ => {
                let open = (op.val as usize).saturating_sub(1);
                let balanced = bal[open];
                if raw[open].kind2 == LOOP_CACHE {
                    let off = pending as i32;
                    let w = op.w.saturating_add(pending_w);
                    pending_w = 0;
                    let ir_idx = out.len();
                    raw_to_ir[i] = ir_idx as u32;
                    let mut o = Op::new(OP_CACHE_JNZ, off, op.val, w);
                    o.aux = raw[open].aux & !RAW_ALWAYS;
                    out.push(o);
                    fixups.push((ir_idx, op.val as usize));
                    i += 1;
                    continue;
                }
                let mut first_ir = u32::MAX;
                if !balanced {
                    if pending != 0 || pending_w > 0 {
                        first_ir = out.len() as u32;
                        out.push(Op::new(OP_MOVE, pending as i32, 0, pending_w));
                        pending = 0;
                        pending_w = 0;
                    }
                }
                let off = pending as i32;
                let w = op.w.saturating_add(pending_w);
                pending_w = 0;
                let ir_idx = out.len();
                if first_ir == u32::MAX {
                    first_ir = ir_idx as u32;
                }
                raw_to_ir[i] = first_ir;
                out.push(Op::new(OP_JNZ, off, op.val, w));
                fixups.push((ir_idx, op.val as usize));
                if !balanced {
                    pending = 0;
                }
                i += 1;
            }
            _ => {
                raw_to_ir[i] = out.len() as u32;
                i += 1;
            }
        }
    }
    let end_ir = out.len() as u32;
    if pending != 0 || pending_w > 0 {
        out.push(Op::new(OP_MOVE, pending as i32, 0, pending_w));
    }
    raw_to_ir[n] = end_ir;
    for k in (0..n).rev() {
        if raw_to_ir[k] == u32::MAX {
            raw_to_ir[k] = raw_to_ir[k + 1];
        }
    }
    for (ir_idx, raw_target) in fixups {
        let tgt = if raw_target <= n {
            raw_to_ir[raw_target]
        } else {
            out.len() as u32
        };
        out[ir_idx].b = tgt as i32;
    }
    out
}
fn passthrough(raw: &[RawOp]) -> Vec<Op> {
    let mut out = Vec::with_capacity(raw.len());
    for op in raw {
        let tag = match op.kind {
            RAW_ADD => OP_ADD,
            RAW_MOVE => OP_MOVE,
            RAW_OUT => OP_OUT,
            RAW_IN => OP_IN,
            RAW_JZ => OP_JZ,
            RAW_JNZ => OP_JNZ,
            RAW_NOP => OP_NOP,
            _ => continue,
        };
        match op.kind {
            RAW_ADD => out.push(Op::new(OP_ADD, 0, op.val, op.w)),
            RAW_MOVE => out.push(Op::new(OP_MOVE, op.val, 0, op.w)),
            RAW_JZ | RAW_JNZ => out.push(Op::new(tag, 0, op.val, op.w)),
            _ => out.push(Op::new(tag, 0, op.val, op.w)),
        }
    }
    out
}


/// Classify raw loops for the trace/heatmap backend without altering ops.
pub fn classify_trace(ops: &mut [RawOp]) -> Vec<LinearInfo> {
    let mut sides = Sides::default();
    let protected = vec![false; ops.len()];
    classify_loops(ops, &mut sides, 0, &protected);
    sides.linear
}

pub fn build_program(
    mut raw: Vec<RawOp>,
    mut info: ParseInfo,
    optimize: bool,
    max_steps: u64,
    verbose: bool,
) -> Program {
    let t_all = std::time::Instant::now();
    let folded_ops = raw.len();
    info.n_ops = raw.len();
    if verbose {
        eprintln!("[bfr] optimize: start folded_ops={folded_ops} optimize={optimize}");
    }
    if !optimize {
        let ops = passthrough(&raw);
        if verbose {
            eprintln!(
                "[bfr] optimize: passthrough ops={} in {:.3}s",
                ops.len(),
                t_all.elapsed().as_secs_f64()
            );
        }
        return Program {
            ops,
            linear: Vec::new(),
            byte: Vec::new(),
            walk: Vec::new(),
            cache: Vec::new(),
            info,
            folded_ops,
        };
    }
    let mut sides = Sides::default();
    let mut t = std::time::Instant::now();
    lexical_pass(&mut raw);
    if verbose {
        eprintln!("[bfr] optimize: lexical raw_ops={} ({:.3}s)", raw.len(), t.elapsed().as_secs_f64());
    }
    t = std::time::Instant::now();
    dead_store_pass(&mut raw);
    if verbose {
        eprintln!("[bfr] optimize: dead_store raw_ops={} ({:.3}s)", raw.len(), t.elapsed().as_secs_f64());
    }
    t = std::time::Instant::now();
    const_prop_pass(&mut raw);
    if verbose {
        eprintln!("[bfr] optimize: const_prop raw_ops={} ({:.3}s)", raw.len(), t.elapsed().as_secs_f64());
    }
    t = std::time::Instant::now();
    let mut raw = compact_raw(raw);
    if verbose {
        eprintln!("[bfr] optimize: compact raw_ops={} ({:.3}s)", raw.len(), t.elapsed().as_secs_f64());
    }
    let protected = vec![false; raw.len()];
    t = std::time::Instant::now();
    classify_loops(&mut raw, &mut sides, max_steps, &protected);
    if verbose {
        eprintln!(
            "[bfr] optimize: classify linear={} byte={} walk={} cache={} ({:.3}s)",
            sides.linear.len(),
            sides.byte.len(),
            sides.walk.len(),
            sides.cache.len(),
            t.elapsed().as_secs_f64()
        );
    }
    t = std::time::Instant::now();
    let bal = compute_loop_balance(&raw);
    if verbose {
        eprintln!("[bfr] optimize: balance ({:.3}s)", t.elapsed().as_secs_f64());
    }
    t = std::time::Instant::now();
    let ops = emit_optimized(&raw, &sides, &bal);
    if verbose {
        eprintln!(
            "[bfr] optimize: emit optimized_ops={} ({:.3}s), total {:.3}s",
            ops.len(),
            t.elapsed().as_secs_f64(),
            t_all.elapsed().as_secs_f64()
        );
    }
    Program {
        ops,
        linear: sides.linear,
        byte: sides.byte,
        walk: sides.walk,
        cache: sides.cache,
        info,
        folded_ops,
    }
}
