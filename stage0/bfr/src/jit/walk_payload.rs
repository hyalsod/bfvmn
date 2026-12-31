//! Carry a four-byte WALK payload across consecutive iterations.
//!
//! Each iteration consumes a source word and adds it bytewise to a
//! disjoint destination word. When the next iteration reads exactly that
//! destination, keep the byte sums in XMM3 across the back edge. XMM2
//! accumulates the unsigned sum of every source byte for step accounting.
//! XMM0 and XMM1 remain available for other packed transfers. Each source
//! is cleared on the tape. Before leaving the native loop, write the last
//! destination so a retry or subsequent operation sees the new values.

use super::{Emitter, WalkEffect};

pub(super) struct Payload {
    source: i32,
    dest: i32,
    weight: i32,
}

impl Payload {
    /// Separate a trailing packed transfer from the other effects. A deferred
    /// store cannot overlap the next control cell because it becomes the
    /// next iteration's source, which is disjoint from the current control.
    pub(super) fn detect(stride: i32, effects: &[WalkEffect]) -> Option<(Self, &[WalkEffect])> {
        let [rest @ .., first, second, third, fourth] = effects else {
            return None;
        };
        let source = first.source;
        let dest = first.dest;
        let weight = i32::try_from(first.transfer_steps).ok()?;
        let source_last = source.checked_add(3)?;
        let dest_last = dest.checked_add(3)?;
        let touches =
            |off| (source..=source_last).contains(&off) || (dest..=dest_last).contains(&off);
        if weight == 0
            || source.checked_add(stride)? != dest
            || touches(0)
            || (source <= dest_last && dest <= source_last)
            || rest.iter().any(|effect| {
                touches(effect.source) || (effect.transfer_steps != 0 && touches(effect.dest))
            })
        {
            return None;
        }
        for (lane, effect) in (1..).zip([second, third, fourth]) {
            if effect.source != source + lane
                || effect.dest != dest + lane
                || effect.transfer_steps != first.transfer_steps
            {
                return None;
            }
        }
        Some((
            Self {
                source,
                dest,
                weight,
            },
            rest,
        ))
    }

    /// Read the first source only after checking the entire footprint.
    pub(super) fn emit_entry(&self, e: &mut Emitter) {
        e.emit(&[0x66, 0x0f, 0xef, 0xd2]); // pxor xmm2, xmm2
        e.idx_off(&[0x66, 0x41, 0x0f, 0x6e, 0x1c], self.source, None); // movd xmm3, [r12+rdx+source]
    }

    /// RDX is the current WALK pointer. Count the original source bytes
    /// before replacing them with the accumulated destination. Keep the
    /// unsigned 64-bit count in XMM2 until the last completed iteration.
    pub(super) fn emit_iteration(&self, e: &mut Emitter) {
        e.emit(&[0x66, 0x0f, 0xef, 0xc9]); // pxor xmm1, xmm1
        e.emit(&[0x66, 0x0f, 0xf6, 0xcb]); // psadbw xmm1, xmm3
        e.emit(&[0x66, 0x0f, 0xd4, 0xd1]); // paddq xmm2, xmm1
        e.idx_off(&[0x66, 0x41, 0x0f, 0x6e, 0x0c], self.dest, None); // movd xmm1, [r12+rdx+dest]
        e.emit(&[0x66, 0x0f, 0xfc, 0xd9]); // paddb xmm3, xmm1
        e.idx_off(&[0x41, 0xc7, 0x04], self.source, None); // mov dword [r12+rdx+source], 0
        e.i32(0);
    }

    /// Flush before a normal exit or a guard retry. RDX has advanced, so
    /// the last completed destination is now addressed as the next source.
    pub(super) fn emit_finish(&self, e: &mut Emitter) {
        e.idx_off(&[0x66, 0x41, 0x0f, 0x7e, 0x1c], self.source, None); // movd [r12+rdx+source], xmm3
        e.emit(&[0x66, 0x48, 0x0f, 0x7e, 0xd0]); // movq rax, xmm2
        e.emit(&[0x48, 0x69, 0xc0]); // imul rax, rax, weight
        e.i32(self.weight);
        e.emit(&[0x49, 0x01, 0xc6]); // add r14, rax
    }
}
