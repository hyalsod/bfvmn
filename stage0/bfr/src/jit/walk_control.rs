//! Keep a WALK's control byte and up to two other bytes in registers.
//!
//! The loop subtracts one from its nonzero control byte and transfers the
//! remainder to the next control cell. The intervening effects are disjoint
//! from those two cells. Read the new control byte with a register addition
//! so the backedge does not wait for a store and reload at the same address.
//! R8D holds the control byte and R9D and EDI hold independent transfers
//! whose destinations coincide with the next iteration's sources. All have
//! the same per-byte cost, so RCX accumulates their unsigned source values
//! for a single multiply on exit. Each iteration clears its sources. Finish
//! commits pending additions and charges completed work even on a retry.

use super::{Emitter, WalkEffect, WalkInfo};

pub(super) struct Control<'a> {
    transfer_steps: i32,
    lanes: &'a [WalkEffect],
}

impl<'a> Control<'a> {
    /// Return the control transfer and the remaining effects in their original order.
    pub(super) fn detect(info: &'a WalkInfo) -> Option<(Self, &'a [WalkEffect])> {
        let [decrement, middle @ .., transfer] = info.effects.get(..info.count as usize)? else {
            return None;
        };
        let next = info.stride;
        if next == 0
            || decrement.source != 0
            || decrement.transfer_steps != 0
            || decrement.amount as u8 != u8::MAX
            || transfer.source != 0
            || transfer.dest != next
            || transfer.transfer_steps == 0
            || middle.iter().any(|effect| {
                matches!(effect.source, 0)
                    || effect.source == next
                    || (effect.transfer_steps != 0 && (effect.dest == 0 || effect.dest == next))
            })
        {
            return None;
        }
        let transfer_steps = i32::try_from(transfer.transfer_steps).ok()?;
        Some((
            Self {
                transfer_steps,
                lanes: &[],
            },
            middle,
        ))
    }

    /// Peel off a suffix only when no other effect reads or writes either
    /// endpoint. The caller already excluded the control and any packed word.
    pub(super) fn split_scalars(
        &mut self,
        stride: i32,
        body: &'a [WalkEffect],
    ) -> &'a [WalkEffect] {
        let count = body
            .iter()
            .rev()
            .take(2)
            .take_while(|lane| {
                lane.transfer_steps == self.transfer_steps as u64
                    && lane.source.checked_add(stride) == Some(lane.dest)
            })
            .count();
        let (rest, lanes) = body.split_at(body.len() - count);
        for (i, lane) in lanes.iter().enumerate() {
            let touches = |off| off == lane.source || off == lane.dest;
            if body[..rest.len() + i].iter().any(|other| {
                touches(other.source) || (other.transfer_steps != 0 && touches(other.dest))
            }) {
                return body;
            }
        }
        self.lanes = lanes;
        rest
    }

    /// Load the initial control byte and set ZF for the first iteration test.
    pub(super) fn emit_entry(&self, e: &mut Emitter) {
        e.emit(&[0x47, 0x0f, 0xb6, 0x04, 0x2c]); // movzx r8d, byte [r12+r13]
        e.emit(&[0x45, 0x85, 0xc0]); // test r8d, r8d
    }

    /// Initialize the shared count and seed the carries after the first guard.
    pub(super) fn emit_start(&self, e: &mut Emitter) {
        e.emit(&[0x31, 0xc9]); // xor ecx, ecx
        if let Some(first) = self.lanes.first() {
            e.idx_off(&[0x45, 0x0f, 0xb6, 0x0c], first.source, None); // movzx r9d, byte [src]
        }
        if let Some(second) = self.lanes.get(1) {
            e.movzx_edi_r12_rdx_off(second.source);
        }
    }

    /// The guarded body starts with a nonzero control byte and RDX = R13.
    /// Add the original byte values to RCX before accumulating the next
    /// destinations modulo 256. All three registers retain zero high bits.
    pub(super) fn emit_iteration(&self, e: &mut Emitter) {
        e.store_imm8_r12_rdx_off(0, 0);
        e.emit(&[0x41, 0xff, 0xc8]); // dec r8d
        if let Some(first) = self.lanes.first() {
            e.emit(&[0x43, 0x8d, 0x04, 0x08]); // lea eax, [r8+r9]
            if let Some(second) = self.lanes.get(1) {
                e.emit(&[0x01, 0xf8]); // add eax, edi
                e.idx_off(&[0x41, 0x02, 0x3c], second.dest, None); // add dil, [dst]
                e.store_imm8_r12_rdx_off(second.source, 0);
            }
            e.emit(&[0x48, 0x01, 0xc1]); // add rcx, rax
            e.idx_off(&[0x45, 0x02, 0x0c], first.dest, None); // add r9b, [dst]
            e.store_imm8_r12_rdx_off(first.source, 0);
        } else {
            e.emit(&[0x4c, 0x01, 0xc1]); // add rcx, r8
        }
    }

    /// Advance the carry, with ZF set by the addition modulo 256. The last
    /// iteration's checked footprint includes the new R13.
    pub(super) fn emit_next(&self, e: &mut Emitter) {
        e.emit(&[0x47, 0x02, 0x04, 0x2c]); // add r8b, [r12+r13]
    }

    /// RDX and R13 address the next iteration. Restore pending bytes there
    /// and set ZF for the completion or retry test after charging the work.
    pub(super) fn emit_finish(&self, e: &mut Emitter) {
        if let Some(first) = self.lanes.first() {
            e.idx_off(&[0x45, 0x88, 0x0c], first.source, None); // mov [src], r9b
        }
        if let Some(second) = self.lanes.get(1) {
            e.idx_off(&[0x41, 0x88, 0x3c], second.source, None); // mov [src], dil
        }
        e.emit(&[0x48, 0x69, 0xc1]); // imul rax, rcx, transfer_steps
        e.i32(self.transfer_steps);
        e.emit(&[0x49, 0x01, 0xc6]); // add r14, rax
        e.emit(&[0x47, 0x88, 0x04, 0x2c]); // mov [r12+r13], r8b
        e.emit(&[0x45, 0x85, 0xc0]); // test r8d, r8d
    }
}
