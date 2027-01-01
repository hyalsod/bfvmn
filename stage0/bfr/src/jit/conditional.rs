//! Closed forms for short, balanced loops that consume a counter x.
//!
//! A nested transfer consumes y on its first visit. Later visits still
//! pay for its opening bracket. A transfer or clear immediately after the
//! loop consumes y on the other path. The two common forms are
//!
//!   [x--; d += k; transfer(y, d, -k)] transfer(y, d, k)
//!   [x--; transfer(y, d, k)] clear(y)
//!
//! Both leave x and y zero for all byte inputs. Adjacent pairs sharing d
//! can accumulate their contributions in a register until the last pair.
//! A fold consumes complete, well-nested loops within one native region.
//! Their interior PCs have no native entry, so an interpreter resuming
//! partway through a loop can still finish it through the original IR.

use super::*;

struct Transfer {
    x: i32,
    y: i32,
    dest: i32,
    scale: u8,
    signed: bool,
    entry_cost: u64,
    body_cost: i32,
    taken_cost: i32,
    skipped_cost: i32,
    end: usize,
}

/// Only direct transfers are eligible. Any extra pointer excursion would
/// require tracking an additional conditional address range.
fn transfer_info(prog: &Program, op: Op) -> Option<(i32, u8, i32)> {
    if op.tag != OP_LINEAR {
        return None;
    }
    let info = &prog.linear[op.b as usize];
    let &[(offset, amount)] = info.targets.as_slice() else {
        return None;
    };
    if info.even || info.factor != 1 || info.low != offset.min(0) || info.high != offset.max(0) {
        return None;
    }
    Some((
        op.a.checked_add(offset)?,
        amount as u8,
        info.iter_weight.try_into().ok()?,
    ))
}

fn clear_cost(op: Op) -> i32 {
    if op.aux == 0 { 2 } else { op.aux as i32 }
}

/// Only the closing bracket can branch to the first body op, and only
/// the opening bracket can skip directly to the trailing operation.
/// Requiring a complete, well-nested loop keeps both sources in this
/// region. A fused run cannot span a region boundary.
fn counter_loop(ops: &[Op], pc: usize, targets: &[bool]) -> bool {
    let open = ops[0];
    let dec = ops[1];
    let close = ops[ops.len() - 1];
    open.tag == OP_CACHE_JZ
        && open.b as usize == pc + ops.len()
        && dec.tag == OP_ADD
        && dec.a == open.a
        && dec.b == -1
        && close.tag == OP_CACHE_JNZ
        && close.a == open.a
        && close.b as usize == pc + 1
        && close.aux == open.aux
        && !targets[2..ops.len()].contains(&true)
}

/// A cache hit may report the whole classified footprint. Reject a loop
/// whose raw pointer range would extend past the cells in the closed form.
fn covers_cache(prog: &Program, open: Op, low: i32, high: i32) -> bool {
    let shape = &prog.cache[open.aux as usize];
    open.a.checked_add(shape.low) == Some(low) && open.a.checked_add(shape.high) == Some(high)
}

fn match_transfer(prog: &Program, pc: usize, ops: &[Op], targets: &[bool]) -> Option<Transfer> {
    let open = *ops.first()?;
    let len = (open.b as usize).checked_sub(pc)?;
    if !matches!(len, 4 | 5) || ops.len() <= len || !counter_loop(&ops[..len], pc, targets) {
        return None;
    }
    let inner = ops[len - 2];
    let outer = ops[len];
    let (dest, amount, taken_cost) = transfer_info(prog, inner)?;
    let x = open.a;
    let y = inner.a;
    if x == y
        || x == dest
        || y == dest
        || outer.a != y
        || !covers_cache(prog, open, x.min(y).min(dest), x.max(y).max(dest))
    {
        return None;
    }
    let signed = len == 5;
    let (scale, skipped_cost) = if signed {
        let add = ops[2];
        let (other_dest, scale, cost) = transfer_info(prog, outer)?;
        if add.tag != OP_ADD
            || add.a != dest
            || add.b as u8 != scale
            || other_dest != dest
            || scale != amount.wrapping_neg()
            || cost != taken_cost
        {
            return None;
        }
        (scale, cost)
    } else {
        if outer.tag != OP_CLEAR {
            return None;
        }
        (amount, clear_cost(outer))
    };
    let body_cost: u64 = ops[1..len].iter().map(|op| op.w as u64).sum();
    Some(Transfer {
        x,
        y,
        dest,
        scale,
        signed,
        entry_cost: open.w as u64 + outer.w as u64,
        body_cost: body_cost.try_into().ok()?,
        taken_cost,
        skipped_cost,
        end: pc + len + 1,
    })
}

/// Multiply the 64-bit input register by a signed step weight.
/// Use a 64-bit product even when the coefficient fits a short immediate.
fn charge(e: &mut Emitter, reg: u8, weight: i32) {
    let both = 0xc0 | (reg << 3) | reg;
    if let Ok(short) = i8::try_from(weight) {
        e.emit(&[0x48, 0x6b, both, short as u8]);
    } else {
        e.emit(&[0x48, 0x69, both]);
        e.i32(weight);
    }
    e.emit(&[0x49, 0x01, 0xc6 | (reg << 3)]); // add r14, reg
}

/// R10D accumulates the byte delta. R9D records whether the original BF
/// would visit the destination, even if contributions cancel each other.
fn emit_transfer(e: &mut Emitter, t: &Transfer, base: i32, track_dest: bool) {
    e.movzx_eax_r12_rdx_off(t.x - base);
    e.movzx_ecx_r12_rdx_off(t.y - base);
    e.store_imm8_r12_rdx_off(t.x - base, 0);
    e.store_imm8_r12_rdx_off(t.y - base, 0);
    if t.signed {
        // x != 0 ? x - y : y. Either nonzero input visits d.
        e.emit(&[0x89, 0xc7]); // mov edi, eax
        e.emit(&[0x29, 0xcf]); // sub edi, ecx
        e.test_eax();
        e.emit(&[0x0f, 0x44, 0xf9]); // cmovz edi, ecx
        if track_dest {
            e.emit(&[0x41, 0x09, 0xc1]); // or r9d, eax
            e.emit(&[0x41, 0x09, 0xc9]); // or r9d, ecx
        }
    } else {
        // x != 0 ? y : 0. This value also selects the transfer cost.
        e.xor_edi_edi();
        e.test_eax();
        e.emit(&[0x0f, 0x45, 0xf9]); // cmovnz edi, ecx
        debug_assert!(!track_dest);
    }
    charge(e, 0, t.body_cost); // x iterations including the closing bracket
    charge(e, 1, t.skipped_cost); // y iterations of the trailing operation
    if t.taken_cost != t.skipped_cost {
        e.emit(&[0x48, 0x69, 0xc7]); // imul rax, rdi, cost difference
        e.i32(t.taken_cost - t.skipped_cost);
        e.emit(&[0x49, 0x01, 0xc6]); // add r14, rax
    }
    if t.scale != 1 {
        e.emit(&[0x6b, 0xff, t.scale]); // imul edi, edi, scale (mod 256)
    }
    e.emit(&[0x41, 0x01, 0xfa]); // add r10d, edi
}

/// [x--; clear(y); y++] sets y to one iff x was nonzero. All but the
/// first clear consume exactly one, regardless of the initial y.
fn emit_set(e: &mut Emitter, prog: &Program, pc: usize, ops: &[Op], targets: &[bool]) -> bool {
    if ops.len() < 5 || !counter_loop(&ops[..5], pc, targets) {
        return false;
    }
    let x = ops[0].a;
    let clear = ops[2];
    let y = clear.a;
    let add = ops[3];
    if clear.tag != OP_CLEAR
        || x == y
        || add.tag != OP_ADD
        || add.a != y
        || add.b != 1
        || !covers_cache(prog, ops[0], x.min(y), x.max(y))
    {
        return false;
    }
    let cost = clear_cost(clear);
    let body = ops[1..5].iter().map(|op| op.w as u64).sum::<u64>() + cost as u64;
    let Ok(body) = i32::try_from(body) else {
        return false;
    };
    e.ensure_range(x.min(y) as i64, x.max(y) as i64, pc);
    e.lea_rax_r13(x as i64);
    e.update_min_rax();
    e.update_max_rax();
    e.add_r14_imm(ops[0].w as u64);
    e.inc_r15();
    e.movzx_ecx_r12_rax();
    e.test_ecx();
    let done = e.new_label();
    e.jcc(Cc::Je, done);
    e.store_zero_r12_rax();
    e.lea_rax_r13(y as i64);
    if x < y {
        e.update_max_rax();
    } else {
        e.update_min_rax();
    }
    e.movzx_eax_r12_rax();
    e.lea_rdx_r13(y as i64);
    e.store_imm8_r12_rdx_off(0, 1);
    e.emit(&[0x48, 0xff, 0xc8]); // dec rax (y - 1, possibly negative)
    charge(e, 0, cost);
    charge(e, 1, body);
    e.bind(done);
    true
}

/// A loop that clears its own test cell and never writes it again is
/// an if statement. Only skip the cache lookup if all possible addresses
/// are already covered by the unconditional source cells on the taken path.
/// This preserves the same range on a cache hit, a miss, and a zero test.
fn emit_once(e: &mut Emitter, prog: &Program, pc: usize, targets: &[bool]) -> Option<usize> {
    let open = prog.ops[pc];
    let end = open.b as usize;
    if end > e.end || end < pc + 3 || end - pc > 32 {
        return None;
    }
    let close = prog.ops[end - 1];
    let body = &prog.ops[pc + 1..end - 1];
    if close.tag != OP_CACHE_JNZ
        || close.aux != open.aux
        || close.a != open.a
        || close.b as usize != pc + 1
        || body[0].tag != OP_CLEAR
        || body[0].a != open.a
        || targets[pc + 2 - e.start..end - e.start].contains(&true)
    {
        return None;
    }
    let (mut low, mut high) = (open.a, open.a);
    let mut weight = u64::from(close.w);
    for op in body {
        low = low.min(op.a);
        high = high.max(op.a);
        weight += u64::from(op.w);
        match op.tag {
            OP_CLEAR => {}
            OP_ADD if op.a != open.a => {}
            OP_LINEAR => {
                let info = &prog.linear[op.b as usize];
                if info.even
                    || info.iter_weight > i32::MAX as u64
                    || info.targets.iter().any(|&(d, _)| op.a + d == open.a)
                {
                    return None;
                }
            }
            _ => return None,
        }
    }
    if !covers_cache(prog, open, low, high)
        || high.checked_sub(low).is_none()
        || body.iter().filter(|op| op.tag == OP_LINEAR).any(|op| {
            let info = &prog.linear[op.b as usize];
            op.a + info.low < low || op.a + info.high > high
        })
    {
        return None;
    }
    e.ensure_range(low as i64, high as i64, pc);
    e.lea_rax_r13(open.a as i64);
    e.update_min_rax();
    e.update_max_rax();
    e.add_r14_imm(open.w as u64);
    e.inc_r15();
    e.movzx_eax_r12_rax();
    e.test_eax();
    let done = e.new_label();
    e.jcc(Cc::Je, done);
    e.lea_rdx_r13(low as i64);
    if low != open.a {
        e.lea_rax_r13(low as i64);
        e.update_min_rax();
    }
    if high != open.a {
        e.lea_rax_r13(high as i64);
        e.update_max_rax();
    }
    e.add_r14_imm(weight);
    e.emit(&[0x49, 0x83, 0xc7, (end - pc - 1) as u8]);
    if !values::emit(e, prog, body, low, low, high) {
        emit_cell_body(e, prog, pc + 1, end - 1, low, low, high);
    }
    e.bind(done);
    Some(end)
}

pub(super) fn emit(e: &mut Emitter, prog: &Program, pc: usize, targets: &[bool]) -> usize {
    if let Some(end) = emit_once(e, prog, pc, targets) {
        return end;
    }
    let mut end = pc;
    let mut run = Vec::new();
    let mut low = i32::MAX;
    let mut high = i32::MIN;
    let mut dest = 0;
    while end < e.end && (end == pc || !targets[end - e.start]) {
        let ops = &prog.ops[end..e.end];
        let local_targets = &targets[end - e.start..];
        let Some(t) = match_transfer(prog, end, ops, local_targets) else {
            break;
        };
        // Every matched pair proves that its destination is distinct from
        // both inputs. The shared destination can therefore stay in R10D.
        // Pairs that reuse another pair's input retain their order on tape.
        if end != pc && t.dest != dest {
            break;
        }
        low = low.min(t.x).min(t.y);
        high = high.max(t.x).max(t.y);
        dest = t.dest;
        end = t.end;
        run.push(t);
    }
    if run.is_empty() {
        return if emit_set(e, prog, pc, &prog.ops[pc..e.end], &targets[pc - e.start..]) {
            pc + 5
        } else {
            pc
        };
    }
    let guard_low = low.min(dest);
    let guard_high = high.max(dest);
    let base = if guard_high.checked_sub(guard_low).is_some() {
        low
    } else {
        0
    };
    let outside = dest < low || dest > high;
    // For a transfer followed by a clear, x != 0 and y == 0 skips the
    // destination on a cache miss, but a cache hit records the full shape.
    // Let the interpreter resolve this until the destination lies inside
    // the observed range. No part of the run has modified the tape yet.
    let needs_history = outside && run.iter().any(|t| !t.signed);
    if needs_history {
        let retry = e.new_label();
        e.cold.push(ColdStub::Retry { label: retry, pc });
        e.lea_rax_r13(dest as i64);
        if dest < low {
            e.emit(&[0x48, 0x39, 0xd8]); // cmp rax, rbx (minimum)
            e.jcc(Cc::Jl, retry);
        } else {
            e.emit(&[0x48, 0x39, 0xf0]); // cmp rax, rsi (maximum)
            e.jcc(Cc::Jg, retry);
        }
    }
    let track_dest = outside && !needs_history;
    e.ensure_range(guard_low as i64, guard_high as i64, pc);
    e.lea_rdx_r13(base as i64);
    e.lea_rax_rdx(low - base);
    e.update_min_rax();
    e.lea_rax_rdx(high - base);
    e.update_max_rax();
    e.add_r14_imm(run.iter().map(|t| t.entry_cost).sum());
    e.emit(&[0x49, 0x81, 0xc7]); // add r15, two dispatches per pair
    e.i32((run.len() * 2) as i32);
    e.emit(&[0x45, 0x31, 0xd2]); // xor r10d, r10d
    if track_dest {
        e.emit(&[0x45, 0x31, 0xc9]); // xor r9d, r9d
    }
    for t in &run {
        emit_transfer(e, t, base, track_dest);
    }
    let done = if track_dest {
        let done = e.new_label();
        e.emit(&[0x45, 0x85, 0xc9]); // test r9d, r9d
        e.jcc(Cc::Je, done);
        e.lea_rax_rdx(dest - base);
        if dest < low {
            e.update_min_rax();
        } else {
            e.update_max_rax();
        }
        Some(done)
    } else {
        None
    };
    e.idx_off(&[0x45, 0x00, 0x14], dest - base, None); // add [r12+rdx+dest], r10b
    if let Some(done) = done {
        e.bind(done);
    }
    end
}
