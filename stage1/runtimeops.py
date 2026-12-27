#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Runtime bitwise, shift and compare operations with two runtime operands.

BF cells are 8 bits with no bitwise instructions, so `a OP b` is computed by
splitting both operands into 8 bits (0/1 cells), combining bit by bit and
recombining the result. With contiguous scratch, repeated halving consumes
pairs of units and records each remainder. A complement-swap loop handles
noncontiguous scratch.

All operations take explicit scratch cell lists `T` and clear them before and
after use. `byte_to_bits` needs 6 scratch cells, `byte_bitop` needs 26; the
polyfill's fixed scratch layout is defined in s1_to_bf.py. See ../LOWERING.md
for costs and the scratch map.
"""

from __future__ import annotations

from bfcore import BF

NBYTES = 4


class RuntimeOpsMixin:
    """Mixin for bytebf.ByteBF (or a composed class)."""

    # ==================== Bit split / combine ====================
    def byte_to_bits(self, src: int, bits: list[int], T: list[int]) -> "BF":
        """Split the low 8 bits of src into bits[0..7] (0/1, LSB first); src preserved.

        T needs 6 free cells: [0]=n [1]=p [2]=q [3]=half [4]=tmp [5]=spare.
        """
        assert len(T) >= 6 and len(set(T)) >= 6
        n, p, q, half, tmp, sp = T[0], T[1], T[2], T[3], T[4], T[5]
        if (p, q) == (n + 1, n + 2):
            self.clear(n).clear(sp).ncopy(src, n, sp)
            for bit in bits:
                self.halve_byte(n, p, q, half, bit)
                self.move_val(half, n)
            return self
        for i in range(8):
            self.clear(bits[i])
        self.clear(n)
        self.ncopy(src, n, sp)
        for i in range(8):
            self.clear(p)
            self.clear(q)
            self.setv(p, 1)                  # (p,q) = (1,0)
            self.clear(half)
            self.at(n).raw("[")
            self.dec(n)
            # ---- swap(p, q) ----
            self.clear(tmp)
            self.move_val(p, tmp)
            self.move_val(q, p)
            self.move_val(tmp, q)
            # p==1 <=> even number of decrements => a pair completed => half += 1
            self.clear(tmp)
            self.ncopy(p, tmp, sp)
            self.at(tmp).raw("[")
            self.dec(tmp)
            self.inc(half)
            self.at(tmp).raw("]")
            self.at(n).raw("]")
            # LSB = q (q == 1 when n is odd)
            self.clear(bits[i])
            self.move_val(q, bits[i])
            self.clear(p)
            self.clear(n)
            self.move_val(half, n)
        self.clear(n)
        self.clear(p)
        self.clear(q)
        self.clear(half)
        self.clear(tmp)
        self.clear(sp)
        return self

    def bits_to_byte(self, bits: list[int], out: int, T: list[int]) -> "BF":
        """out = sum of bits[i] * 2^i; bits preserved."""
        assert len(T) >= 2
        h1, h2 = T[0], T[1]
        self.clear(out)
        for i in range(8):
            self.clear(h1)
            self.ncopy(bits[i], h1, h2)
            self.at(h1).raw("[")
            self.dec(h1)
            self.b_add_val(out, 1 << i)
            self.at(h1).raw("]")
        self.clear(h1)
        self.clear(h2)
        return self

    def b_add_val(self, a: int, v: int) -> "BF":
        """a += v for compile-time constant v (mod 256)."""
        if v:
            self.at(a)
            self.raw("+" * (v & 0xFF))
        return self

    # ==================== Byte bitwise ops (runtime) ====================
    def byte_bitop(self, a: int, b: int, out: int, kind: str,
                   T: list[int]) -> "BF":
        """Combine byte copies destructively while preserving both input bytes.

        Consume x and y directly into the output, using each bit's weight.
        For XOR, a set x contributes its weight and consumes a matching y
        to cancel it. Only an unmatched y can then contribute separately.
        """
        assert len(T) >= 26 and out not in T
        left, right = T[:8], T[8:16]
        self.byte_to_bits(a, left, T[16:22])
        self.byte_to_bits(b, right, T[16:22])
        self.clear(out)
        for i, (x, y) in enumerate(zip(left, right)):
            weight = 1 << i
            self.loop(x).dec(x)
            if kind == "and":
                self.loop(y).dec(y).add(out, weight).endloop(y)
                self.endloop(x).clear(y)
                continue
            if kind == "or":
                self.setv(y, 1)
            else:
                self.add(out, weight)
                self.loop(y).dec(y).add(out, -weight).endloop(y)
            self.endloop(x)
            self.loop(y).dec(y).add(out, weight).endloop(y)
        for t in T[16:]:
            self.clear(t)
        return self

    # ==================== 32-bit bitwise ops ====================
    def w_bitop(self, dst: list[int], src: list[int], kind: str,
                T: list[int], out: int) -> "BF":
        """dst = dst OP src (32-bit, runtime); src preserved.

        `out` must not appear in T: byte_bitop clears every cell of T on exit.
        """
        assert len(T) >= 26, f"byte_bitop 需要 26 个临时格，得到 {len(T)}"
        assert out not in T, "w_bitop 的 out 不能出现在临时格表里"
        for j in range(NBYTES):
            self.byte_bitop(dst[j], src[j], out, kind, T)
            self.clear(dst[j])
            self.move_val(out, dst[j])
        self.clear(out)
        return self

# ==================== 32-bit compare (runtime) ====================
    def w_lt_var(self, a: list[int], b: list[int], out: list[int],
                 T: list[int]) -> "BF":
        """Compare preserved words by propagating the borrow from low to high.

        Only the final borrow is written to out, so either input may alias it.
        Each paired decrement consumes the two scratch copies for reuse.
        """
        left, flag, join, right, borrow = T[:5]
        self.clear(left).clear(flag).clear(right).clear(borrow)
        for x, y in zip(a, b, strict=True):
            self.ncopy(x, left, flag).ncopy(y, right, flag)
            self.update_borrow(left, flag, join, right, borrow)
        self.w_set_const(out, 0).move_val(borrow, out[0])
        return self

    # ==================== 32-bit mul / div / rem (runtime) ====================
    def w_mul_var(self, a: list[int], b: list[int], out: list[int],
                  T: list[int]) -> "BF":
        """Compute low32(a * b) a byte at a time, preserving both inputs.

        Byte j contributes only to accumulator bytes j..3. Restart the
        multiplicand at that offset for each byte, so a zero multiplier
        byte and its leading zero bits need no shift or addition rounds.
        """
        assert len(T) >= 32 and out[0] not in T
        shifted, acc, work = T[:4], T[4:8], T[8:19]
        pending, bit, tmp = T[29:32]
        self.w_set_const(acc, 0)
        for j, byte in enumerate(b):
            part = shifted[:NBYTES - j]
            self.clear(pending).ncopy(byte, pending, tmp)
            for dst, src in zip(part, a):
                self.clear(dst).ncopy(src, dst, tmp)
            self.loop(pending)
            self._div2(pending, work, remainder=bit)
            self.loop(bit).dec(bit)
            self.w_add_var(acc[j:], part, work[:6])
            self.endloop(bit)
            self._shl1(part, work)
            self.endloop(pending)
        self.w_copy(out, acc, tmp)
        for cell in T:
            self.clear(cell)
        return self

    def _get_bit32(self, w: list[int], i: int, out: int, T: list[int]) -> "BF":
        """out = bit i of w (0/1); w preserved. Byte j = i//8, bit b = i%8."""
        j, b = i // 8, i % 8
        assert len(T) >= 10, f"_get_bit32 需要 10 个临时格，得到 {len(T)}"
        t, sp = T[0], T[1]
        self.clear(t)
        self.ncopy(w[j], t, sp)
        for _ in range(b):
            self._div2(t, T)
        # take the LSB
        self.clear(out)
        odd, q = T[2], T[3]
        self.clear(odd)
        self.clear(q)
        self.setv(odd, 1)                   # (odd,q) = (1,0)
        self.at(t).raw("[")
        self.dec(t)
        self.clear(T[4])
        self.move_val(odd, T[4])
        self.move_val(q, odd)
        self.move_val(T[4], q)
        self.at(t).raw("]")
        self.move_val(q, out)
        self.clear(t)
        self.clear(odd)
        self.clear(T[4])
        return self
