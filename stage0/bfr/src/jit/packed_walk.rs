//! Native fusion for four adjacent byte transfers within a WALK iteration.
//!
//! Disjoint source and destination words allow all four effects to run in
//! parallel. The caller guards the iteration's tape footprint and charges its
//! fixed cost. Only the sum of the original source bytes contributes to the
//! dynamic cost because all four loops have the same iteration weight.

use super::{Emitter, WalkEffect};

/// Emit the first four effects if they form a pair of disjoint words. RDX
/// holds the current WALK pointer. Leave the pointer and both bounds intact.
pub(super) fn emit(e: &mut Emitter, effects: &[WalkEffect]) -> usize {
    let [first, second, third, fourth, ..] = effects else {
        return 0;
    };
    let src = first.source;
    let dst = first.dest;
    let weight = first.transfer_steps;
    let (Some(src_last), Some(dst_last)) = (src.checked_add(3), dst.checked_add(3)) else {
        return 0;
    };
    if weight == 0 || weight > i32::MAX as u64 || (src <= dst_last && dst <= src_last) {
        return 0;
    }
    for (lane, effect) in (1..).zip([second, third, fourth]) {
        if effect.source != src + lane
            || effect.dest != dst + lane
            || effect.transfer_steps != weight
        {
            return 0;
        }
    }

    e.idx_off(&[0x66, 0x41, 0x0f, 0x6e, 0x04], src, None); // movd xmm0, [r12+rdx+src]
    e.emit(&[0x66, 0x0f, 0xef, 0xc9]); // pxor xmm1, xmm1
    e.emit(&[0x66, 0x0f, 0xf6, 0xc8]); // psadbw xmm1, xmm0
    e.emit(&[0x66, 0x0f, 0x7e, 0xc8]); // movd eax, xmm1
    e.emit(&[0x48, 0x69, 0xc0]); // imul rax, rax, weight
    e.i32(weight as i32);
    e.emit(&[0x49, 0x01, 0xc6]); // add r14, rax
    e.idx_off(&[0x66, 0x41, 0x0f, 0x6e, 0x0c], dst, None); // movd xmm1, [r12+rdx+dst]
    e.emit(&[0x66, 0x0f, 0xfc, 0xc8]); // paddb xmm1, xmm0
    e.idx_off(&[0x66, 0x41, 0x0f, 0x7e, 0x0c], dst, None); // movd [r12+rdx+dst], xmm1
    e.idx_off(&[0x41, 0xc7, 0x04], src, None); // mov dword [r12+rdx+src], 0
    e.i32(0);
    4
}
