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

    def update_borrow(self, left: int, flag: int, join: int, right: int,
                      borrow: int) -> "BF":
        """Consume two bytes and propagate the borrow of left - right.

        A larger right sets borrow. A remaining left clears it. Equal bytes
        leave the incoming bit intact, including the case 255 - 255 - 1.
        Both inputs and the two scratch cells are zero on return.
        """
        if (flag, join) == (left + 1, left + 2):
            self.decrement_pair(left, flag, join, right, borrow, 1)
        else:
            self.clear(flag).clear(join).loop(right).dec(right)
            self.iszero(left, flag, join)
            self.loop(flag).dec(flag).clear(right).inc(left).setv(borrow, 1).endloop(flag)
            self.dec(left).endloop(right)
        self.loop(left).clear(left).clear(borrow).endloop(left)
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
        """Increment modulo 2^32, testing for zero after the increment."""
        return self._unit_change(w, T, 1)

    def w_dec(self, w: list[int], T: list[int]) -> "BF":
        """Decrement modulo 2^32, testing for zero before the decrement."""
        return self._unit_change(w, T, -1)

    def _unit_change(self, w: list[int], T: list[int], delta: int) -> "BF":
        """Alternate two carry flags so each one-shot loop consumes its guard.

        The outgoing flag is already zero if the loop is skipped. There is
        no need to compute overflow from the most significant byte.
        """
        step = 1 if delta > 0 else -1
        carry, following, tmp = T[:3]
        self.clear(carry)
        for j, cell in enumerate(w[:-1]):
            if j:
                self.loop(carry).dec(carry)
            if j == 0 and abs(delta) > 1:
                # For +k test x >= 256-k. For -k the wrapped result
                # (x-k) mod 256 is in that range exactly when x < k.
                if step < 0:
                    self.add(cell, delta)
                self.ge_const(cell, 256 - abs(delta), following, T[3:7])
                if step > 0:
                    self.add(cell, delta)
            elif step < 0:
                self.iszero(cell, following, tmp).dec(cell)
            else:
                self.inc(cell).iszero(cell, following, tmp)
            if j:
                self.endloop(carry)
            carry, following = following, carry
        self.loop(carry).dec(carry).add(w[-1], step).endloop(carry)
        return self

    # ==================== Compare with constant ====================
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
        """Add a constant modulo 2^32 with a single threshold per byte.

        Adding cb wraps if the original byte is at least 256 - cb. Adding
        the incoming carry wraps only if the intermediate byte was 255.
        Either event sets the outgoing carry. The top byte discards it.
        """
        # Small displacements need only a one-bit adjustment above byte 0.
        delta = ((val + 0x80000000) & 0xffffffff) - 0x80000000
        if 0 < abs(delta) <= 255:
            return self._unit_change(w, T, delta)
        cin, cout, wrapped, tmp = T[4:8]
        self.clear(cin)
        for j, cell in enumerate(w):
            cb = (val >> (8 * j)) & 0xff
            if j == NBYTES - 1:
                self.add(cell, cb).move_val(cin, cell)
                break
            if cb:
                self.ge_const(cell, 256 - cb, cout, T[:4])
                self.add(cell, cb)
            else:
                self.clear(cout)
            if j:
                self.loop(cin).dec(cin).inc(cell)
                self.iszero(cell, wrapped, tmp)
                self.loop(wrapped).dec(wrapped).setv(cout, 1).endloop(wrapped)
                self.endloop(cin)
            self.move_val(cout, cin)
        for t in T:
            self.clear(t)
        return self

