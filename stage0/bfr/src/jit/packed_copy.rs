//! Native fusion for four adjacent non-destructive byte transfers.
//!
//! Each BF copy moves a byte into a zero destination and a zero temporary,
//! then moves the temporary back into the source. Nonoverlapping words can
//! be loaded and stored as a single dword. The temporaries stay zero.
//! The original loops run once per unit of each source byte, so their
//! dynamic cost is the dot product of the four bytes and four loop costs.
//! SSE2 computes that sum from the same dword that supplies the result.
//! The enclosing cell run checks the tape footprint before calling this
//! emitter and accounts for the fixed instruction weights and dispatches.

use super::{Emitter, OP_LINEAR, Program, ZeroCells};

struct ByteCopy {
    src: i32,
    dst: i32,
    tmp: i32,
    weight: i16,
}

/// Accept a copy/restore pair whose entire visited interval is already
/// accounted for by the enclosing cell run, including on zero input.
fn byte_copy(prog: &Program, pc: usize, low: i32, high: i32) -> Option<ByteCopy> {
    let copy = prog.ops[pc];
    let restore = prog.ops[pc + 1];
    if copy.tag != OP_LINEAR || restore.tag != OP_LINEAR {
        return None;
    }
    let src = copy.a;
    let tmp = restore.a;
    let copy = &prog.linear[copy.b as usize];
    let restore = &prog.linear[restore.b as usize];
    if copy.even || restore.even || copy.factor != 1 || restore.factor != 1 {
        return None;
    }
    if src.checked_add(copy.low)? < low
        || src.checked_add(copy.high)? > high
        || tmp.checked_add(restore.low)? < low
        || tmp.checked_add(restore.high)? > high
    {
        return None;
    }
    let &[(left, 1), (right, 1)] = copy.targets.as_slice() else {
        return None;
    };
    let left = src.checked_add(left)?;
    let right = src.checked_add(right)?;
    let dst = if left == tmp {
        right
    } else if right == tmp {
        left
    } else {
        return None;
    };
    let &[(back, 1)] = restore.targets.as_slice() else {
        return None;
    };
    if tmp.checked_add(back)? != src {
        return None;
    }
    let weight = i16::try_from(copy.iter_weight.checked_add(restore.iter_weight)?).ok()?;
    Some(ByteCopy {
        src,
        dst,
        tmp,
        weight,
    })
}

/// Emit an unaligned dword copy with an exact weighted sum of source bytes.
/// The four pairs must be inside the same guarded, single-entry cell run.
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
    if end - pc < 8 {
        return None;
    }
    let copies = [
        byte_copy(prog, pc, low, high)?,
        byte_copy(prog, pc + 2, low, high)?,
        byte_copy(prog, pc + 4, low, high)?,
        byte_copy(prog, pc + 6, low, high)?,
    ];
    let src = copies[0].src;
    let dst = copies[0].dst;
    let src_last = src.checked_add(3)?;
    let dst_last = dst.checked_add(3)?;
    if src <= dst_last && dst <= src_last {
        return None;
    }
    let mut weights = [0; 8];
    for (lane, copy) in copies.iter().enumerate() {
        let lane_offset = lane as i32;
        if src + lane_offset != copy.src
            || dst + lane_offset != copy.dst
            || (src..=src_last).contains(&copy.tmp)
            || (dst..=dst_last).contains(&copy.tmp)
            || !zeros.contains(copy.tmp)
            || !zeros.contains(copy.dst)
        {
            return None;
        }
        weights[2 * lane..2 * lane + 2].copy_from_slice(&copy.weight.to_le_bytes());
    }
    let src_off = src.checked_sub(base)?;
    let dst_off = dst.checked_sub(base)?;
    e.idx_off(&[0x66, 0x41, 0x0f, 0x6e, 0x04], src_off, None); // movd xmm0, [r12+rdx+src]
    e.idx_off(&[0x66, 0x41, 0x0f, 0x7e, 0x04], dst_off, None); // movd [r12+rdx+dst], xmm0
    e.mov_rax_imm64(u64::from_le_bytes(weights));
    e.emit(&[0x66, 0x48, 0x0f, 0x6e, 0xc8]); // movq xmm1, rax
    e.emit(&[0x66, 0x0f, 0xef, 0xd2]); // pxor xmm2, xmm2
    e.emit(&[0x66, 0x0f, 0x60, 0xc2]); // punpcklbw xmm0, xmm2
    e.emit(&[0x66, 0x0f, 0xf5, 0xc1]); // pmaddwd xmm0, xmm1
    e.emit(&[0x66, 0x0f, 0x70, 0xc8, 0x55]); // pshufd xmm1, xmm0, 0x55
    e.emit(&[0x66, 0x0f, 0xfe, 0xc1]); // paddd xmm0, xmm1
    e.emit(&[0x66, 0x0f, 0x7e, 0xc0]); // movd eax, xmm0
    e.emit(&[0x49, 0x01, 0xc6]); // add r14, rax

    for copy in &copies {
        zeros.set(copy.dst, false);
    }
    Some(pc + 8)
}
