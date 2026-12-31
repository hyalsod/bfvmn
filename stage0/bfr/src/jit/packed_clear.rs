//! Native fusion for four or eight adjacent byte clears.
//!
//! A group contains only independent clears with two steps per iteration.
//! Its dynamic cost is twice the sum of the original bytes. Both sizes
//! fit in the low half of an XMM register, so SSE2 can compute the sum
//! with one PSADBW against zero. The zero operand also supplies the store.
//! The enclosing cell run guards every byte and charges the fixed weights
//! and dispatches before invoking this emitter.

use super::{Emitter, OP_CLEAR, Op, Program, ZeroCells};

/// Find the start of a contiguous word even if the clears are out of order.
fn clear_start(ops: &[Op]) -> Option<i32> {
    let start = ops.iter().map(|op| op.a).min()?;
    let mut lanes = 0u8;
    for op in ops {
        let lane = op.a.checked_sub(start)? as usize;
        if op.tag != OP_CLEAR || !matches!(op.aux, 0 | 2) || lane >= ops.len() {
            return None;
        }
        let bit = 1 << lane;
        if lanes & bit != 0 {
            return None;
        }
        lanes |= bit;
    }
    Some(start)
}

/// Emit an unaligned dword or qword clear with its exact dynamic step count.
pub(super) fn emit(
    e: &mut Emitter,
    prog: &Program,
    pc: usize,
    end: usize,
    base: i32,
    zeros: &mut ZeroCells,
) -> Option<usize> {
    if prog.ops[pc].tag != OP_CLEAR {
        return None;
    }
    for len in [8, 4] {
        if end - pc < len {
            continue;
        }
        let ops = &prog.ops[pc..pc + len];
        let Some(start) = clear_start(ops) else {
            continue;
        };
        let unknown = ops.iter().filter(|op| !zeros.contains(op.a)).count();
        if unknown == 0 {
            return Some(pc + len);
        }
        // The scalar emitter can handle a single unknown byte more cheaply.
        if unknown == 1 {
            continue;
        }
        let off = start.checked_sub(base)?;
        e.emit(&[0x66, 0x0f, 0xef, 0xc9]); // pxor xmm1, xmm1
        if len == 8 {
            e.idx_off(&[0xf3, 0x41, 0x0f, 0x7e, 0x04], off, None); // movq xmm0, [r12+rdx+off]
            e.idx_off(&[0x66, 0x41, 0x0f, 0xd6, 0x0c], off, None); // movq [r12+rdx+off], xmm1
        } else {
            e.idx_off(&[0x66, 0x41, 0x0f, 0x6e, 0x04], off, None); // movd xmm0, [r12+rdx+off]
            e.idx_off(&[0x66, 0x41, 0x0f, 0x7e, 0x0c], off, None); // movd [r12+rdx+off], xmm1
        }
        e.emit(&[0x66, 0x0f, 0xf6, 0xc1]); // psadbw xmm0, xmm1
        e.emit(&[0x66, 0x0f, 0x7e, 0xc0]); // movd eax, xmm0
        e.emit(&[0x4d, 0x8d, 0x34, 0x46]); // lea r14, [r14+rax*2]
        for op in ops {
            zeros.set(op.a, true);
        }
        return Some(pc + len);
    }
    None
}
