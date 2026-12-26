#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BF macro library for the 4 x 8-bit byte-channel representation.

A BF cell is already an 8-bit modulo-256 container, so a 32-bit stage1 word is
stored as 4 BF cells (little-endian), one byte per cell, instead of 32
bit-sliced cells. Byte arithmetic then uses the interpreter's built-in `+` and
`-` directly. The full rationale and cost comparison are in
../REPRESENTATION.md.

Every tape index `i` occupies one 64-cell slot:

    offset 0..3    tape 1 word at index i
    offset 4..7    tape 2 word at index i
    offset 8..11   tape 3 word at index i
    offset 12..47  arithmetic / logic scratch (36 cells)
    offset 48..63  bounded indirect word access (WALK, 16 cells)

    addr(i, tape t, byte j) = i*64 + t*4 + j
    scratch(i, s)           = i*64 + 12 + s      (0 <= s < 36)

Keeping the three tape words and scratch in the same slot means one slot base
addresses every operand, so the polyfill never moves between distant regions.

Scratch allocation constraints (see ../LOWERING.md):
- a byte-level bit operation splits two bytes into 16 one-bit cells, keeps 8
  result cells and a few temporaries: about 26 cells;
- a 32-bit runtime comparison needs several independent result cells in
  addition to its inner temporary;
- `w_*` macros clear every cell passed to them, so simultaneously used ranges
  must not overlap. Callers pass explicit scratch slices; constants at the top
  of s1_to_bf.py fix the layout used by the polyfill.

`w` parameters are always [b0, b1, b2, b3] (little-endian). Methods return
`self` so calls can be chained.
"""

from __future__ import annotations

from bfcore import BF, BFError

SLOT = 64
NBYTES = 4
TAPE_OFF = (0, 4, 8)
SCRATCH = 12
SCRATCH_N = 36
WALK = 48  # Dedicated cells for bounded indirect word access.


def addr(i: int, tape: int, byte: int = 0) -> int:
    return i * SLOT + TAPE_OFF[tape] + byte


def bytes_of(i: int, tape: int) -> list[int]:
    base = i * SLOT + TAPE_OFF[tape]
    return [base + b for b in range(NBYTES)]


def scratch(i: int, s: int) -> int:
    assert 0 <= s < SCRATCH_N, f"scratch 越界 {s}"
    return i * SLOT + SCRATCH + s


class ByteBF(BF):
    """Byte-channel 32-bit word macros; `w` is always [b0,b1,b2,b3] (little-endian)."""

    # ==================== Basics ====================
    def iszero(self, x: int, f: int, t: int) -> "BF":
        """f = (x == 0) ? 1 : 0; x preserved, t cleared. O(x)."""
        assert len({x, f, t}) == 3
        # Copy first, then test, so the move loop only adds/moves (easier to fold).
        self.clear(t).clear(f)
        self.ncopy(x, t, f)
        self.setv(f, 1)
        self.loop(t).clear(t).clear(f).endloop(t)
        return self

    def iszero_word(self, w: list[int], f: int, t: int, u: int) -> "BF":
        """f = 1 iff all 4 bytes of w are 0; w preserved."""
        self.setv(f, 1)
        for j in range(NBYTES):
            self.iszero(w[j], u, t)      # u = (w[j]==0)
            # f = f & u
            self.clear(t)
            self.move_val(f, t)          # t = f
            self.at(t).raw("[")
            self.dec(t)
            self.clear(f)
            self.ncopy(u, f, t)
            self.at(t).raw("]")
        return self

    def nonzero_flag(self, w: list[int], f: int, t: int, u: int) -> "BF":
        """f = 1 iff w is nonzero; w preserved."""
        self.iszero_word(w, f, t, u)
        self.clear(t)
        self.move_val(f, t)              # t = original f
        self.setv(f, 1)
        self.at(t).raw("[")
        self.dec(t)
        self.clear(f)
        self.at(t).raw("]")
        return self

    # ==================== Byte-level ====================
    def b_add(self, a: int, b: int) -> "BF":
        """a = (a + b) mod 256; b is consumed."""
        self.at(b).raw("[")
        self.dec(b)
        self.at(a).raw("+")
        self.at(b).raw("]")
        return self

    def b_sub(self, a: int, b: int) -> "BF":
        """a = (a - b) mod 256; b is consumed."""
        self.at(b).raw("[")
        self.dec(b)
        self.at(a).raw("-")
        self.at(b).raw("]")
        return self

    # ==================== Constants ====================
    def w_set_const(self, w: list[int], val: int) -> "BF":
        val &= 0xFFFFFFFF
        for j in range(NBYTES):
            self.setv(w[j], (val >> (8 * j)) & 0xFF)
        return self

    def w_copy(self, dst: list[int], src: list[int], t: int) -> "BF":
        """dst = src (src preserved).

        `t` is cleared by `ncopy` and must not be any byte cell of dst or src.
        """
        allc = set(dst) | set(src)
        if t in allc:
            raise BFError(f"w_copy 的临时格 {t} 与 dst/src 冲突")
        for j in range(NBYTES):
            self.clear(dst[j])
        for j in range(NBYTES):
            self.ncopy(src[j], dst[j], t)
        return self

    # ==================== Increment / decrement ====================
    def w_inc(self, w: list[int], T: list[int]) -> "BF":
        """w += 1 (mod 2^32) via a byte carry chain.

        The carry flag cannot also be the loop condition: the inner assignment
        would overwrite the outer test and lose the carry. Unroll serially:
            b0 += 1 ; c = iszero(b0)
            if c { b1 += 1 ; c = iszero(b1) } else c = 0
            if c { b2 += 1 ; c = iszero(b2) } else c = 0
            if c { b3 += 1 }
        """
        c, t, u = T[0], T[1], T[2]
        self.clear(c)
        self.inc(w[0])
        self.iszero(w[0], c, t)
        for j in range(1, NBYTES):
            self.clear(u)
            self.ncopy(c, u, t)          # u = c (c preserved)
            self.at(u).raw("[")
            self.dec(u)
            self.inc(w[j])
            self.iszero(w[j], c, t)
            self.at(u).raw("]")
        self.clear(c)
        self.clear(t)
        self.clear(u)
        return self

    def w_dec(self, w: list[int], T: list[int]) -> "BF":
        """w -= 1 (mod 2^32), byte borrow chain (mirror of w_inc)."""

        def borrow_of(byte_addr: int) -> None:
            self.clear(t)
            self.ncopy(byte_addr, t, u)
            self.inc(t)
            self.iszero(t, c, u)
            self.clear(t)

        c, t, u = T[0], T[1], T[2]
        self.clear(c)
        self.dec(w[0])
        borrow_of(w[0])
        for j in range(1, NBYTES):
            self.clear(u)
            self.ncopy(c, u, t)
            self.at(u).raw("[")
            self.dec(u)
            self.dec(w[j])
            borrow_of(w[j])
            self.at(u).raw("]")
        self.clear(c)
        self.clear(t)
        self.clear(u)
        return self

    def lt_const(self, a: int, d: int, out: int, T: list[int]) -> "BF":
        """out = (a < d) ? 1 : 0 for compile-time constant d (0..255); a preserved. O(256).

        Clears T[0..3] and out, so neither out nor a may appear in T.
        """
        assert out not in T, "lt_const 的 out 不能出现在临时格表里（会被清空）"
        assert a not in T, "lt_const 的 a 不能出现在临时格表里"
        assert len(T) >= 4 and len({T[0], T[1], T[2], T[3]}) == 4
        u, v, wf, h = T[0], T[1], T[2], T[3]
        self.clear(out)
        self.clear(u)
        self.ncopy(a, u, h)               # u = a
        self.clear(v)
        self.add(v, d & 0xFF)             # v = d
        self.at(v).raw("[")
        self.dec(v)
        self.iszero(u, wf, h)             # wf = (u == 0)
        self.at(wf).raw("[")
        self.dec(wf)
        self.setv(out, 1)
        self.at(wf).raw("]")
        self.dec(u)
        self.at(v).raw("]")
        self.clear(u)
        self.clear(v)
        self.clear(wf)
        self.clear(h)
        return self

    # ==================== Compare with constant ====================
    def ge_const(self, a: int, k: int, out: int, T: list[int]) -> "BF":
        """out = (a >= k) ? 1 : 0 for compile-time constant k (0..255); a preserved. O(256).

        Equivalent to NOT (a < k). Clears out and T[0..3].
        """
        assert out not in T and a not in T and len(T) >= 4
        if T[1:3] == [T[0] + 1, T[0] + 2]:
            u, flag, join, count = T[:4]
            self.setv(out, 1).clear(u).clear(flag)
            self.ncopy(a, u, flag).setv(count, k)
            self.decrement_pair(u, flag, join, count, out, 0)
            self.clear(u)
            return self
        u, v, wf, h = T[0], T[1], T[2], T[3]
        self.clear(out)
        self.clear(u)
        self.ncopy(a, u, h)               # u = a
        self.clear(v)
        self.add(v, k & 0xFF)             # v = k
        self.at(v).raw("[")
        self.dec(v)
        self.iszero(u, wf, h)             # wf = (u == 0)
        self.at(wf).raw("[")
        self.dec(wf)
        self.setv(out, 1)                 # u reached 0 first => a < k
        self.at(wf).raw("]")
        self.dec(u)
        self.at(v).raw("]")
        # Negate: out = 1 - out
        self.clear(h)
        self.move_val(out, h)
        self.setv(out, 1)
        self.at(h).raw("[")
        self.dec(h)
        self.clear(out)
        self.at(h).raw("]")
        self.clear(u)
        self.clear(v)
        self.clear(wf)
        self.clear(h)
        return self

    # ==================== 32-bit constant add ====================
    def w_add_const(self, w: list[int], val: int, T: list[int]) -> "BF":
        """w = (w + val) mod 2^32 for compile-time constant val.

        Per byte, overflow of `old + cb + cin` is detected with ge_const on the
        old byte (`new < old` is wrong: old=0xFF, cb=0xFF, cin=1 wraps to 0xFF).

        T needs 10 cells: T[0..3] for ge_const, T[4]=cin copy, T[5]=carry,
        T[6]=g0, T[7]=g1, T[8]=ovf, T[9]=mux temp.
        """
        val &= 0xFFFFFFFF
        cin, ctmp, g0, g1, ovf, mx = T[5], T[4], T[6], T[7], T[8], T[9]
        self.clear(cin)
        for j in range(NBYTES):
            cb = (val >> (8 * j)) & 0xFF
            self.clear(ctmp)
            self.ncopy(cin, ctmp, T[0])          # ctmp = cin (cin preserved)
            if cb == 0:
                self.ge_const(w[j], 255, g1, [T[0], T[1], T[2], T[3]])
                self.clear(g0)
            else:
                k = 256 - cb
                self.ge_const(w[j], k, g0, [T[0], T[1], T[2], T[3]])
                self.ge_const(w[j], k - 1, g1, [T[0], T[1], T[2], T[3]])
            # Perform the addition: w[j] += cb + cin
            self.add(w[j], cb)
            self.b_add(w[j], cin)
            # ovf = ctmp ? g1 : g0
            self.clear(ovf)
            self.clear(mx)
            self.ncopy(ctmp, mx, T[0])
            self.at(mx).raw("[")
            self.dec(mx)
            self.ncopy(g1, ovf, T[0])
            self.at(mx).raw("]")
            self.clear(mx)
            self.ncopy(ctmp, mx, T[0])
            self.clear(T[0])
            self.move_val(mx, T[0])              # T[0] = ctmp
            self.setv(mx, 1)
            self.at(T[0]).raw("[")
            self.dec(T[0])
            self.clear(mx)                       # ctmp==1 ⇒ mx=0
            self.at(T[0]).raw("]")
            self.at(mx).raw("[")
            self.dec(mx)
            self.ncopy(g0, ovf, T[0])
            self.at(mx).raw("]")
            self.clear(cin)
            self.move_val(ovf, cin)
        self.clear(cin)                          # drop carry out of the top byte
        for t in T:
            self.clear(t)
        return self

