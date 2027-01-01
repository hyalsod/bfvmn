//! Guarded reductions for arithmetic on a tape of fixed-stride rows.
//!
//! A marker in column zero delimits a run of rows. Other columns hold
//! digits and scratch cells. The matcher checks the optimized operations,
//! including nested branches, transfer footprints and command weights.
//! The helper checks the actual markers and available memory before any
//! write. A miss falls through to the normal native code at the opening
//! bracket, preserving tape growth, partial errors and nonbinary inputs.
//!
//! Native images store only the instruction index. Plans are reconstructed
//! from the same IR on first use, so cached code needs no absolute pointers.

use super::{JitCtx, Program};
use crate::op::*;
mod arithmetic;
use arithmetic::{Compare, Ripple};

// Allocate slots only for windows that use a reduction. The native image
// identifies a plan by PC, even when adjacent regions compile out of order.
type Page = [Option<Box<Plan>>; super::JIT_WINDOW_OPS];

#[derive(Default)]
pub(super) struct Plans(Vec<Option<Box<Page>>>);

impl Plans {
    fn get(&mut self, prog: &Program, pc: usize) -> Option<&Plan> {
        let window = pc / super::JIT_WINDOW_OPS;
        let index = pc % super::JIT_WINDOW_OPS;
        if !matches!(self.0.get(window), Some(Some(page)) if page[index].is_some()) {
            return self.install(prog, pc);
        }
        self.0[window].as_ref()?[index].as_deref()
    }

    #[cold]
    fn install(&mut self, prog: &Program, pc: usize) -> Option<&Plan> {
        let window = pc / super::JIT_WINDOW_OPS;
        if window >= self.0.len() {
            self.0.resize_with(window + 1, || None);
        }
        let page =
            self.0[window].get_or_insert_with(|| Box::new([const { None }; super::JIT_WINDOW_OPS]));
        let slot = &mut page[pc % super::JIT_WINDOW_OPS];
        *slot = Some(Box::new(recognize(prog, pc)?.1));
        slot.as_deref()
    }
}

enum Plan {
    Resize(Resize),
    Multiply(Multiply, Option<Carry>),
    Carry(Carry),
    Compare(Compare),
    Ripple(Ripple),
}

/// Absolute buffer indices, including the possibly recentered tape origin.
struct Effect {
    end: usize,
    low: usize,
    high: usize,
    steps: u64,
}

/// Return one to skip the original loop, zero to execute it unchanged.
pub(super) extern "C" fn execute(ctx: *mut JitCtx, pc: i32) -> i32 {
    // The native frame flushes its registers and owns the tape for this call.
    let ctx = unsafe { &mut *ctx };
    let tape = unsafe { &mut *ctx.tape };
    let Some(p) = tape.addr_to_index(ctx.a) else {
        return 0;
    };
    let plan = ctx.row_plans.get(unsafe { &*ctx.prog }, pc as usize);
    let result = match plan {
        Some(Plan::Resize(r)) => r.run(&mut tape.mem, p),
        Some(Plan::Multiply(m, carry)) => m.run(&mut tape.mem, p, carry.as_ref()),
        Some(Plan::Carry(c)) => c.run(&mut tape.mem, p),
        Some(Plan::Compare(c)) => c.run(&mut tape.mem, p),
        Some(Plan::Ripple(r)) => r.run(&mut tape.mem, p),
        None => None,
    };
    let Some(effect) = result else { return 0 };
    let base = tape.base_off as i64;
    ctx.a = effect.end as i64 - base;
    ctx.min_addr = ctx.min_addr.min(effect.low as i64 - base);
    ctx.max_addr = ctx.max_addr.max(effect.high as i64 - base);
    ctx.steps = ctx.steps.wrapping_add(effect.steps);
    ctx.dispatched = ctx.dispatched.wrapping_add(1);
    1
}

pub(super) fn match_len(prog: &Program, pc: usize) -> Option<usize> {
    if !matches!(prog.ops[pc].tag, OP_JZ | OP_NOP) {
        return None;
    }
    Some(recognize(prog, pc)?.0)
}

fn recognize(prog: &Program, pc: usize) -> Option<(usize, Plan)> {
    let open = prog.ops.get(pc)?;
    if prog.ops.get(pc + 1)?.tag == OP_LINEAR {
        return Some((57, Plan::Compare(Compare::recognize(prog, pc)?)));
    }
    // An increment sweep may have a statically nonzero first marker. In
    // that case the optimizer leaves the weight of '[' in a NOP.
    if open.tag == OP_NOP || open.b as usize == pc + 4 {
        return product(prog, pc);
    }
    let ops = prog.ops.get(pc..open.b as usize)?;
    let last = ops.len().checked_sub(1)?;
    if !brackets(ops, pc, 0, last, 0) {
        return None;
    }
    let plan = match ops.get(1)?.tag {
        OP_SCAN => Plan::Resize(Resize::recognize(ops)?),
        OP_ADD if ops.len() == 26 => Plan::Multiply(Multiply::recognize(prog, pc, ops)?, None),
        OP_CLEAR if ops.len() == 13 => Plan::Carry(Carry::recognize(prog, pc, ops)?),
        OP_CACHE_JZ if ops.len() == 20 => Plan::Ripple(Ripple::recognize(prog, pc, ops)?),
        _ => return None,
    };
    Some((ops.len(), plan))
}

/// Fuse a marker increment, rewind, multiply and carry sweep. Scratch
/// starts and finishes at zero and the same sentinel bounds all three.
fn product(prog: &Program, pc: usize) -> Option<(usize, Plan)> {
    let o = prog.ops.get(pc..pc + 47)?;
    let s = o[2].a;
    if !add(o[1], 1, 1)
        || !shift(o[2], s)
        || !(5..=256).contains(&s)
        || !outer_loop(o, pc, 3)
        || !shift(o[4], -s)
        || !scan(o[5], -s)
        || !shift(o[6], s)
        || !brackets(o, pc, 7, 32, 0)
        || !shift(o[33], -s)
        || !brackets(o, pc, 34, 46, 0)
        || o[35].tag != OP_CLEAR
    {
        return None;
    }
    let mut m = Multiply::recognize(prog, pc + 7, &o[7..33])?;
    let c = Carry::recognize(prog, pc + 34, &o[34..])?;
    if m.stride != s as usize || c.stride != m.stride || c.digit != m.dest {
        return None;
    }
    m.entry += u64::from(o[0].w) + weight(&o[4..7]) + u64::from(o[33].w) + c.entry;
    m.fixed += weight(&o[1..4]) + u64::from(o[5].aux) + c.fixed + c.clear;
    Some((o.len(), Plan::Multiply(m, Some(c))))
}

fn brackets(ops: &[Op], pc: usize, start: usize, end: usize, cell: i32) -> bool {
    let (a, b) = (ops[start], ops[end]);
    a.tag == OP_JZ
        && a.a == cell
        && a.b as usize == pc + end + 1
        && b.tag == OP_JNZ
        && b.a == cell
        && b.b as usize == pc + start + 1
}

/// A proven nonzero opening bracket retains its weight as a NOP. The
/// closing branch still identifies the exact start of the body.
pub(super) fn outer_loop(o: &[Op], pc: usize, end: usize) -> bool {
    brackets(o, pc, 0, end, 0)
        || o[0].tag == OP_NOP
            && o[end].tag == OP_JNZ
            && o[end].a == 0
            && o[end].b as usize == pc + 1
}

fn add(op: Op, cell: i32, delta: i32) -> bool {
    op.tag == OP_ADD && op.a == cell && op.b == delta
}

pub(super) fn shift(op: Op, stride: i32) -> bool {
    op.tag == OP_MOVE && op.a == stride
}

pub(super) fn scan(op: Op, stride: i32) -> bool {
    op.tag == OP_SCAN && op.a == 0 && op.b == stride
}

pub(super) fn weight(ops: &[Op]) -> u64 {
    ops.iter().map(|o| u64::from(o.w)).sum()
}

/// Match a decrement-to-zero transfer using row-relative target columns.
/// Reject extra pointer excursions even if their net effect is zero.
fn transfer(prog: &Program, op: Op, source: i32, targets: &[(i32, i32)]) -> Option<u64> {
    if op.tag != OP_LINEAR || op.a != source {
        return None;
    }
    let info = prog.linear.get(op.b as usize)?;
    if info.even || info.factor != 1 || info.targets.len() != targets.len() {
        return None;
    }
    let (mut low, mut high) = (0, 0);
    for &(dest, amount) in targets {
        let offset = dest - source;
        if !info.targets.contains(&(offset, amount)) {
            return None;
        }
        low = low.min(offset);
        high = high.max(offset);
    }
    (info.low == low && info.high == high).then_some(info.iter_weight)
}

/// A counter at the first marker appends cleared rows or removes unit
/// markers from the far end. Both scans return to the same left sentinel.
struct Resize {
    stride: usize,
    grow: bool,
    entry: u64,
    fixed: u64,
    forward: u64,
    backward: u64,
    clear: u64,
}

impl Resize {
    fn recognize(ops: &[Op]) -> Option<Self> {
        let s = ops[1].b;
        let n = ops.len();
        if !(1..=256).contains(&s)
            || n < 8
            || !scan(ops[1], s)
            || !scan(ops[n - 4], -s)
            || !add(ops[n - 3], s, -1)
            || !shift(ops[n - 2], s)
        {
            return None;
        }
        let grow = n == 8 + s as usize;
        let clear = if grow {
            let clears = &ops[3..n - 5];
            let cost = clears[0].aux;
            if !add(ops[2], 0, 1)
                || !shift(ops[n - 5], 0)
                || cost == 0
                || !clears
                    .iter()
                    .enumerate()
                    .all(|(i, op)| op.tag == OP_CLEAR && op.a == i as i32 + 1 && op.aux == cost)
            {
                return None;
            }
            u64::from(cost)
        } else if n == 8 && add(ops[2], -s, -1) && shift(ops[3], -2 * s) {
            0
        } else {
            return None;
        };
        Some(Self {
            stride: s as usize,
            grow,
            entry: ops[0].w.into(),
            fixed: weight(&ops[1..]),
            forward: ops[1].aux.into(),
            backward: ops[n - 4].aux.into(),
            clear,
        })
    }

    fn run(&self, tape: &mut [u8], p: usize) -> Option<Effect> {
        let s = self.stride;
        let low = p.checked_sub(s)?;
        let count = tape[p] as usize;
        if count == 0 || tape[low] != 0 {
            return None;
        }
        let mut rows = 1u64;
        let mut end = p + s;
        // Only the truncated suffix needs unit markers. Checking this
        // during the search avoids another pass over the suffix.
        let mut last_nonunit = p;
        while *tape.get(end)? != 0 {
            if !self.grow && tape[end] != 1 {
                last_nonunit = end;
            }
            end += s;
            rows += 1;
        }
        let n = count as u64;
        let triangle = n * (n - 1) / 2;
        let mut steps = self.entry + n * self.fixed;
        let high = if self.grow {
            let high = end + count * s;
            let cells = tape.get_mut(end..=high)?;
            // Each clear touches the next row's marker before it is set.
            // At most 255 rows of 256 bytes and one trailing marker.
            let cleared: u32 = cells.iter().map(|&x| u32::from(x)).sum();
            steps += self.clear * u64::from(cleared);
            let trips = rows * n + triangle;
            steps += trips * self.forward + (trips + n) * self.backward;
            cells.fill(0);
            for i in 0..count {
                cells[i * s] = 1;
            }
            high
        } else {
            if end - last_nonunit <= count * s {
                return None;
            }
            let removed = &mut tape[end - count * s..end];
            let trips = rows * n - triangle;
            steps += trips * self.forward + (trips - n) * self.backward;
            for i in 0..count {
                removed[i * s] = 0;
            }
            end
        };
        tape[p] = 0;
        Some(Effect {
            end: p,
            low,
            high,
            steps,
        })
    }
}

/// Sweep backwards, halving each byte and adding the quotient to the next
/// row. The scratch cell alternates between zero and one on successive trips.
struct Carry {
    stride: usize,
    digit: usize,
    entry: u64,
    fixed: u64,
    clear: u64,
    pair: u64,
    odd: u64,
}

impl Carry {
    fn recognize(prog: &Program, pc: usize, o: &[Op]) -> Option<Self> {
        let s = o[11].a.checked_neg()?;
        let d = o[3].a;
        if !(3..=256).contains(&s)
            || !(2..s).contains(&d)
            || o[1].a != 1
            || o[1].aux == 0
            || !add(o[2], 0, -1)
            || o[3].tag != OP_CACHE_JZ
            || o[3].b as usize != pc + 9
            || !add(o[4], d, -1)
            || !add(o[5], 0, 1)
            || o[8].tag != OP_CACHE_JNZ
            || o[8].a != d
            || o[8].b as usize != pc + 4
            || o[8].aux != o[3].aux
            || !add(o[10], 0, 1)
            || !shift(o[11], -s)
        {
            return None;
        }
        let shape = prog.cache.get(o[3].aux as usize)?;
        if shape.low != -s || shape.high != 0 {
            return None;
        }
        let carry = transfer(prog, o[6], 1, &[(0, -1), (d - s, 1)])?;
        let toggle = transfer(prog, o[7], 0, &[(1, 1)])?;
        let restore = transfer(prog, o[9], 1, &[(d, 1)])?;
        let inner = weight(&o[4..9]);
        Some(Self {
            stride: s as usize,
            digit: d as usize,
            entry: o[0].w.into(),
            fixed: weight(&o[1..4]) + weight(&o[9..]),
            clear: o[1].aux.into(),
            pair: 2 * inner + carry + toggle,
            odd: inner + toggle + restore,
        })
    }

    fn run(&self, tape: &mut [u8], p: usize) -> Option<Effect> {
        let (s, d) = (self.stride, self.digit);
        let mut end = p;
        while tape[end] == 1 {
            end = end.checked_sub(s)?;
        }
        if end == p || tape[end] != 0 || p + d >= tape.len() {
            return None;
        }
        let mut steps = self.entry;
        let mut i = p;
        let mut carry = 0;
        while i > end {
            let x = tape[i + d].wrapping_add(carry);
            carry = x >> 1;
            steps += self.fixed
                + u64::from(tape[i + 1]) * self.clear
                + u64::from(carry) * self.pair
                + u64::from(x & 1) * self.odd;
            tape[i + 1] = 0;
            tape[i + d] = x & 1;
            i -= s;
        }
        tape[end + d] = tape[end + d].wrapping_add(carry);
        Some(Effect {
            end,
            low: end,
            high: p + d,
            steps,
        })
    }
}

/// Binary schoolbook multiplication. Column 1 is a second marker, cleared
/// temporarily to stop the backward scans at the current multiplier digit.
/// A set digit adds the multiplicand to the accumulator over the remaining
/// rows. A reverse walk then shifts the multiplicand one row to the right.
struct Multiply {
    stride: usize,
    a: usize,
    b: usize,
    dest: usize,
    entry: u64,
    fixed: u64,
    travel: u64,
    slide: u64,
    active: u64,
    visit: u64,
    accumulate: u64,
}

impl Multiply {
    fn recognize(prog: &Program, pc: usize, o: &[Op]) -> Option<Self> {
        let s = o[13].a;
        let (a, b) = (o[2].a, o[10].a);
        if !(5..=256).contains(&s)
            || !(2..s).contains(&a)
            || !(2..s).contains(&b)
            || a == b
            || !add(o[1], 1, -1)
            || !shift(o[3], 1)
            || !brackets(o, pc, 4, 17, 0)
            || !add(o[5], 0, -1)
            || !add(o[6], a - 1, 1)
            || !shift(o[7], -1)
            || !brackets(o, pc, 8, 14, 0)
            || !add(o[9], 0, -1)
            || !add(o[12], 0, 1)
            || !shift(o[13], s)
            || !shift(o[15], 1 - s)
            || !scan(o[16], -s)
            || !shift(o[18], s)
            || !scan(o[19], s)
            || !shift(o[20], -s)
            || o[21].tag != OP_WALK
            || !add(o[23], 0, 1)
            || !shift(o[24], s - 1)
        {
            return None;
        }
        let &[(restore, 1), (dest, 1)] = prog.linear.get(o[11].b as usize)?.targets.as_slice()
        else {
            return None;
        };
        if restore != b || !(2..s).contains(&dest) || dest == a || dest == b {
            return None;
        }
        let load = transfer(prog, o[2], a, &[(1, 1)])?;
        let take = transfer(prog, o[10], b, &[(0, 1)])?;
        let copy = transfer(prog, o[11], 0, &[(b, 1), (dest, 1)])?;
        let slide = transfer(prog, o[22], b - 1, &[(b - 1 + s, 1)])?;
        let walk = prog.walk.get(o[21].b as usize)?;
        let effect = walk.effects[0];
        if walk.stride != -s
            || walk.count != 1
            || walk.low != -s
            || walk.high != b - 1 + s
            || effect.source != b - 1
            || effect.dest != walk.high
            || effect.transfer_steps != slide
            || slide == 0
        {
            return None;
        }
        Some(Self {
            stride: s as usize,
            a: a as usize,
            b: b as usize,
            dest: dest as usize,
            entry: o[0].w.into(),
            fixed: weight(&o[1..5]) + weight(&o[18..]),
            travel: u64::from(o[19].aux) + walk.base_steps,
            slide,
            active: load + weight(&o[5..9]) + weight(&o[9..18]),
            visit: weight(&o[9..15]) + u64::from(o[16].aux),
            accumulate: take + copy,
        })
    }

    fn run(&self, tape: &mut [u8], p: usize, normalize: Option<&Carry>) -> Option<Effect> {
        // A fixed-width buffer lets LLVM vectorize each shifted byte add.
        // With at most 32 binary digits, the product counts cannot wrap.
        const WIDTH: usize = 32;
        let low = if normalize.is_some() {
            let left = p.checked_sub(self.stride)?;
            if tape[left] != 0 {
                return None;
            }
            left
        } else {
            p
        };
        let markers = u16::from_le_bytes([1, u8::from(normalize.is_none())]);
        // Pad on the left. Each shifted input is a contiguous load, and
        // the sum stays in the same two vectors across all multiplier bits.
        let mut digits = [0u8; WIDTH * 2];
        let mut mask = 0u32;
        let mut n = 0;
        let mut sum = 0u64;
        let mut slides = 0u64;
        let mut invalid = 0;
        for (row, digit) in tape[p..]
            .chunks_exact(self.stride)
            .zip(&mut digits[WIDTH..])
        {
            // Check both marker columns at once. A mismatch must be
            // the pair of zero sentinels checked below.
            if u16::from_le_bytes([row[0], row[1]]) != markers {
                break;
            }
            invalid |= row[self.a] | row[self.b];
            mask = (mask << 1) | u32::from(row[self.a]);
            *digit = row[self.b];
            sum += u64::from(*digit);
            slides += sum;
            n += 1;
        }
        // With at least two rows the first walk spans the spill byte even
        // if the last digit is zero. A single row uses the scalar path.
        let end = p + n * self.stride;
        if n < 2 || invalid > 1 || end + self.b >= tape.len() || tape[end] | tape[end + 1] != 0 {
            return None;
        }
        let len = n as u64;
        let mut steps =
            self.entry + len * self.fixed + len * (len - 1) / 2 * self.travel + slides * self.slide;
        let mut product = [0u8; WIDTH];
        while mask != 0 {
            // Bit zero is the last multiplier row. Each earlier bit
            // visits one more row and shifts the input one byte less.
            let remaining = mask.trailing_zeros() as usize;
            mask &= mask - 1;
            steps += self.active + remaining as u64 * self.visit;
            let start = WIDTH + 1 - n + remaining;
            for (out, &digit) in product.iter_mut().zip(&digits[start..start + WIDTH]) {
                *out += digit;
            }
        }
        let mut adds = 0u64;
        let result = if let Some(c) = normalize {
            let mut pairs = 0u64;
            let mut ones = 0u64;
            let mut carry = 0u8;
            for (row, &x) in tape[p..end]
                .rchunks_exact_mut(self.stride)
                .zip(product[..n].iter().rev())
            {
                let y = row[self.dest].wrapping_add(x).wrapping_add(carry);
                carry = y >> 1;
                row[self.b] = 0;
                row[self.dest] = y & 1;
                adds += u64::from(x);
                pairs += u64::from(carry);
                ones += u64::from(y & 1);
            }
            tape[low + self.dest] = tape[low + self.dest].wrapping_add(carry);
            steps += pairs * c.pair + ones * c.odd;
            low
        } else {
            for (row, &x) in tape[p..end].chunks_exact_mut(self.stride).zip(&product) {
                row[self.b] = 0;
                row[self.dest] = row[self.dest].wrapping_add(x);
                adds += u64::from(x);
            }
            end
        };
        tape[end + self.b] = tape[end + self.b].wrapping_add(sum as u8);
        steps += adds * self.accumulate;
        Some(Effect {
            end: result,
            low,
            high: end + self.b,
            steps,
        })
    }
}
