//! Reductions for two arithmetic sweeps over marker-delimited rows.
//!
//! A comparison visits equal binary digits until the first disagreement.
//! It then records the result to the left and skips straight to the end.
//! A ripple adder consumes two columns and an incoming carry in reverse
//! order. It works on wrapping bytes, including nonbinary operands.
//!
//! The pointer starts at a marker and returns to the left sentinel. Each
//! plan accounts for the original branches and data-dependent transfers.
//! All guards run before the first change to the tape.

use super::*;

/// One half of a comparison tests x == 0, then y != 0. A mismatch
/// temporarily clears the marker so that a round trip to the left
/// sentinel and back stops on the current row.
struct Test {
    x: usize,
    flag: usize,
    set: u64,
    zero: u64,
    mismatch: u64,
    trip: u64,
    clear: u64,
}

impl Test {
    fn recognize(prog: &Program, pc: usize, o: &[Op], s: i32, second: bool) -> Option<Self> {
        let (x, y, flag) = (o[0].a, o[6].a, o[13].a);
        let extra = usize::from(second);
        if !(2..s).contains(&x)
            || !(2..s).contains(&y)
            || x == y
            || !(1..s).contains(&flag)
            || !add(o[1], x, 1)
            || !shift(o[2], 0)
            || !brackets(o, pc, 3, 20 + extra, 0)
            || !add(o[4], 0, -1)
            || !add(o[5], x, -1)
            || !shift(o[7], 0)
            || !brackets(o, pc, 8, 19 + extra, 0)
            || !add(o[9], 0, -1)
            || !add(o[10], y, 1)
            || !shift(o[11], -s)
            || !scan(o[12], -s)
            || o[13].tag != OP_CLEAR
            || o[13].aux == 0
            || !add(o[14], flag, 1)
            || !shift(o[15], s)
            || !scan(o[16], s)
            || second && (o[17].tag != OP_CLEAR || o[17].a != 1)
            || !add(o[17 + extra], 1, 1)
            || !shift(o[18 + extra], 0)
            || !add(o[21 + extra], 0, 1)
        {
            return None;
        }
        Some(Self {
            x: x as usize,
            flag: flag as usize,
            set: transfer(prog, o[0], x, &[(0, -1)])?,
            zero: weight(&o[4..9]) + u64::from(o[20 + extra].w),
            mismatch: transfer(prog, o[6], y, &[(0, 1)])? + weight(&o[9..20 + extra]),
            trip: u64::from(o[12].aux) + u64::from(o[16].aux),
            clear: o[13].aux.into(),
        })
    }
}

pub(super) struct Compare {
    stride: usize,
    tests: [Test; 2],
    entry: u64,
    fixed: u64,
    skip: u64,
    forward: u64,
    rewind: u64,
}

impl Compare {
    pub(super) fn recognize(prog: &Program, pc: usize) -> Option<Self> {
        let o = prog.ops.get(pc..pc + 57)?;
        let s = o[50].b;
        if !(4..=256).contains(&s)
            || !outer_loop(o, pc, 54)
            || o[7].a != o[23].a
            || o[29].a != o[1].a
            || !shift(o[46], 1)
            || !brackets(o, pc, 47, 52, 0)
            || !add(o[48], 0, -1)
            || !shift(o[49], -1)
            || !scan(o[50], s)
            || !shift(o[51], 1 - s)
            || !shift(o[53], s - 1)
            || !shift(o[55], -s)
            || !scan(o[56], -s)
        {
            return None;
        }
        let tests = [
            Test::recognize(prog, pc + 1, &o[1..23], s, false)?,
            Test::recognize(prog, pc + 23, &o[23..46], s, true)?,
        ];
        Some(Self {
            stride: s as usize,
            tests,
            entry: u64::from(o[0].w) + weight(&o[55..]),
            fixed: weight(&o[1..5]) + weight(&o[22..27]) + weight(&o[45..48]) + weight(&o[53..55]),
            skip: weight(&o[48..53]),
            forward: o[50].aux.into(),
            rewind: o[56].aux.into(),
        })
    }

    pub(super) fn run(&self, t: &mut [u8], p: usize) -> Option<Effect> {
        let s = self.stride;
        let low = p.checked_sub(s)?;
        if t[low] != 0 || t[p] == 0 {
            return None;
        }
        let [a, b] = &self.tests;
        let mut i = p;
        let mut equal = 0;
        let mut steps = self.entry;
        while *t.get(i)? != 0 {
            let row = t.get(i..i + s)?;
            let (x, y) = (row[a.x], row[b.x]);
            if row[0] != 1 || row[1] != 0 || x | y > 1 {
                return None;
            }
            steps += self.fixed + self.rewind;
            if x != y {
                let test = &self.tests[x as usize];
                let flag = low + test.flag;
                let other = &self.tests[y as usize];
                steps += test.zero
                    + other.set
                    + test.mismatch
                    + self.skip
                    + test.clear * u64::from(t[flag])
                    + test.trip * equal;
                // The last scratch cell is tested once more on arrival.
                let mut end = i + s;
                steps += self.forward;
                while *t.get(end)? != 0 {
                    steps += self.forward + self.rewind;
                    end += s;
                }
                if t[end - s + 1] != 0 {
                    return None;
                }
                t[flag] = 1;
                i = end;
                break;
            }
            steps += if x == 0 {
                a.zero + b.zero
            } else {
                a.set + b.set
            };
            equal += 1;
            i += s;
        }
        Some(Effect {
            end: low,
            low,
            high: i,
            steps,
        })
    }
}

/// The three nested counters must consume exactly the incoming carry,
/// the first addend and the second addend. Cache probes cannot touch
/// cells outside the span from the previous carry to the last column.
pub(super) struct Ripple {
    stride: usize,
    a: usize,
    b: usize,
    dest: usize,
    entry: u64,
    fixed: u64,
    incoming: u64,
    first: [u64; 2],
    second: [u64; 2],
}

impl Ripple {
    pub(super) fn recognize(prog: &Program, pc: usize, o: &[Op]) -> Option<Self> {
        let s = o[18].a.checked_neg()?;
        let (a, b, d) = (o[4].a, o[8].a, o[3].a);
        if !(5..=256).contains(&s)
            || ![a, b, d].iter().all(|v| (2..s).contains(v))
            || a == b
            || a == d
            || b == d
            || !shift(o[18], -s)
            || !add(o[2], 1, -1)
            || !add(o[3], d, 1)
            || !add(o[5], a, -1)
            || !add(o[6], d, -1)
            || !add(o[7], 1 - s, 1)
            || !add(o[13], a, -1)
            || !add(o[14], d, 1)
        {
            return None;
        }
        for (start, end, cell) in [(1, 11, 1), (4, 9, a), (12, 16, a)] {
            let (open, close) = (o[start], o[end]);
            let shape = prog.cache.get(open.aux as usize)?;
            if open.tag != OP_CACHE_JZ
                || open.a != cell
                || open.b as usize != pc + end + 1
                || close.tag != OP_CACHE_JNZ
                || close.a != cell
                || close.b as usize != pc + start + 1
                || open.aux != close.aux
                || shape.low < 1 - s - cell
                || shape.high > a.max(b).max(d) - cell
            {
                return None;
            }
        }
        let plain = transfer(prog, o[8], b, &[(d, 1)])?;
        let split = transfer(prog, o[10], b, &[(d, -1), (1 - s, 1)])?;
        if transfer(prog, o[15], b, &[(d, -1), (1 - s, 1)])? != split
            || transfer(prog, o[17], b, &[(d, 1)])? != plain
        {
            return None;
        }
        Some(Self {
            stride: s as usize,
            a: a as usize,
            b: b as usize,
            dest: d as usize,
            entry: o[0].w.into(),
            fixed: u64::from(o[1].w) + u64::from(o[12].w) + weight(&o[17..]),
            incoming: weight(&o[2..5]) + weight(&o[10..12]),
            first: [weight(&o[13..17]), weight(&o[5..10])],
            second: [plain, split],
        })
    }

    pub(super) fn run(&self, t: &mut [u8], p: usize) -> Option<Effect> {
        let (s, a, b, d) = (self.stride, self.a, self.b, self.dest);
        let mut end = p;
        while t[end] != 0 {
            end = end.checked_sub(s)?;
        }
        if end == p || p + s > t.len() {
            return None;
        }
        let mut high = p + a.max(b);
        if t[p + 1] | t[p + a] | t[p + b] != 0 {
            high = high.max(p + d);
        }
        let mut steps = self.entry;
        let mut carry = 0;
        // The marker scan proves the slice consists of whole rows.
        // Keep the carry in a register until the left sentinel.
        for row in t[end + s..p + s].rchunks_exact_mut(s) {
            let c = row[1].wrapping_add(carry);
            let x = row[a];
            let y = row[b];
            // With an incoming carry, x is consumed by the nested loop.
            // Exactly one nonempty counter routes y to the previous row.
            let nested = c != 0;
            let split = nested ^ (x != 0);
            carry = (if nested { x } else { 0u8 }).wrapping_add(if split { y } else { 0 });
            row[d] = row[d]
                .wrapping_add(c)
                .wrapping_add(x)
                .wrapping_add(y)
                .wrapping_sub(carry.wrapping_mul(2));
            steps += self.fixed
                + u64::from(c) * self.incoming
                + u64::from(x) * self.first[nested as usize]
                + u64::from(y) * self.second[split as usize];
            row[1] = 0;
            row[a] = 0;
            row[b] = 0;
        }
        t[end + 1] = t[end + 1].wrapping_add(carry);
        Some(Effect {
            end,
            low: end,
            high,
            steps,
        })
    }
}
