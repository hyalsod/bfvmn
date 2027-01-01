//! Native loops over independent rows, optionally followed by a rewind.
//!
//! A typical sweep clears several cells, advances by s, then moves by -s
//! and scans by -s. When the preceding marker is clear and the body never
//! changes markers, the scan returns to exactly one row before the start.
//! Keep the original pointer in R13 and charge the scan without rereading
//! the markers. RDX advances through the rows. R9 holds the deferred scan
//! cost and R10 is the exclusive upper bound for the current row.
//!
//! A failed guard resumes the original loop at the first unfinished row.
//! Only completed body iterations have been charged at that point. The
//! original loop entry weight and the entire rewind still have to run.

use super::*;

pub(super) struct Sweep {
    pub(super) end: usize,
    stride: i32,
    transfer: Option<WalkEffect>,
    iteration: u64,
    rewind: bool,
}

impl Sweep {
    pub(super) fn recognize(prog: &Program, pc: usize, limit: usize) -> Option<Self> {
        let ops = &prog.ops[pc..limit];
        let (len, stride, transfer, iteration) = match ops[0].tag {
            OP_JZ | OP_NOP => {
                let mut n = 1;
                while matches!(ops.get(n)?.tag, OP_CLEAR | OP_LINEAR | OP_ADD) {
                    n += 1;
                }
                let s = ops[n].a;
                if n == 1
                    || s <= 1
                    || ops[n].tag != OP_MOVE
                    || !rows::outer_loop(ops.get(..n + 2)?, pc, n + 1)
                {
                    return None;
                }
                // Keep every access strictly between adjacent markers.
                for op in &ops[1..n] {
                    if !(1..s).contains(&op.a) {
                        return None;
                    }
                    if op.tag == OP_LINEAR {
                        let info = prog.linear.get(op.b as usize)?;
                        if info.even
                            || info.iter_weight > i32::MAX as u64
                            || op.a.checked_add(info.low)? <= 0
                            || op.a.checked_add(info.high)? >= s
                        {
                            return None;
                        }
                    }
                }
                (n + 2, s, None, rows::weight(&ops[1..n + 2]))
            }
            OP_WALK => {
                let w = prog.walk.get(ops[0].b as usize)?;
                let x = w.effects[0];
                // A single column may shift into preceding rows. Only its
                // nested transfer can move left of the current marker.
                if w.count != 1
                    || w.stride <= 1
                    || w.high != w.stride
                    || w.low >= 0
                    || x.dest != w.low
                    || x.dest % w.stride == 0
                    || !(1..w.stride).contains(&x.source)
                    || !(1..=i32::MAX as u64).contains(&x.transfer_steps)
                    || w.body.len() != 10
                    || w.body[1].0 != RAW_MOVE
                    || w.body[8].0 != RAW_MOVE
                {
                    return None;
                }
                (1, w.stride, Some(x), w.base_steps)
            }
            _ => return None,
        };
        let rewind = ops
            .get(len..len + 2)
            .is_some_and(|tail| rows::shift(tail[0], -stride) && rows::scan(tail[1], -stride));
        // A walk already has its own inline emitter. Without a rewind
        // there is no benefit in duplicating it.
        if !rewind && transfer.is_some() {
            return None;
        }
        Some(Self {
            end: pc + len + if rewind { 2 } else { 0 },
            stride,
            transfer,
            iteration,
            rewind,
        })
    }

    pub(super) fn emit(&self, e: &mut Emitter, prog: &Program, pc: usize) {
        let s = self.stride;
        let slow = e.new_label();
        let partial = e.new_label();
        let head = e.new_label();
        let finish = e.new_label();
        let tail = if self.rewind { self.end - 2 } else { self.end };
        let rewind = &prog.ops[tail..self.end];
        if self.rewind {
            e.ensure_range(-i64::from(s), 0, pc);
        } else {
            e.ensure_addr(0, pc);
        }
        e.lea_rdx_r13(0);
        if self.rewind {
            e.idx_off(&[0x41, 0x80, 0x3c], -s, Some(0));
            e.jcc(Cc::Jne, slow);
            e.emit(&[0x45, 0x31, 0xc9]); // xor r9d, r9d
        }
        e.idx_off(&[0x41, 0x80, 0x3c], 0, Some(0));
        e.jcc(Cc::Je, slow);
        e.mov_r10_ctx_field(OFF_HI);
        e.emit(&[0x49, 0x81, 0xea]); // sub r10, s
        e.i32(s);

        if let Some(x) = self.transfer {
            // Peel empty transfers with an out-of-range destination. The
            // interpreter executes raw commands here, so never extend its
            // lower footprint when the source is zero.
            let check = e.new_label();
            let ready = e.new_label();
            e.bind(check);
            e.emit(&[0x4c, 0x39, 0xd2]); // cmp rdx, r10
            e.jcc(Cc::Jge, partial);
            e.lea_rax_rdx(x.dest);
            e.cmp_rax_ctx(OFF_LO);
            e.jcc(Cc::Jge, ready);
            e.emit(&[0x48, 0x3b, 0x9d]); // cmp rbx, [rbp+OFF_LO]
            e.i32(OFF_LO);
            e.jcc(Cc::Jne, partial);
            e.idx_off(&[0x41, 0x80, 0x3c], x.source, Some(0));
            e.jcc(Cc::Jne, partial);
            self.advance(e, rewind);
            e.jcc(Cc::Jne, check);
            e.jmp(finish);
            e.bind(ready);
            e.update_min_rax();
        }

        e.bind(head);
        e.emit(&[0x4c, 0x39, 0xd2]); // cmp rdx, r10
        e.jcc(Cc::Jge, partial);
        if let Some(x) = self.transfer {
            e.movzx_eax_r12_rdx_off(x.source);
            e.add_al_r12_rdx_off(x.dest);
            e.store_imm8_r12_rdx_off(x.source, 0);
            e.emit(&[0x48, 0x69, 0xc0]); // imul rax, rax, transfer_steps
            e.i32(x.transfer_steps as i32);
            e.emit(&[0x49, 0x01, 0xc6]); // add r14, rax
        } else if !emit_copy(e, prog, &prog.ops[pc + 1..tail - 2]) {
            emit_cell_body(e, prog, pc + 1, tail - 2, 0, 0, s);
        }
        self.advance(e, rewind);
        e.jcc(Cc::Jne, head);

        e.bind(finish);
        if self.rewind {
            e.emit(&[0x4d, 0x01, 0xce]); // add r14, r9
        }
        e.add_r14_imm(u64::from(prog.ops[pc].w) + rows::weight(rewind));
        e.inc_r15();
        e.lea_rax_r13(if self.rewind { -i64::from(s) } else { 0 });
        e.update_min_rax();
        e.lea_rax_rdx(0);
        e.update_max_rax();
        if self.rewind {
            e.lea_rax_r13(-i64::from(s));
        }
        e.emit(&[0x49, 0x89, 0xc5]); // mov r13, rax
        e.jmp_pc(self.end);

        e.bind(partial);
        e.lea_rax_r13(0);
        e.update_min_rax();
        e.lea_rax_rdx(0);
        e.update_max_rax();
        e.emit(&[0x49, 0x89, 0xd5]); // mov r13, rdx
        e.bind(slow);
    }

    fn advance(&self, e: &mut Emitter, rewind: &[Op]) {
        e.add_r14_imm(self.iteration);
        if self.rewind {
            e.emit(&[0x49, 0x81, 0xc1]); // add r9, scan cost
            e.i32(i32::from(rewind[1].aux));
        }
        e.emit(&[0x48, 0x81, 0xc2]); // add rdx, stride
        e.i32(self.stride);
        e.idx_off(&[0x41, 0x80, 0x3c], 0, Some(0));
    }
}

/// Forward a temporary between two transfers without storing it and
/// immediately loading it again. The second transfer restores the source
/// and may also add to other columns. The temporary can start nonzero, so
/// charge the second loop using the actual wrapping sum, even on overflow.
fn emit_copy(e: &mut Emitter, prog: &Program, body: &[Op]) -> bool {
    let (bias, from, to) = match body {
        [from, to] => (0, from, to),
        [add, from, to] if add.tag == OP_ADD && add.a == to.a => (add.b as u8, from, to),
        _ => return false,
    };
    if from.tag != OP_LINEAR || to.tag != OP_LINEAR {
        return false;
    }
    let first = &prog.linear[from.b as usize];
    let second = &prog.linear[to.b as usize];
    let &[(offset, sign)] = first.targets.as_slice() else {
        return false;
    };
    if first.factor != 1
        || second.factor != 1
        || from.a + offset != to.a
        || !matches!(sign, 1 | -1)
        || !second.targets.contains(&(-offset, 1))
        || second.targets.iter().any(|&(_, scale)| scale != 1)
    {
        return false;
    }
    e.movzx_eax_r12_rdx_off(from.a);
    e.movzx_ecx_r12_rdx_off(to.a);
    if bias != 0 {
        e.emit(&[0x80, 0xc1, bias]); // add cl, bias
    }
    e.emit(&[if sign == 1 { 0x00 } else { 0x28 }, 0xc1]); // add/sub cl, al
    e.store_imm8_r12_rdx_off(to.a, 0);
    e.idx_off(&[0x41, 0x88, 0x0c], from.a, None); // mov [source], cl
    for &(delta, _) in &second.targets {
        if delta != -offset {
            e.idx_off(&[0x41, 0x00, 0x0c], to.a + delta, None); // add [destination], cl
        }
    }
    e.emit(&[0x48, 0x69, 0xc0]); // imul rax, rax, first cost
    e.i32(first.iter_weight as i32);
    e.emit(&[0x48, 0x69, 0xc9]); // imul rcx, rcx, second cost
    e.i32(second.iter_weight as i32);
    e.emit(&[0x49, 0x01, 0xc6, 0x49, 0x01, 0xce]); // add r14, rax / rcx
    true
}
