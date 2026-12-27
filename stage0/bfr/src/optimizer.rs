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
    byte_map: FastMap<(u8, [i32; 5]), Vec<u16>>,
    walk_map: FastMap<u64, Vec<u32>>,
    // (shape index, opening bracket) references the immutable raw body.
    cache_map: FastMap<u64, Vec<(u16, usize)>>,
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

/// Fold adjacent moves during the store scan. Additions already combine
/// through the pending table even if the pointer leaves and comes back.
fn dead_store_pass(ops: &mut [RawOp]) {
    // A linear search is cheap in typical short blocks. Spill additional
    // cells to a map so long initializers do not take quadratic time.
    let mut pending: Vec<(i64, usize)> = Vec::with_capacity(16);
    let mut extra = FastMap::default();
    let mut p = 0i64;
    for i in 0..ops.len() {
        let op = ops[i];
        match op.kind {
            RAW_MOVE => {
                p += op.val as i64;
                if i > 0 && ops[i - 1].kind == RAW_MOVE {
                    let previous = ops[i - 1];
                    if let Some(delta) = previous.val.checked_add(op.val) {
                        ops[i - 1] = tombstone();
                        ops[i].val = delta;
                        ops[i].w = previous.w.saturating_add(op.w);
                        if delta == 0 {
                            ops[i].kind = RAW_NOP;
                        }
                    }
                }
            }
            RAW_ADD if op.val == 0 => ops[i].kind = RAW_NOP,
            RAW_ADD | RAW_IN | RAW_OUT => {
                let old = if let Some(pos) = pending.iter().position(|e| e.0 == p) {
                    Some(pending.swap_remove(pos).1)
                } else if !extra.is_empty() {
                    extra.remove(&p)
                } else {
                    None
                };
                if op.kind == RAW_OUT {
                    continue;
                }
                if let Some(idx) = old {
                    if op.kind == RAW_ADD {
                        ops[i].val = ops[idx].val.wrapping_add(op.val);
                    }
                    ops[i].w = op.w.saturating_add(ops[idx].w);
                    ops[idx] = tombstone();
                }
                if op.kind == RAW_ADD && ops[i].val != 0 {
                    if pending.len() < 16 {
                        pending.push((p, i));
                    } else {
                        extra.insert(p, i);
                    }
                }
            }
            RAW_JZ | RAW_JNZ => {
                pending.clear();
                extra.clear();
            }
            _ => {}
        }
    }
}

/// Propagate known cells and compact the stream in place. Only bracket pairs
/// reference other raw ops, so rebuilding links takes one stack slot per level.
fn compact_raw(mut ops: Vec<RawOp>) -> Vec<RawOp> {
    // Both skipping a loop and falling through its closing bracket leave
    // zero at the *current* pointer, even for a scan. Track offsets relative
    // to that exit cell until the next branch invalidates the fact.
    let mut known: Option<u8> = None;
    let mut offset = 0i64;
    let mut opens = Vec::new();
    let mut w = 0;
    let mut carry_w = 0u32;
    let mut i = 0;
    while i < ops.len() {
        let mut op = ops[i];
        i += 1;
        op.w = op.w.saturating_add(carry_w);
        carry_w = 0;
        if op.kind == RAW_NOP || (op.kind == RAW_ADD && op.val == 0) {
            carry_w = op.w;
            continue;
        }
        match op.kind {
            RAW_MOVE => offset += op.val as i64,
            RAW_ADD if offset == 0 => {
                known = known.map(|value| value.wrapping_add(op.val as u8));
            }
            RAW_IN if offset == 0 => known = None,
            RAW_JZ => {
                if offset == 0 && known == Some(0) {
                    // Only the opening bracket contributes to a skipped loop.
                    carry_w = op.w;
                    i = op.val as usize;
                    continue;
                }
                if offset == 0 && known.is_some() {
                    op.aux |= RAW_ALWAYS;
                }
                // A single-operation loop cannot have a pending store
                // across either bracket. Relocate its links directly.
                if op.val as usize == i + 2 && ops[i].kind == RAW_ADD && ops[i].val == -1 {
                    op.val = (w + 3) as i32;
                    ops[w] = op;
                    ops[w + 1] = ops[i];
                    ops[w + 2] = RawOp { val: (w + 1) as i32, ..ops[i + 1] };
                    known = Some(0);
                    offset = 0;
                    i += 2;
                    w += 3;
                    continue;
                }
                known = None;
                opens.push(w);
            }
            RAW_JNZ => {
                known = Some(0);
                offset = 0;
                let open = opens.pop().unwrap();
                ops[open].val = (w + 1) as i32;
                op.val = (open + 1) as i32;
            }
            _ => {}
        }
        ops[w] = op;
        w += 1;
    }
    if carry_w != 0 {
        ops[w] = RawOp { w: carry_w, ..tombstone() };
        w += 1;
    }
    ops.truncate(w);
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

/// Relocate bracket destinations so fallback bodies can be shared across sites.
fn relative_op(op: &RawOp, open: usize) -> (u8, i32, u32) {
    let value = match op.kind {
        RAW_JZ | RAW_JNZ => op.val - open as i32,
        _ => op.val,
    };
    (op.kind, value, op.w)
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
    if pos == 0 || count == 0 {
        return None;
    }
    let body = ops[open..=close].iter().map(|op| relative_op(op, open)).collect();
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

fn decode_byte_loop(ops: &[RawOp], open: usize, close: usize, sides: &mut Sides) -> Option<u16> {
    const DEC: i32 = -1;
    const INC: i32 = 1;
    const fn tok(op: u8, cell: u8, delta: i32) -> ByteToken {
        ByteToken { op, cell, delta }
    }
    const fn open_b(cell: u8) -> ByteToken {
        tok(RAW_JZ, cell, 0)
    }
    const fn close_b(cell: u8) -> ByteToken {
        tok(RAW_JNZ, cell, 0)
    }
    // ZERO(i) expands to OPEN(i), DEC(i), CLOSE(i)
    const HALF: &[ByteToken] = &[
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
    const COMPARE: &[ByteToken] = &[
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
    const COMPARE_INVERSE: &[ByteToken] = &[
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
    let (kind, cells) =
        if let Some(cells) = match_byte_loop(ops, open, close, HALF) {
            if cells[1] != 1 || cells[2] != 2 {
                return None;
            }
            (BYTE_LOOP_HALF, cells)
        } else {
            let (kind, cells) = if let Some(c) = match_byte_loop(ops, open, close, COMPARE) {
                (BYTE_LOOP_LT, c)
            } else if let Some(c) = match_byte_loop(ops, open, close, COMPARE_INVERSE) {
                (BYTE_LOOP_GE, c)
            } else {
                return None;
            };
            if cells[1] != cells[3] + 1 || cells[2] != cells[3] + 2 {
                return None;
            }
            (kind, cells)
        };
    // The same scratch layout occurs at thousands of sites. Compare the
    // weighted body before simulating it or allocating a fallback copy.
    // The caller charges the entry bracket separately and resumes at pc 1.
    let key = (kind, cells);
    if let Some(indices) = sides.byte_map.get(&key) {
        for &idx in indices {
            let body = &sides.byte[idx as usize].body;
            if body.len() == count && ops[open + 1..=close].iter()
                .map(|op| relative_op(op, open)).eq(body[1..].iter().copied())
            {
                return Some(idx);
            }
        }
    }
    if sides.byte.len() >= (u16::MAX as usize >> 1) {
        return None;
    }
    let (x, y) = if kind == BYTE_LOOP_HALF { (2, 0) } else { (1, 1) };
    let pair = byte_loop_cost(ops, open, close, cells[3], x, y);
    let tail = byte_loop_cost(ops, open, close, cells[3], 1, 0);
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
    let body = ops[open..=close].iter().map(|op| relative_op(op, open)).collect();
    let idx = sides.byte.len() as u16;
    sides.byte.push(ByteLoopInfo {
        kind,
        pair_cost: (pair - entry) as u16,
        tail_cost: (tail - entry) as u16,
        flag: cells[1] as i8,
        join: cells[2] as i8,
        operand: cells[3] as i8,
        result: cells[4] as i8,
        // On the tail path the join test runs at flag, one cell left
        // of join. Both cells are already part of the matched footprint.
        low: lo,
        high: hi,
        body,
    });
    sides.byte_map.entry(key).or_default().push(idx);
    Some(idx)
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


/// Normalize absolute jump destinations. The bracket sequence determines
/// their relative targets. Weights distinguish otherwise identical bodies.
fn cache_token(op: &RawOp) -> (u8, i32, u32) {
    let value = if matches!(op.kind, RAW_JZ | RAW_JNZ) { 0 } else { op.val };
    (op.kind, value, op.w)
}

/// Called only for loops whose body and every child have zero displacement.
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
    // A hit skips the body including ']', but the caller charges '[' at
    // the current site. Keep the signature only while the raw ops are live.
    let body = &ops[open + 1..=close];
    let mut h = count as u64;
    for op in body {
        if matches!(op.kind, RAW_OUT | RAW_IN) {
            return None;
        }
        let (kind, value, weight) = cache_token(op);
        h = fnv_u64(h, kind as u64);
        h = fnv_u64(h, ((value as u64) << 32) | weight as u64);
    }
    if let Some(list) = sides.cache_map.get(&h) {
        for &(idx, start) in list {
            let previous = &ops[start + 1..ops[start].val as usize];
            if body.iter().map(cache_token).eq(previous.iter().map(cache_token)) {
                return Some(idx);
            }
        }
    }
    if sides.cache.len() >= (u16::MAX as usize >> 1) {
        return None;
    }
    let mut pos: i32 = 0;
    let mut low: i32 = 0;
    let mut high: i32 = 0;
    let mut offsets = [0i32; 8];
    let mut ncells = 0usize;
    for op in &ops[open..=close] {
        if op.kind == RAW_MOVE {
            pos = pos.checked_add(op.val)?;
            low = low.min(pos);
            high = high.max(pos);
            continue;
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
    let info = CacheInfo {
        offsets,
        count: ncells as u8,
        low,
        high,
    };
    let idx = sides.cache.len() as u16;
    sides.cache.push(info);
    sides.cache_map.entry(h).or_default().push((idx, open));
    Some(idx)
}

// Only closing brackets use this flag. The opening bracket's aux field
// holds the side-table index and RAW_ALWAYS.
const BALANCED: u16 = 1;

fn classify_loops(ops: &mut [RawOp], sides: &mut Sides) {
    // A loop returns to its starting cell only if every child does too.
    // None marks an enclosing loop with an unknown displacement. Each new
    // child can still be classified independently of that displacement.
    let mut starts = Vec::new();
    let mut pos = 0i64;
    let mut last_close = 0;
    for close in 0..ops.len() {
        match ops[close].kind {
            RAW_MOVE => {
                pos += ops[close].val as i64;
                continue;
            }
            RAW_JZ => {
                starts.push(Some(pos));
                continue;
            }
            RAW_JNZ => {}
            _ => continue,
        }
        let balanced = starts.pop().unwrap() == Some(pos);
        if balanced {
            ops[close].aux = BALANCED;
        } else if let Some(parent) = starts.last_mut() {
            *parent = None;
        }
        let open = ops[close].val as usize - 1;
        let nested = last_close > open;
        last_close = close;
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
        if count == 10 {
            // Both [[-]>[-]<] and [>[-]<[-]] clear the source and a
            // second cell iff the source is nonzero. Only use the fixed
            // cost formula for unweighted clears and direct moves.
            let (first, second, outward, back) = if ops[open + 1].kind == RAW_MOVE {
                (2, 6, 1, 5)
            } else {
                (1, 5, 4, 8)
            };
            let body = &ops[open..=close];
            if body[first].kind2 == LOOP_CLEAR && body[second].kind2 == LOOP_CLEAR
                && body[outward].kind == RAW_MOVE && body[back].kind == RAW_MOVE
                && body[outward].val != 0 && body[back].val.checked_neg() == Some(body[outward].val)
                && body[1..].iter().all(|op| op.w == if op.kind == RAW_MOVE { op.val.unsigned_abs() } else { 1 })
            {
                ops[open].kind2 = LOOP_IF_CLEAR;
                ops[open].aux = outward as u16;
                continue;
            }
        }
        if balanced && !nested {
            if let Some((idx, even)) = classify_linear(ops, open, close, sides) {
                ops[open].kind2 = if even { LOOP_EVEN } else { LOOP_LINEAR };
                ops[open].aux = (ops[open].aux & RAW_ALWAYS) | idx;
                continue;
            }
        }
        // Indexed stores rewind by decrementing a marker and stepping to
        // the preceding slot. There is no nested value transfer on that path.
        let marker_walk = count == 4 && ops[open + 1].kind == RAW_ADD
            && ops[open + 2].kind == RAW_MOVE;
        if !balanced && (nested || marker_walk) {
            let walk = decode_walk(ops, open, close);
            if let Some(idx) = walk.and_then(|info| dedup_walk(sides, info)) {
                ops[open].kind2 = LOOP_WALK;
                ops[open].aux = (ops[open].aux & RAW_ALWAYS) | idx;
                continue;
            }
        }
        if nested {
            if let Some(idx) = decode_byte_loop(ops, open, close, sides) {
                ops[open].kind2 = LOOP_BYTE;
                ops[open].aux = (ops[open].aux & RAW_ALWAYS) | idx;
                continue;
            }
        }
        if balanced {
            if let Some(idx) = classify_cache(ops, open, close, sides) {
                ops[open].kind2 = LOOP_CACHE;
                ops[open].aux = (ops[open].aux & RAW_ALWAYS) | idx;
                continue;
            }
        }
        ops[open].kind2 = LOOP_NORMAL;
    }
}

/// Emit optimized IR with pointer-offset folding.
fn emit_optimized(raw: &[RawOp]) -> Vec<Op> {
    let n = raw.len();
    let mut out: Vec<Op> = Vec::with_capacity(n / 2 + 16);
    // Only loops that survive classification need branches. Pair them at
    // emission time, after flushing any move required by an unbalanced loop.
    let mut opens = Vec::new();
    let mut pending: i64 = 0;
    let mut pending_w: u32 = 0;
    let mut i = 0usize;
    while i < n {
        let op = raw[i];
        match op.kind {
            RAW_NOP => {
                pending_w = pending_w.saturating_add(op.w);
                i += 1;
            }
            RAW_MOVE => {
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
                        i += 1;
                        continue;
                    }
                }
                out.push(Op::new(OP_ADD, off, op.val, w));
                i += 1;
            }
            RAW_OUT => {
                let off = pending as i32;
                let w = op.w.saturating_add(pending_w);
                pending_w = 0;
                out.push(Op::new(OP_OUT, off, 0, w));
                i += 1;
            }
            RAW_IN => {
                let off = pending as i32;
                let w = op.w.saturating_add(pending_w);
                pending_w = 0;
                out.push(Op::new(OP_IN, off, 0, w));
                i += 1;
            }
            RAW_JZ => {
                let exit = op.val as usize;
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
                        let d = raw[i + op.aux as usize].val;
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
                        if pending != 0 || pending_w > 0 {
                            out.push(Op::new(OP_MOVE, pending as i32, 0, pending_w));
                            pending = 0;
                            pending_w = 0;
                        }
                        let dir = raw[i + 1].val;
                        let w = op.w;
                        let iter_w = raw[i + 1].w.saturating_add(raw[exit - 1].w);
                        let mut o = Op::new(OP_SCAN, 0, dir, w);
                        o.aux = iter_w.min(u16::MAX as u32) as u16;
                        out.push(o);
                        i = exit;
                    }
                    LOOP_WALK => {
                        if pending != 0 || pending_w > 0 {
                            out.push(Op::new(OP_MOVE, pending as i32, 0, pending_w));
                            pending = 0;
                            pending_w = 0;
                        }
                        let w = op.w;
                        out.push(Op::new(OP_WALK, 0, (op.aux & !RAW_ALWAYS) as i32, w));
                        i = exit;
                    }
                    _ => {
                        if raw[exit - 1].aux != BALANCED && (pending != 0 || pending_w > 0) {
                            out.push(Op::new(OP_MOVE, pending as i32, 0, pending_w));
                            pending = 0;
                            pending_w = 0;
                        }
                        let off = pending as i32;
                        let w = op.w.saturating_add(pending_w);
                        pending_w = 0;
                        opens.push(out.len());
                        if op.kind2 == LOOP_CACHE {
                            let mut branch = Op::new(OP_CACHE_JZ, off, 0, w);
                            branch.aux = op.aux & !RAW_ALWAYS;
                            out.push(branch);
                        } else if op.aux & RAW_ALWAYS != 0 {
                            out.push(Op::new(OP_NOP, 0, 0, w));
                        } else {
                            out.push(Op::new(OP_JZ, off, 0, w));
                        }
                        i += 1;
                    }
                }
            }
            RAW_JNZ => {
                let open = opens.pop().unwrap();
                if op.aux != BALANCED && (pending != 0 || pending_w > 0) {
                    out.push(Op::new(OP_MOVE, pending as i32, 0, pending_w));
                    pending = 0;
                    pending_w = 0;
                }
                let w = op.w.saturating_add(pending_w);
                pending_w = 0;
                let mut branch = Op::new(OP_JNZ, pending as i32, (open + 1) as i32, w);
                if out[open].tag == OP_CACHE_JZ {
                    branch.tag = OP_CACHE_JNZ;
                    branch.aux = out[open].aux;
                }
                out.push(branch);
                if out[open].tag != OP_NOP {
                    out[open].b = out.len() as i32;
                }
                i += 1;
            }
            _ => unreachable!(),
        }
    }
    if pending != 0 || pending_w > 0 {
        out.push(Op::new(OP_MOVE, pending as i32, 0, pending_w));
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
    classify_loops(ops, &mut sides);
    sides.linear
}

pub fn build_program(
    mut raw: Vec<RawOp>,
    mut info: ParseInfo,
    optimize: bool,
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
    dead_store_pass(&mut raw);
    if verbose {
        eprintln!("[bfr] optimize: dead_store raw_ops={} ({:.3}s)", raw.len(), t.elapsed().as_secs_f64());
    }
    t = std::time::Instant::now();
    let mut raw = compact_raw(raw);
    if verbose {
        eprintln!("[bfr] optimize: compact raw_ops={} ({:.3}s)", raw.len(), t.elapsed().as_secs_f64());
    }
    t = std::time::Instant::now();
    classify_loops(&mut raw, &mut sides);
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
    let ops = emit_optimized(&raw);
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
