#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Runtime bitwise, shift and compare operations with two runtime operands.

BF cells are 8 bits with no bitwise instructions, so `a OP b` is computed by
splitting both operands into 8 bits (0/1 cells), combining bit by bit and
recombining the result. Bit extraction uses a complement-swap loop: keep a
pair (p, q) with exactly one cell set, decrement n and swap p/q on each step;
after n steps p == 1 iff n is even, which gives the next bit of the quotient
during repeated halving.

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
        """out = a OP b (OP in and/or/xor); a, b preserved.

        Splits a and b with byte_to_bits, combines bit by bit into res, then
        recombines with bits_to_byte. T needs 26 cells:
        ba(8) + bb(8) + res(8) + 2 temps.
        """
        assert len(T) >= 26, f"byte_bitop 需要 26 个临时格，得到 {len(T)}"
        ba = T[0:8]
        bb_ = T[8:16]
        res = T[16:24]
        tmp = T[24:26]
        self.byte_to_bits(a, ba, T[16:22])
        self.byte_to_bits(b, bb_, T[16:22])
        for i in range(8):
            self.clear(res[i])
            if kind == "and":
                self._bit_and2(ba[i], bb_[i], res[i], tmp[0], tmp[1])
            elif kind == "or":
                self._bit_or2(ba[i], bb_[i], res[i], tmp[0], tmp[1])
            else:
                self._bit_xor2(ba[i], bb_[i], res[i], tmp[0], tmp[1])
        self.bits_to_byte(res, out, tmp)
        for t in T:
            self.clear(t)
        return self

    def _bit_and2(self, x: int, y: int, out: int, sp: int, sp2: int) -> "BF":
        """out = x & y for x, y in {0,1}; x, y preserved.

        `x & y = (y == 1) ? x : 0`, driven by a one-shot copy of y in sp.
        """
        assert len({x, y, out, sp, sp2}) == 5
        self.clear(out)
        self.clear(sp)
        self.ncopy(y, sp, out)          # sp = y (out used as tmp, then cleared)
        self.clear(out)
        self.at(sp).raw("[")
        self.dec(sp)
        self.clear(sp2)
        self.ncopy(x, out, sp2)         # out += x
        self.at(sp).raw("]")
        self.clear(sp)
        self.clear(sp2)
        return self

    def _bit_or2(self, x: int, y: int, out: int, sp: int, sp2: int) -> "BF":
        """out = x | y (0/1); x, y preserved."""
        assert len({x, y, out, sp, sp2}) == 5
        self.clear(out)
        # 1) copy y into its own cell sp (sp2 as tmp)
        self.clear(sp)
        self.ncopy(y, sp, sp2)          # sp = y
        # 2) copy x into out (sp2 as tmp; ncopy already cleared it)
        self.clear(out)
        self.ncopy(x, out, sp2)         # out = x
        # 3) if sp (i.e. y) is 1, out = 1
        self.at(sp).raw("[")
        self.dec(sp)
        self.setv(out, 1)
        self.at(sp).raw("]")
        self.clear(sp)
        self.clear(sp2)
        return self

    def _bit_xor2(self, x: int, y: int, out: int, sp: int, sp2: int) -> "BF":
        """out = x ^ y (0/1); x, y preserved. Identity: (x+y) - 2*(x&y)."""
        assert len({x, y, out, sp, sp2}) == 5
        self._bit_and2(x, y, sp, out, sp2)   # sp = x & y (out as temp)
        self.clear(out)
        self.clear(sp2)
        self.ncopy(x, out, sp2)              # out = x
        self.clear(sp2)
        self.ncopy(y, out, sp2)              # out = x + y  ∈ 0..2
        self.at(sp).raw("[")
        self.dec(sp)
        self.at(out).raw("-")
        self.at(out).raw("-")
        self.at(sp).raw("]")
        self.clear(sp)
        self.clear(sp2)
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
        """out = (a < b) ? 1 : 0 (32-bit unsigned); a, b preserved.

        Scans from the high byte down, tracking eq (all higher bytes equal)
        and lt (a < b already decided); if eq, lt |= (a[j] < b[j]) and
        eq = (a[j] == b[j]). The result goes to out[0], other bytes cleared.
        T needs 10 cells: eq/lt/g/ltf/sp plus 5 for the inner lt_var.
        """
        assert len(T) >= 10 and len(set(T)) == len(T)
        assert out[0] not in T, "w_lt_var 的 out 不能出现在临时格表里"
        eq, lt, g, ltf, sp = T[0], T[1], T[2], T[3], T[4]
        inner = T[5:10]
        self.setv(eq, 1)
        self.clear(lt)
        for j in range(3, -1, -1):
            # g = one-shot copy of eq
            self.clear(g)
            self.ncopy(eq, g, sp)
            self.at(g).raw("[")
            self.dec(g)
            # lt |= (a[j] < b[j])
            self.lt_var(a[j], b[j], ltf, inner)
            self.at(ltf).raw("[")
            self.dec(ltf)
            self.setv(lt, 1)
            self.at(ltf).raw("]")
            if j:
                # Equality of two bytes is equality of their modular difference to zero.
                self.clear(inner[0]).clear(inner[1])
                self.ncopy(a[j], inner[0], sp)
                self.ncopy(b[j], inner[1], sp)
                self.b_sub(inner[0], inner[1])
                self.iszero(inner[0], eq, sp)
                self.clear(inner[0])
            self.at(g).raw("]")
            self.clear(g)
        for j in range(4):
            self.clear(out[j])
        self.at(lt).raw("[")
        self.dec(lt)
        self.inc(out[0])
        self.at(lt).raw("]")
        self.clear(eq)
        self.clear(lt)
        self.clear(sp)
        return self
    # ==================== 32-bit mul / div / rem (runtime) ====================
    def w_mul_var(self, a: list[int], b: list[int], out: list[int],
                  T: list[int]) -> "BF":
        """out = (a * b) mod 2^32 (unsigned); a, b preserved.

        Shift-add: for each of the 32 bits of b (LSB first), add the shifted a
        to acc if the bit is set, then shift a left by 1; bits above 32 are
        dropped mod 2^32. T needs 32 cells: T[0:4]=sh (shifted a), T[4:8]=acc,
        T[8:30]=w_add_var temps (22), T[30]=bit, T[31]=spare.
        """
        assert len(T) >= 32, f"w_mul_var 需要 32 个临时格，得到 {len(T)}"
        assert out[0] not in T, "w_mul_var 的 out 不能出现在临时格表里"
        sh = T[0:4]
        acc = T[4:8]
        wt = T[8:30]
        bitf, sp = T[30], T[31]
        self.w_copy(sh, a, sp)              # sh = a
        for j in range(4):
            self.clear(acc[j])              # acc = 0
        count, pending = wt[20], wt[21]
        work = wt[:20]
        for byte in b:
            self.clear(pending).ncopy(byte, pending, sp)
            self.setv(count, 8)
            self.loop(count).dec(count)
            self._div2(pending, work, remainder=bitf)
            self.loop(bitf).dec(bitf)
            self.w_add_var(acc, sh, work, keep_src=True)
            self.endloop(bitf)
            self.w_shl_const(sh, 1, work)
            self.endloop(count)
        self.w_copy(out, acc, sp)
        for j in range(4):
            self.clear(acc[j])
            self.clear(sh[j])
        for t in T:
            self.clear(t)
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
