//! Recognize complete sequences of BF byte-channel operations.
//!
//! Only aligned words at slot offset zero are observable. Ordinary BF
//! commands may touch their four bytes but never private scratch or WALK.
//! Each recognition consumes an exact command sequence, including every
//! pointer displacement inside it. Both ends of any remaining loop must
//! test the same address. Reject the entire plan before doing any I/O
//! if a command cannot be accounted for. No hints from the input file,
//! external symbol tables or guest-specific conventions are used.
//!
//! We keep one u32 per 64-byte slot. A WALK reaches the last byte of its
//! target slot, returns to its origin and leaves its trail empty. This
//! permits direct indexing while retaining the byte limit on the tape.
//! Observable scratch, partial steps and traces require the normal engine.

#[cfg(target_arch = "x86_64")]
mod native;

use crate::cli::Config;
use crate::io::{InBuf, OutBuf};
use crate::op::*;
use crate::stats::{RunStats, StopReason};
use crate::syscall::LinuxIo;
use std::time::Instant;

const SLOT: i64 = 64;

#[derive(Clone, Copy, Debug)]
struct Instruction {
    op: u8,
    dst: u32,
    src: u32,
    imm: u32,
}

struct Pattern {
    op: u8,
    starts_at_src: bool,
    ends_at_src: bool,
    end: i64,
    constant: u32,
    body: &'static [u8],
}

fn int(bytes: &[u8]) -> i32 {
    i32::from_le_bytes(bytes[..4].try_into().unwrap())
}

fn patterns() -> [Vec<Pattern>; 64] {
    let mut table: [Vec<Pattern>; 64] = std::array::from_fn(|_| Vec::new());
    let mut data = &include_bytes!(concat!(env!("OUT_DIR"), "/words.bin"))[..];
    while !data.is_empty() {
        let (head, rest) = data.split_at(16);
        let (body, tail) = rest.split_at(int(&head[12..]) as usize * 8);
        table[head[1] as usize].push(Pattern {
            op: head[0],
            starts_at_src: head[2] != 0,
            ends_at_src: head[3] != 0,
            end: int(&head[4..]) as i64,
            constant: int(&head[8..]) as u32,
            body,
        });
        data = tail;
    }
    // A copy or assignment can be the prefix of a larger operation.
    for bucket in &mut table {
        bucket.sort_by_key(|pat| std::cmp::Reverse(pat.body.len()));
    }
    table
}

fn slot(addr: i64) -> Option<u32> {
    if addr < 0 || addr % SLOT != 0 {
        return None;
    }
    (addr / SLOT).try_into().ok()
}

// Consume a pointer run and return its exact displacement. Adjacent
// opposite runs could visit a tape boundary and are not interchangeable.
fn displacement(ops: &[RawOp], i: &mut usize) -> i64 {
    if let Some(op) = ops.get(*i).filter(|op| op.kind == RAW_MOVE) {
        *i += 1;
        op.val as i64
    } else {
        0
    }
}

impl Pattern {
    fn recognize(&self, ops: &[RawOp], anchor: i64) -> Option<(Instruction, usize, i64)> {
        let mut params = [None; 4];
        let mut offset = None;
        let mut i = 0;
        for item in self.body.chunks_exact(8) {
            let delta = displacement(ops, &mut i);
            let diff = delta - int(item) as i64;
            let slope = item[4] as i8 as i64;
            if slope == 0 {
                if diff != 0 {
                    return None;
                }
            } else {
                let value = diff * slope;
                if *offset.get_or_insert(value) != value {
                    return None;
                }
            }
            // A zero byte delta can still include a round trip.
            if item[5] == RAW_MOVE {
                continue;
            }
            let raw = ops.get(i)?;
            if raw.kind != item[5] {
                return None;
            }
            if raw.kind == RAW_ADD {
                let v = (raw.val as u8).wrapping_sub(item[6]);
                let key = item[7] as i8;
                if key == 0 {
                    if v != 0 {
                        return None;
                    }
                } else {
                    let byte = if key > 0 { v } else { v.wrapping_neg() };
                    let field = &mut params[key.unsigned_abs() as usize - 1];
                    if byte == 0 || *field.get_or_insert(byte) != byte {
                        return None;
                    }
                }
            }
            i += 1;
        }
        // A distinct-slot copy clears the destination before reading the
        // source. Substituting its own address would destroy the operand.
        if self.op == b'c' && offset == Some(0) {
            return None;
        }
        let offset = offset.unwrap_or(0);
        let base = if self.starts_at_src {
            anchor - offset
        } else {
            anchor
        };
        let dst = slot(base)?;
        let mut end = base + self.end + if self.ends_at_src { offset } else { 0 };
        let args = params.map(Option::unwrap_or_default);
        // The multi-byte comparison uses a different borrow rule for
        // literal 255. Only its explicit boundary template is legal.
        if matches!(self.op, b'L' | b'J' | b'l') && args.contains(&255) {
            return None;
        }
        let mut imm = self.constant | u32::from_le_bytes(args);
        let mut op = self.op;
        let src = match op {
            b'A' | b'O' | b'X' => {
                if !(0..4).contains(&offset) {
                    return None;
                }
                let shift = offset * 8;
                imm <<= shift;
                if op == b'A' {
                    imm |= !(255 << shift);
                }
                dst
            }
            b'N' | b'P' => {
                if args.iter().any(|&x| x > 15) {
                    return None;
                }
                let steps = args.iter().rev().fold(0i64, |n, &x| n * 16 + x as i64);
                end += steps * SLOT * if op == b'N' { -16 } else { 16 };
                dst
            }
            b'f' | b'F' | b'v' | b'V' => {
                let origin = slot(base + offset)?;
                if origin < dst {
                    return None;
                }
                let wide = matches!(op, b'v' | b'V');
                let bias = if wide {
                    if args[0] > 15 || args[1] > 240 {
                        return None;
                    }
                    args[0] as u32 * 256 + args[1] as u32 * 4096
                } else {
                    args[0] as u32 * 257
                };
                imm = if wide { 0xffffff } else { 0xffff };
                origin.checked_add(bias)?
            }
            b'm' | b'n' | b'h' | b'i' => {
                let adjacent = matches!(op, b'm' | b'n');
                op = if matches!(op, b'm' | b'h') {
                    b'q'
                } else {
                    b'r'
                };
                dst.checked_sub(adjacent as u32)?
            }
            b'Q' | b'R' => {
                op = op.to_ascii_lowercase();
                dst.checked_add(1)?
            }
            b'b' | b'p' => {
                if op == b'b' {
                    imm = imm.wrapping_neg();
                }
                op = b'a';
                dst
            }
            _ => slot(base + offset)?,
        };
        Some((Instruction { op, dst, src, imm }, i, end))
    }
}

// Expand the low four lane bits to four byte masks.
fn copy_mask(imm: u32) -> u32 {
    let mask = (imm & 15).wrapping_mul(0x01020408) & 0x08080808;
    (mask >> 3) * 255
}

/// Charge the original BF commands for each dispatch. An indexed macro
/// contains large pointer runs inside loops, even for an index of zero.
/// Count its zero-trip path here and add the traversals at execution time.
fn instruction_weight(ops: &[RawOp], mut start: usize, end: usize, op: u8) -> u64 {
    if !matches!(op, b'f' | b'F' | b'v' | b'V') {
        return ops[start..end].iter().map(|raw| u64::from(raw.w)).sum();
    }
    let mut weight = 0;
    while start < end {
        let raw = ops[start];
        weight += u64::from(raw.w);
        start = if raw.kind == RAW_JZ {
            raw.val as usize
        } else {
            start + 1
        };
    }
    weight
}

/// Estimate the repeated pointer moves hidden by an indexed load or store.
/// In stage1's _walk, moving a byte of value v over d cells takes 2*d*v
/// pointer commands. A leg with n hops carries the other counters on every
/// hop, plus its own decreasing count (n-1 down to 0). Include one outward
/// and one return traversal. Narrow walks take another round trip to set
/// the arrival marker. Local arithmetic and scratch loops are approximate.
/// This estimate never controls execution.
fn walk_steps(ins: Instruction, index: u32, payload: u32) -> u64 {
    let gap = (ins.src - ins.dst) as u64;
    let index = (index & ins.imm) as u64;
    let bytes = payload
        .to_le_bytes()
        .into_iter()
        .map(u64::from)
        .sum::<u64>();
    let mut distance = 2 * bytes * (gap + index);
    let narrow = ins.imm == 0xffff;
    let mut following = 0;
    let mut leg = |n: u64, stride: u64| {
        distance += stride * n * (n + 1 + 2 * (following + u64::from(narrow)));
        following += n;
    };
    // Work backwards so each leg knows the sum of counts still to travel.
    // The 257-slot bank walk sets its own counter after the narrow walk.
    if narrow {
        leg(index >> 8, 256);
    } else {
        leg(index >> 16, 65536);
        leg(((index >> 12) & 15) + (gap >> 12), 4096);
        leg(((index >> 8) & 15) + ((gap >> 8) & 15), 256);
    }
    leg((index >> 4) & 15, 16);
    leg(index & 15, 1);
    // The initial copies move the index digits to the WALK origin.
    // Constant page offsets are added there and do not cross this gap.
    if narrow {
        let banks = gap / 257;
        distance += 257 * banks * (banks + 3) + 2 * (gap % 257) * following;
    } else {
        let bias = (gap >> 12) + ((gap >> 8) & 15);
        distance += 2 * (gap % 256) * (following - bias);
    }
    distance * SLOT as u64
}

pub struct Plan {
    code: Vec<Instruction>,
    // Each weight includes the incoming pointer run. The last entry
    // accounts for any trailing moves when execution reaches the end.
    weights: Vec<u64>,
    slots: usize,
    limit: usize,
    #[cfg(target_arch = "x86_64")]
    native: Option<native::Image>,
}

impl Plan {
    pub fn compile(ops: &[RawOp], cfg: &Config) -> Option<Self> {
        if cfg.max_steps != 0
            || cfg.allow_negative
            || cfg.dump_path.is_some()
            || !cfg.fold
            || !cfg.optimize
            || cfg.max_tape % 64 != 0
        {
            return None;
        }
        let limit = if cfg.max_tape == 0 {
            usize::MAX / 64
        } else {
            cfg.max_tape / 64
        };
        let table = patterns();
        if table.iter().all(Vec::is_empty) || usize::BITS < 64 {
            return None;
        }
        let mut code = Vec::<Instruction>::new();
        let mut weights = Vec::new();
        let mut first = 0;
        let mut stack = Vec::new();
        let mut pos = 0i64;
        let mut i = 0;
        let mut slots = 1;
        while i < ops.len() {
            pos += displacement(ops, &mut i);
            if pos < 0 || pos as usize / 64 >= limit {
                return None;
            }
            if i == ops.len() {
                break;
            }
            let lane = pos % SLOT;
            let anchor = pos - lane;
            let hit = table[lane as usize]
                .iter()
                .find_map(|p| p.recognize(&ops[i..], anchor));
            let mut ins = if let Some((ins, n, end)) = hit {
                pos = end;
                i += n;
                ins
            } else {
                if lane >= 4 {
                    return None;
                }
                let raw = ops[i];
                i += 1;
                let op = match raw.kind {
                    RAW_ADD => b'+',
                    RAW_OUT => b'.',
                    RAW_IN => b',',
                    RAW_JZ
                        if raw.val as usize == i + 2
                            && ops[i].kind == RAW_ADD
                            && ops[i].val & 1 == 1 =>
                    {
                        i += 2;
                        b'z'
                    }
                    RAW_JZ => b'{',
                    RAW_JNZ => b'}',
                    _ => return None,
                };
                Instruction {
                    op,
                    dst: slot(anchor)?,
                    src: lane as u32 * 8,
                    imm: raw.val as u32,
                }
            };
            if pos < 0 || pos as usize / 64 >= limit {
                return None;
            }
            if matches!(ins.op, b'N' | b'P') {
                continue;
            }
            // Reserve one additional slot for the adjacent operand and
            // wide arithmetic scratch. Indexed targets are checked at use.
            let mut last = ins.dst;
            if !matches!(
                ins.op,
                b'f' | b'F' | b'v' | b'V' | b'+' | b'z' | b'.' | b',' | b'{' | b'}'
            ) {
                last = last.max(ins.src);
            }
            slots = slots.max(last as usize + 2);
            // Do not make a large eager allocation for a distant address
            // inside a branch that might never execute.
            if slots > limit || slots > 1 << 22 {
                return None;
            }
            match ins.op {
                b'{' | b'[' => stack.push((code.len(), pos)),
                b'}' | b']' => {
                    let (open, addr) = stack.pop()?;
                    if pos != addr || code[open].op + 2 != ins.op {
                        return None;
                    }
                    code[open].imm = u32::try_from(code.len() + 1).ok()?;
                    ins.imm = (open + 1) as u32;
                }
                _ => {}
            }
            weights.push(instruction_weight(ops, first, i, ins.op));
            first = i;
            code.push(ins);
        }
        if !stack.is_empty() {
            return None;
        }
        weights.push(ops[first..].iter().map(|op| u64::from(op.w)).sum());
        #[cfg(target_arch = "x86_64")]
        let native = native::Image::compile(&code, slots);
        Some(Self {
            code,
            weights,
            slots,
            limit,
            #[cfg(target_arch = "x86_64")]
            native,
        })
    }

    pub fn run(
        &self,
        info: &ParseInfo,
        out: &mut OutBuf,
        input: &mut InBuf,
        sys: &mut Option<LinuxIo>,
    ) -> RunStats {
        let start = Instant::now();
        let mut mem = vec![0u32; self.slots];
        let mut pc = 0;
        let mut visits = vec![0u64; self.code.len()];
        // A long run can represent more than 2^64 BF commands.
        let mut estimated = 0u128;
        let mut stop = StopReason::Normal;
        loop {
            #[cfg(target_arch = "x86_64")]
            if let Some(image) = &self.native {
                pc = image.resume(pc, &mut mem, &mut visits);
            }
            let Some(&ins) = self.code.get(pc) else {
                estimated += u128::from(self.weights[pc]);
                break;
            };
            visits[pc] = visits[pc].wrapping_add(1);
            pc += 1;
            let Instruction { op, dst, src, imm } = ins;
            let d = dst as usize;
            let s = src as usize;
            let a = mem[d];
            let result = match op {
                b'k' => imm,
                b'a' => a.wrapping_add(imm),
                b'A' => a & imm,
                b'O' => a | imm,
                b'X' => a ^ imm,
                b'~' => !a,
                b'G' => a << imm,
                b'H' => a >> imm,
                b'I' => ((a as i32) >> imm) as u32,
                b'=' => (mem[s] == imm) as u32,
                b'!' => (a == imm) as u32,
                b'l' => (mem[s] < imm) as u32,
                b'L' => (a < imm) as u32,
                b'J' => ((a ^ 0x80000000) < imm) as u32,
                b'j' => a >> 31,
                b'<' => (((mem[s] >> (8 * (imm >> 8))) & 255) < (imm & 255)) as u32,
                b'c' => {
                    let bytes = copy_mask(imm);
                    (mem[s] >> ((imm >> 4) * 8)) & bytes
                }
                b'q' => a.wrapping_add(mem[s]),
                b'r' => a.wrapping_sub(mem[s]),
                b'&' => a & mem[s],
                b'|' => a | mem[s],
                b'^' => a ^ mem[s],
                b's' => ((a as i32) < mem[s] as i32) as u32,
                b't' => (a < mem[s]) as u32,
                b'*' => a.wrapping_mul(mem[s]),
                b'u' => ((a as u64 * mem[s] as u64) >> 32) as u32,
                b'd' => a.checked_div(mem[s]).unwrap_or(u32::MAX),
                b'e' => a.checked_rem(mem[s]).unwrap_or(a),
                b'{' | b'}' | b'[' | b']' => {
                    let zero = if op == b'{' || op == b'}' {
                        (a >> src) & 255 == 0
                    } else {
                        a == 0
                    };
                    if zero == (op == b'{' || op == b'[') {
                        pc = imm as usize;
                    }
                    continue;
                }
                b'f' | b'F' | b'v' | b'V' => {
                    let idx = s + (a & imm) as usize;
                    if idx >= mem.len() {
                        if idx >= self.limit {
                            stop = StopReason::Tape;
                            break;
                        }
                        mem.resize((idx + 1).next_power_of_two().min(self.limit), 0);
                    }
                    if op == b'f' || op == b'v' {
                        mem[d + 1] = mem[idx];
                    } else {
                        mem[idx] = mem[d + 1];
                    }
                    // After either operation the adjacent operand holds
                    // the value transported by the original BF walk.
                    estimated += u128::from(walk_steps(ins, a, mem[d + 1]));
                    continue;
                }
                b'z' => a & !(255 << src),
                b'+' => (a & !(255 << src)) | (((a >> src).wrapping_add(imm) & 255) << src),
                b'.' => {
                    let byte = (a >> src) as u8;
                    let res = match sys {
                        Some(ls) => ls.out_byte(out, input, byte),
                        None => out.push_byte(byte),
                    };
                    if res.is_err() {
                        stop = StopReason::Io;
                        break;
                    }
                    if sys.as_ref().is_some_and(|ls| ls.exited) {
                        break;
                    }
                    continue;
                }
                b',' => {
                    let _ = out.flush_buf();
                    let byte = sys
                        .as_mut()
                        .and_then(|ls| ls.take_reply())
                        .map_or_else(|| input.getc().max(0) as u8, |v| v as u8);
                    (a & !(255 << src)) | ((byte as u32) << src)
                }
                _ => unreachable!(),
            };
            mem[d] = result;
        }
        let run_seconds = start.elapsed().as_secs_f64();
        #[cfg(target_arch = "x86_64")]
        if let Some(image) = &self.native {
            image.expand_counts(&mut visits);
        }
        // Weight only executed instructions. Internal loops in a fused
        // macro are counted once, except for the walk correction above.
        let mut dispatched = 0u64;
        for (count, &weight) in visits.into_iter().zip(&self.weights) {
            dispatched = dispatched.wrapping_add(count);
            estimated += u128::from(count) * u128::from(weight);
        }
        #[cfg(target_arch = "x86_64")]
        let bytes = self.native.as_ref().map_or(0, |img| img.size);
        #[cfg(not(target_arch = "x86_64"))]
        let bytes = 0;
        RunStats {
            backend: "word",
            estimated_bf_steps: estimated,
            stop,
            dispatched,
            program_ops: info.n_ops,
            jit_chunks: usize::from(bytes > 0),
            jit_code_bytes: bytes,
            program_cmds: info.n_cmd,
            max_depth: info.max_depth,
            optimized_ops: self.code.len(),
            run_seconds,
            jit_entries: usize::from(bytes > 0),
            ..RunStats::default()
        }
    }
}
