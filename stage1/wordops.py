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
        """Compare two preserved bytes with an initial borrow of zero."""
        assert out not in T and len(T) >= 4
        left, flag, join, right = T[:4]
        self.clear(out).clear(left).clear(right).clear(flag)
        self.ncopy(a, left, flag).ncopy(b, right, flag)
        return self.update_borrow(left, flag, join, right, out)

    # ==================== 32-bit runtime add / subtract ====================
    def w_add_var(self, dst: list[int], src: list[int], T: list[int],
                  keep_src: bool = True, carry_out: int | None = None,
                  *, subtract: bool = False) -> "BF":
        """Add or subtract equal-length byte vectors using six scratch cells.

        Compare the final wrapped sum with the original byte. A smaller sum
        means carry, a larger sum means no carry. Equality means the addend
        plus carry was 0 or 256, so the incoming carry already has the right
        value. Subtraction uses the reverse comparison for borrow.

        The source is consumed unless keep_src. The optional carry or borrow
        output must be separate from the operands and scratch cells.
        """
        left, flag, join, right, carry, copy = T[:6]
        old, result = (left, right) if subtract else (right, left)
        consume = self.b_sub if subtract else self.b_add
        for cell in T:
            self.clear(cell)
        for j, (a, b) in enumerate(zip(dst, src, strict=True)):
            need_carry = j + 1 < len(dst) or carry_out is not None
            if need_carry:
                self.ncopy(a, old, flag)
            if a == b:
                self.ncopy(a, copy, flag)
                consume(a, copy)
            elif keep_src:
                self.ncopy(b, a, flag, subtract=subtract)
            else:
                consume(a, b)
            if not need_carry:
                consume(a, carry)
                break
            if j:
                self.ncopy(carry, a, flag, subtract=subtract)
            self.ncopy(a, result, flag)
            self.update_borrow(left, flag, join, right, carry)
        if carry_out is not None:
            self.clear(carry_out).move_val(carry, carry_out)
        return self

    def w_copy_keep(self, dst: list[int], src: list[int], T: list[int]) -> "BF":
        """dst = src (src preserved)."""
        for j in range(NBYTES):
            self.clear(dst[j])
            self.ncopy(src[j], dst[j], T[0])
        return self

    # ==================== Constant shifts ====================
    def w_shl_const(self, w: list[int], n: int, T: list[int]) -> "BF":
        """Shift a word left, excluding vacated low bytes from bit shifts."""
        whole, rest = divmod(n & 31, 8)
        if whole:
            for j in range(len(w) - 1, -1, -1):
                self.clear(w[j])
                if j >= whole:
                    self.move_val(w[j - whole], w[j])
        for _ in range(rest):
            self._shl1(w[whole:], T)
        return self

    def w_shr_const(self, w: list[int], n: int, T: list[int]) -> "BF":
        """Logical right shift, with zero extension."""
        return self._shift_right(w, n, T, False)

    def w_sar_const(self, w: list[int], n: int, T: list[int]) -> "BF":
        """Arithmetic right shift, with sign extension."""
        return self._shift_right(w, n, T, True)

    def _shift_right(self, w: list[int], n: int, T: list[int], signed: bool) -> "BF":
        """Move whole bytes first and fill all vacated sign bits in one pass."""
        whole, rest = divmod(n & 31, 8)
        if not whole and not rest:
            return self
        live = len(w) - whole
        sign = T[2]
        if signed:
            self._byte_msb(w[-1], sign, T)
        if whole:
            for j, cell in enumerate(w):
                self.clear(cell)
                if j < live:
                    self.move_val(w[j + whole], cell)
        for _ in range(rest):
            self._shr1(w[:live], T)
        if signed:
            self.loop(sign).dec(sign)
            if rest:
                self.add(w[live - 1], -(1 << (8 - rest)))
            for cell in w[live:]:
                self.dec(cell)
            self.endloop(sign)
        return self

    def _shl1(self, w: list[int], T: list[int]) -> None:
        """Double bytes high to low so each carry enters an already shifted byte."""
        value, msb = T[:2]
        for j in range(len(w) - 1, -1, -1):
            self.clear(value).move_val(w[j], value)
            if j + 1 < len(w):
                self._byte_msb(value, msb, T)
                self.move_val(msb, w[j + 1])
            self.loop(value).dec(value).add(w[j], 2).endloop(value)

    def _shr1(self, w: list[int], T: list[int], low_bit: int | None = None) -> None:
        """Feed each remainder to the preceding byte, optionally saving bit zero."""
        bit = T[1]
        for j, cell in enumerate(w):
            self._div2(cell, T, remainder=bit if j else low_bit)
            if j:
                self.loop(bit).dec(bit).add(w[j - 1], 128).endloop(bit)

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
        work, flag, join, _, temp = T[5:10]
        if (flag, join) == (work + 1, work + 2):
            self.clear(work).move_val(a, work)
            odd = remainder if remainder is not None else temp
            # Moving a into work makes a available for the quotient.
            self.halve_byte(work, flag, join, a, odd)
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
                     T: list[int], *, low: list[int] | None = None) -> "BF":
        """Compute the unsigned high word and optionally the low word of a * b.

        Process a from the least significant bit. After i bits the accumulator
        is floor((a mod 2**i) * b / 2**i). A round adds b for a set bit and
        shifts the 33-bit sum right. Each shifted-out bit is final. When
        both words are needed it replaces the consumed multiplier bit in
        q[0] from the top. Rotate the finished byte to the back after eight
        rounds. Four rotations leave q in little-endian order. Both inputs
        are snapshotted before writing either of the two distinct outputs.
        """
        assert len(T) >= 38
        q, acc, rhs, work = T[:4], T[4:8], T[8:12], T[12:23]
        carry, bit, count, remaining = T[34:38]
        self.clear(work[0])
        self.w_copy(q, a, work[0])
        self.w_copy(rhs, b, work[0])
        self.w_set_const(acc, 0)
        self.setv(remaining, NBYTES)
        self.loop(remaining).dec(remaining)
        self.setv(count, 8)
        self.loop(count).dec(count)
        self._div2(q[0], work, remainder=bit)
        self.clear(carry)
        self.loop(bit).dec(bit)
        self.w_add_var(acc, rhs, work[:6], carry_out=carry)
        self.endloop(bit)
        self._shr1(acc, work, low_bit=bit if low is not None else None)
        if low is not None:
            self.loop(bit).dec(bit).add(q[0], 128).endloop(bit)
        self.loop(carry).dec(carry).add(acc[-1], 128).endloop(carry)
        self.endloop(count)
        if low is not None:
            self.move_val(q[0], bit)
        for j in range(1, NBYTES):
            self.move_val(q[j], q[j - 1])
        if low is not None:
            self.move_val(bit, q[-1])
        self.endloop(remaining)
        for dst, src in zip(out, acc):
            self.clear(dst).move_val(src, dst)
        if low is not None:
            for dst, src in zip(low, q):
                self.clear(dst).move_val(src, dst)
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
        self.w_add_var(rem, neg_b, work[:6], keep_src=True)
        self.inc(q[0])
        self.at(cond).raw("]")
        self.at(count).raw("]")
        self.w_copy(out, rem if remainder else q, work[0])
        for cell in T:
            self.clear(cell)
        return self
