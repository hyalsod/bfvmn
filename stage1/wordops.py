#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""General 32-bit word operations with two runtime operands.

bytebf.py covers operations against compile-time constants (adding a constant,
static masks, shifts by constants). Lowering RV32I also needs
`dst = dst OP src` where both operands are register values; this module
implements those operations on the 4-byte representation:

- byte comparison (`lt_var`) and copy helpers (`w_copy_keep`);
- 32-bit add with carry (`w_add_var`);
- shifts by a constant (`w_shl_const`, `w_shr_const`, `w_sar_const`);
- unsigned high product (`w_mul_hi_var`) and division/remainder
  (`w_divmod_var`);
- internal helpers for single-bit shifts and halving used by the above.

All methods take explicit scratch cell lists `T`; the macro clears every cell
it uses, so callers must not overlap live values with `T`. The exact scratch
sizes are documented on each method. For the byte-carry rule and cost model
see ../LOWERING.md.
"""

from __future__ import annotations

from bfcore import BF

NBYTES = 4


class WordOpsMixin:
    """Mixin for bytebf.ByteBF; `w` is [b0,b1,b2,b3] (little-endian)."""

    # ==================== Runtime byte compare ====================
    def lt_var(self, a: int, b: int, out: int, T: list[int]) -> "BF":
        """Compare two bytes, consuming temporary copies until one reaches zero."""
        assert out not in T and len(T) >= 4
        if T[1:3] == [T[0] + 1, T[0] + 2]:
            ua, flag, join, ub = T[:4]
            self.clear(out).clear(ua).clear(ub).clear(flag)
            self.ncopy(a, ua, flag).ncopy(b, ub, flag)
            self.decrement_pair(ua, flag, join, ub, out, 1)
            self.clear(ua)
            return self
        ua, ub, wf, h = T[0], T[1], T[2], T[3]
        self.clear(out)
        self.clear(ua)
        self.ncopy(a, ua, h)
        self.clear(ub)
        self.ncopy(b, ub, h)
        self.at(ub).raw("[")
        self.dec(ub)
        self.iszero(ua, wf, h)
        self.at(wf).raw("[")
        self.dec(wf)
        self.setv(out, 1)
        self.clear(ub)
        self.at(wf).raw("]")
        self.dec(ua)
        self.at(ub).raw("]")
        self.clear(ua)
        self.clear(ub)
        self.clear(wf)
        self.clear(h)
        return self

    # ==================== 32-bit runtime add / subtract ====================
    def w_add_var(self, dst: list[int], src: list[int], T: list[int],
                  keep_src: bool = True) -> "BF":
        """dst = (dst + src) mod 2^32; src preserved iff keep_src.

        For bytes a, b, `t = (a+b) mod 256 < a` holds exactly when a+b
        overflows (for b in 1..255); the cin addition is tested the same way
        and both carries are OR-ed.
        """
        cin, old, copy, c1, c2, sp = T[:6]
        LT = T[7:11]

        self.clear(cin)
        for j in range(NBYTES):
            a = dst[j]
            b = src[j]
            # ---- Step 1: a += b, carry1 = (new a < old a) ----
            if j < NBYTES - 1:
                self.clear(old)
                self.ncopy(a, old, sp)
            if keep_src and a != b:
                self.ncopy(b, a, sp)
            elif keep_src:
                self.clear(copy)
                self.ncopy(b, copy, sp)
                self.b_add(a, copy)
            else:
                self.b_add(a, b)
            if j == NBYTES - 1:
                self.b_add(a, cin)
                break
            self.lt_var(a, old, c1, LT)
            if j:
                self.loop(cin).dec(cin).inc(a)
                self.iszero(a, c2, sp)
                self.loop(c2).dec(c2).setv(c1, 1).endloop(c2)
                self.endloop(cin)
            self.move_val(c1, cin)
        self.clear(cin)                     # drop carry out of the top byte (mod 2^32)
        for t in T:
            self.clear(t)
        return self

    def w_copy_keep(self, dst: list[int], src: list[int], T: list[int]) -> "BF":
        """dst = src (src preserved)."""
        for j in range(NBYTES):
            self.clear(dst[j])
            self.ncopy(src[j], dst[j], T[0])
        return self

    # ==================== Constant shifts ====================
    def w_shl_const(self, w: list[int], n: int, T: list[int]) -> "BF":
        """w <<= n (n = 0..31), high bits discarded.

        Moves whole bytes first, then shifts the remaining bits.
        """
        whole, rest = divmod(n & 31, 8)
        if whole:
            for j in range(NBYTES - 1, -1, -1):
                self.clear(w[j])
                if j >= whole:
                    self.move_val(w[j - whole], w[j])
        for _ in range(rest):
            self._shl1(w, T)
        return self

    def w_shr_const(self, w: list[int], n: int, T: list[int]) -> "BF":
        """w >>= n (logical right shift)."""
        whole, rest = divmod(n & 31, 8)
        if whole:
            for j in range(NBYTES):
                self.clear(w[j])
                if j + whole < NBYTES:
                    self.move_val(w[j + whole], w[j])
        for _ in range(rest):
            self._shr1(w, T, arith=False)
        return self

    def w_sar_const(self, w: list[int], n: int, T: list[int]) -> "BF":
        """w >>= n (arithmetic right shift, sign preserved)."""
        for _ in range(n & 31):
            self._shr1(w, T, arith=True)
        return self

    def _shl1(self, w: list[int], T: list[int]) -> "BF":
        """Shift left by 1 bit: byte = (byte * 2) & 0xFF plus the previous MSB.

        b_add(w[j], w[j]) would consume its own source: source == destination
        emits `[-+]`, a net zero that loops forever. Copy to a temp first.
        """
        carry = T[0]        # MSB shifted out of the previous byte (0/1)
        msb = T[1]
        dbl = T[2]          # copy of this byte (for *2)
        self.clear(carry)
        for j in range(NBYTES):
            self._byte_msb(w[j], msb, T)      # msb = MSB of w[j] (0/1)
            # ---- w[j] = (w[j] * 2 + carry) mod 256 ----
            self.clear(dbl)
            self.ncopy(w[j], dbl, T[3])       # dbl = w[j]
            self.b_add(w[j], dbl)             # w[j] = w[j] + dbl = 2*w[j]
            self.b_add(w[j], carry)           # add the 0/1 carry (carry is consumed)
            self.clear(carry)
            self.move_val(msb, carry)         # this MSB becomes the next byte's carry
        self.clear(carry)
        self.clear(msb)
        self.clear(dbl)
        return self

    def _shr1(self, w: list[int], T: list[int], arith: bool) -> "BF":
        """Shift right by 1 bit; arith fills the MSB with the sign bit.

        Bytes are processed high to low because each byte receives the LSB
        shifted out of the next higher byte. The original sign bit is saved
        up front (w[3] changes during shifting); `save` lives in T[10] to
        avoid the T[5..9] cells used by _byte_msb/_byte_lsb.
        """
        cs = T[0]
        lsb = T[1]
        sign = T[2]
        save = T[10]     # holds the sign bit; avoids T[5..9] used by _byte_msb/_byte_lsb
        self.clear(cs)
        self.clear(save)
        if arith:
            self._byte_msb(w[NBYTES - 1], sign, T)
            self.move_val(sign, save)               # save = sign bit
        for j in range(NBYTES - 1, -1, -1):
            self._div2(w[j], T, remainder=lsb)
            self.clear(T[3])
            self.ncopy(cs, T[3], T[4])
            self.at(T[3]).raw("[")
            self.dec(T[3])
            self.add(w[j], 128)
            self.at(T[3]).raw("]")
            self.clear(T[3])
            self.clear(cs)
            self.move_val(lsb, cs)
        self.clear(cs)
        if arith:
            self.clear(T[3])
            self.ncopy(save, T[3], T[4])
            self.at(T[3]).raw("[")
            self.dec(T[3])
            self.add(w[NBYTES - 1], 128)
            self.at(T[3]).raw("]")
            self.clear(T[3])
        self.clear(save)
        self.clear(sign)
        self.clear(lsb)
        return self

    def _byte_msb(self, a: int, out: int, T: list[int]) -> "BF":
        """out = MSB of a (0/1); a preserved. Uses ge_const(a, 128), O(256)."""
        self.ge_const(a, 128, out, [T[5], T[6], T[7], T[8]])
        return self

    def _byte_lsb(self, a: int, out: int, T: list[int]) -> "BF":
        """out = LSB of a (0/1); a preserved.

        Complement-swap: decrement n while swapping (p, q), exactly one of
        which is 1. After n decrements p == 1 iff n is even, so the LSB is q.
        """
        n, p, q, tmp = T[5], T[6], T[7], T[8]
        self.clear(n)
        self.ncopy(a, n, T[9])
        self.clear(p)
        self.clear(q)
        self.setv(p, 1)
        self.at(n).raw("[")
        self.dec(n)
        self.clear(tmp)
        self.move_val(p, tmp)
        self.move_val(q, p)
        self.move_val(tmp, q)
        self.at(n).raw("]")
        self.clear(out)
        self.move_val(q, out)
        self.clear(n)
        self.clear(p)
        self.clear(tmp)
        return self

    def _div2(self, a: int, T: list[int], remainder: int | None = None) -> "BF":
        """a //= 2 in place, O(a), branchless.

        A nested `a[ a- a[ a- cnt+ ] ]` decrements a all the way to 0 in the
        inner loop. Instead keep (p, q) with exactly one set: per decrement
        swap them and increment cnt when p == 1 (even count of decrements).
        """
        work, flag, join, half, temp = T[5:10]
        if (flag, join) == (work + 1, work + 2):
            self.clear(work).move_val(a, work)
            odd = remainder if remainder is not None else temp
            self.halve_byte(work, flag, join, half, odd)
            self.move_val(half, a)
            if remainder is None:
                self.clear(odd)
            return self
        if remainder is not None:
            self._byte_lsb(a, remainder, T)
        n = a
        p, q, cnt, tmp = T[5], T[6], T[7], T[8]
        self.clear(p)
        self.clear(q)
        self.clear(cnt)
        self.setv(p, 1)                  # (p,q) = (1,0)
        self.at(n).raw("[")
        self.dec(n)
        # swap(p, q)
        self.clear(tmp)
        self.move_val(p, tmp)
        self.move_val(q, p)
        self.move_val(tmp, q)
        # if p: cnt += 1   (p == 1 means an even number of decrements so far)
        self.clear(tmp)
        self.ncopy(p, tmp, T[9])
        self.at(tmp).raw("[")
        self.dec(tmp)
        self.inc(cnt)
        self.at(tmp).raw("]")
        self.clear(tmp)
        self.at(n).raw("]")
        self.clear(p)
        self.clear(q)
        self.clear(tmp)
        self.move_val(cnt, a)
        return self

    def w_mul_hi_var(self, a: list[int], b: list[int], out: list[int],
                     T: list[int]) -> "BF":
        """out = high32(a * b), unsigned. T needs 38 private byte cells.

        A:Q holds the 64-bit product under construction. Each round adds b
        to A when Q's low bit is set, then shifts the 65-bit carry:A:Q right.
        Inputs remain intact until the final copy, including when out aliases one.
        """
        assert len(T) >= 38
        q, acc, old, work = T[:4], T[4:8], T[8:12], T[12:34]
        carry, bit, count, low = T[34:38]
        self.w_copy(q, a, work[0])
        self.w_set_const(acc, 0)
        self.setv(count, 32)
        self.at(count).raw("[")
        self.dec(count)
        self.clear(carry)
        self._byte_lsb(q[0], bit, work[:10])
        self.at(bit).raw("[")
        self.dec(bit)
        self.w_copy(old, acc, work[0])
        self.w_add_var(acc, b, work, keep_src=True)
        self.w_lt_var(acc, old, old, work)
        self.move_val(old[0], carry)
        self.at(bit).raw("]")
        self._byte_lsb(acc[0], low, work[:10])
        self.w_shr_const(acc, 1, work)
        self.at(carry).raw("[")
        self.dec(carry)
        self.add(acc[3], 128)
        self.at(carry).raw("]")
        self.w_shr_const(q, 1, work)
        self.at(low).raw("[")
        self.dec(low)
        self.add(q[3], 128)
        self.at(low).raw("]")
        self.at(count).raw("]")
        self.w_copy(out, acc, work[0])
        for cell in T:
            self.clear(cell)
        return self

    def w_divmod_var(self, a: list[int], b: list[int], out: list[int],
                     T: list[int], remainder: bool = False) -> "BF":
        """Unsigned restoring division; T needs 42 private byte cells.

        The extra carry keeps the shifted remainder at 33 bits. For b == 0
        every quotient bit is set and the remainder is the original dividend.
        """
        assert len(T) >= 42
        q, rem, flag, work = T[:4], T[4:8], T[8:12], T[12:34]
        carry, bit, count, cond, neg_b = T[34], T[35], T[36], T[37], T[38:42]
        self.w_copy(q, a, work[0])
        self.w_set_const(rem, 0)
        self.w_copy(neg_b, b, work[0])
        for byte in neg_b:
            self.setv(work[0], 255)
            self.b_sub(work[0], byte)
            self.move_val(work[0], byte)
        self.w_inc(neg_b, work)
        self.setv(count, 32)
        self.at(count).raw("[")
        self.dec(count)
        self._byte_msb(q[3], bit, work[:10])
        self._byte_msb(rem[3], carry, work[:10])
        self.w_shl_const(q, 1, work)
        self.w_shl_const(rem, 1, work)
        self.at(bit).raw("[")
        self.dec(bit)
        self.inc(rem[0])
        self.at(bit).raw("]")
        self.w_lt_var(rem, b, flag, work)
        self.at(carry).raw("[")
        self.dec(carry)
        self.clear(flag[0])
        self.at(carry).raw("]")
        self.iszero(flag[0], cond, work[0])
        self.at(cond).raw("[")
        self.dec(cond)
        self.w_add_var(rem, neg_b, work, keep_src=True)
        self.inc(q[0])
        self.at(cond).raw("]")
        self.at(count).raw("]")
        self.w_copy(out, rem if remainder else q, work[0])
        for cell in T:
            self.clear(cell)
        return self
