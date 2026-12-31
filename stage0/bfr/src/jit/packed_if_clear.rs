//! Fuse adjacent conditional clears which share one target cell.
//!
//! Each nonzero source contributes its own drain and round-trip costs. The
//! first nonzero source also drains the target, so its old value is charged
//! once. The all-zero path skips the target and its conditional footprint.
//! The enclosing run guards the full footprint and accounts for the fixed
//! instruction weights, dispatches, and unconditional source addresses.

use super::{Cc, Emitter, OP_IF_CLEAR, Program, ZeroCells};

/// Emit four contiguous sources and a shared target outside the source word.
pub(super) fn emit(
    e: &mut Emitter,
    prog: &Program,
    pc: usize,
    end: usize,
    base: i32,
    low: i32,
    high: i32,
    zeros: &mut ZeroCells,
) -> Option<usize> {
    if end - pc < 4 {
        return None;
    }
    let ops = &prog.ops[pc..pc + 4];
    let start = ops.iter().map(|op| op.a).min()?;
    let last = start.checked_add(3)?;
    let target = ops[0].a.checked_add(ops[0].b)?;
    if (start..=last).contains(&target) {
        return None;
    }
    let mut weights = [0u8; 4];
    let mut unknown = 0;
    for op in ops {
        if op.tag != OP_IF_CLEAR || op.a.checked_add(op.b)? != target {
            return None;
        }
        let weight = weights.get_mut(op.a.checked_sub(start)? as usize)?;
        if *weight != 0 {
            return None;
        }
        *weight = u8::try_from(3 + 2 * i64::from(op.b).abs()).ok()?;
        unknown += u8::from(!zeros.contains(op.a));
    }
    if unknown < 3 {
        return None;
    }
    let source_off = start.checked_sub(base)?;
    let target_off = target.checked_sub(base)?;
    let done = e.new_label();
    e.idx_off(&[0x41, 0x8b, 0x04], source_off, None); // mov eax, [r12+rdx+source]
    e.test_eax();
    e.jcc(Cc::Je, done);
    emit_cost_and_source_store(e, source_off, weights);
    if !zeros.contains(target) {
        e.movzx_eax_r12_rdx_off(target_off);
        e.emit(&[0x4d, 0x8d, 0x34, 0x46]); // lea r14, [r14+rax*2]
        e.store_imm8_r12_rdx_off(target_off, 0);
    }
    if target < low {
        e.lea_rax_rdx(target_off);
        e.update_min_rax();
    } else if target > high {
        e.lea_rax_rdx(target_off);
        e.update_max_rax();
    }
    e.bind(done);
    for op in ops {
        zeros.set(op.a, true);
    }
    if !zeros.contains(target) {
        zeros.set(target, false);
    }
    Some(pc + 4)
}

/// EAX holds the four original source bytes. Add twice their sum and the
/// round-trip weight of each active lane, then clear all four sources.
fn emit_cost_and_source_store(e: &mut Emitter, source_off: i32, weights: [u8; 4]) {
    e.emit(&[0x66, 0x0f, 0x6e, 0xc0]); // movd xmm0, eax
    e.emit(&[0x66, 0x0f, 0xef, 0xc9]); // pxor xmm1, xmm1
    e.emit(&[0x66, 0x0f, 0xef, 0xd2]); // pxor xmm2, xmm2
    e.emit(&[0x66, 0x0f, 0x74, 0xc8]); // pcmpeqb xmm1, xmm0
    e.mov_eax_imm(i32::from_le_bytes(weights));
    e.emit(&[0x66, 0x0f, 0x6e, 0xd8]); // movd xmm3, eax
    e.emit(&[0x66, 0x0f, 0xdf, 0xcb]); // pandn xmm1, xmm3
    e.emit(&[0x66, 0x0f, 0xf6, 0xc2]); // psadbw xmm0, xmm2
    e.emit(&[0x66, 0x0f, 0xf6, 0xca]); // psadbw xmm1, xmm2
    e.emit(&[0x66, 0x0f, 0xfe, 0xc0]); // paddd xmm0, xmm0
    e.emit(&[0x66, 0x0f, 0xfe, 0xc1]); // paddd xmm0, xmm1
    e.emit(&[0x66, 0x0f, 0x7e, 0xc0]); // movd eax, xmm0
    e.emit(&[0x49, 0x01, 0xc6]); // add r14, rax
    e.idx_off(&[0x66, 0x41, 0x0f, 0x7e, 0x14], source_off, None); // movd [r12+rdx+source], xmm2
}
