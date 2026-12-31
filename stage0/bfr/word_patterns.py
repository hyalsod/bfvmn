"""Build the word backend's BF pattern table from the actual lowering macros.

Run by Cargo, without program input. Each template records all BF commands
as (preceding pointer displacement, command, byte delta). The first move
belongs to the caller. Internal moves include rebasing inside unbalanced
loops, so matching does not assume a static pointer inside those loops.

A second rendering names variable fields. Source slots only affect moves
to/from the source, and literal bytes only affect +/- runs. Cases where
an argument selects different BF code (zero bytes, masks, shift counts,
carry shortcuts) are enumerated separately. No program-specific symbols,
addresses or auxiliary files are needed when executing BF.
"""

from itertools import product
from pathlib import Path
import struct
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "stage1"))
from s1_to_bf import Gen, Ins, Translator, SLOT, BANK_STRIDE, WALK

BASE = 256
ORIGIN = BASE * SLOT
# Distinct nonzero magnitudes identify the four independent parameters.
PARAM = (7, 43, 47, 53)
COMMAND = {"+": 0, "-": 0, "[": 4, "]": 5}


class Recorder(Gen):
    """Record BF runs without constructing multi-megabyte pointer strings."""

    def __init__(self):
        super().__init__()
        self.events = []
        self.delta = 0

    def at(self, addr):
        self.delta += addr - self.pos
        self.pos = addr
        return self

    def raw(self, text):
        for c in text:
            self.emit(COMMAND[c], (c == "+") - (c == "-"))
        return self

    def add(self, cell, value):
        if value:
            self.at(cell)
            if value & 255:
                self.emit(0, value)
            elif self.delta:
                # XOR bit 7 adds -256. The move to that byte and
                # the following return still occur in the BF stream.
                self.emit(1, 0)
        return self

    def emit(self, kind, value):
        if self.events and not self.delta and kind == self.events[-1][1] == 0:
            delta, _, old = self.events.pop()
            self.delta = delta
            value += old
        self.events.append((self.delta, kind, value & 255))
        self.delta = 0


def render(fn, variation):
    tr = Translator()
    tr.b = Recorder()
    tr.P[0] = BASE
    fn(tr, BASE + 5 + variation, [x + variation for x in PARAM])
    b = tr.b
    assert b.delta == 0 and b.events
    return b.events, b.pos


def pattern(out, op, fn, *, imm=0, scale=SLOT):
    """Encode affine displacements and repeated signed literal bytes."""
    a, end = render(fn, 0)
    b, other = render(fn, 1)
    anchor, rem = divmod(a[0][0], SLOT)
    assert anchor in (BASE, BASE + 5) and len(a) == len(b)
    first_src = int(anchor != BASE)
    body = bytearray()
    for i, ((x, kind, u), (y, k, v)) in enumerate(zip(a, b)):
        assert k == kind
        slope = (y - x) // scale
        assert y - x == slope * scale and abs(slope) <= 1
        if not i:
            assert slope == first_src
            x = slope = 0
        param = 0
        if u != v:
            sign = 1 if (v - u) % 256 == 1 else -1
            bias = int(op in "NP" and u == PARAM[1] + 1)
            param = sign * (1 + PARAM.index(((u - bias) * sign) & 255))
            assert v == (u + sign) % 256
            u = bias
        # The shifted slot is five units away in the reference rendering.
        body.extend(struct.pack("<ibBBb", x - 5 * scale * slope, slope, kind, u, param))
    last_src = (other - end) // scale
    assert last_src in (0, 1) and other - end == last_src * scale
    out.write(struct.pack("<cBBBiII", op.encode(), rem, first_src, last_src,
                          end - ORIGIN - last_src * 5 * scale, imm, len(a)))
    out.write(body)


def generate(out):
    def immediate(op, v):
        return lambda t, s, p: t.translate_ins(Ins(op, 0, v, "imm"))

    for op in "GHI":
        for n in range(1, 32):
            pattern(out, op, immediate(op, n), imm=n)
    # Self-comparison uses a zero result without reading another slot.
    pattern(out, "k", lambda t, s, p: t.translate_ins(Ins("t", 0, BASE, "abs")))
    for op in "qr&|^st*deu":
        pattern(out, op, lambda t, s, p: t.translate_ins(Ins(op, 0, s, "abs")))
    for op in "qr":
        # The adjacent source does not need a staging copy.
        pattern(out, op.upper(), lambda t, s, p: t.translate_ins(Ins(op, 0, BASE + 1, "abs")))
        pattern(out, "m" if op == "q" else "n", lambda t, s, p: t.translate_ins(Ins(op, 0, BASE - 1, "abs")))
        pattern(out, "h" if op == "q" else "i", lambda t, s, p: t.translate_ins(Ins(op, 0, BASE, "abs")))
    for op in "[]~":
        pattern(out, op, lambda t, s, p: t.translate_ins(Ins(op, 0)))
    for n in (1, -1):
        pattern(out, "a", immediate("a", n), imm=n & 0xffffffff)
        pattern(out, "b" if n < 0 else "p",
                lambda t, s, p: t.translate_ins(Ins("a", 0, n * p[0], "imm")))
    pattern(out, "j", immediate("J", 0))
    for values in product((0, 1, 255), repeat=4):
        # A compare treats both boundary values as special cases.
        def literal(p):
            return int.from_bytes(bytes(x if x != 1 else p[i] for i, x in enumerate(values)), "little")
        const = literal([0] * 4)
        for op in "LJ":
            pattern(out, op, lambda t, s, p: immediate(op, literal(p) ^ (0x80000000 if op == "J" else 0))(t, s, p), imm=const)
        pattern(out, "l", lambda t, s, p: t._copy_compare(Ins("c", 0, s), literal(p), False), imm=const)
        if 255 not in values:
            pattern(out, "k", lambda t, s, p: immediate("k", literal(p))(t, s, p))
            pattern(out, "=", lambda t, s, p: t._copy_compare(Ins("c", 0, s), literal(p), True))
            pattern(out, "!", lambda t, s, p: t._equal_const(t.W(0), literal(p), t.S(0)[0]))
            if any(values[1:]) or not any(values):
                pattern(out, "a", lambda t, s, p: immediate("a", literal(p))(t, s, p))
    for lane in range(4):
        pattern(out, "<", lambda t, s, p: t._byte_less_than(Ins("c", 0, s), lane, p[0]),
                imm=lane << 8)
        for bits in range(1, 1 << (4 - lane)):
            mask = sum(255 << (8 * i) for i in range(4) if bits & (1 << i))
            pattern(out, "c", lambda t, s, p: t._cell_copy(BASE, s, t.S(0), lane=lane, mask=mask),
                    imm=bits | (lane << 4))
    for op, kind in zip("AOX", ("and", "or", "xor")):
        for mask in range(1, 256 if kind == "xor" else 255):
            # Vary the byte lane, keeping scratch relative to the slot.
            pattern(out, op, lambda t, s, p: t._mask_byte(ORIGIN + s - BASE, mask, kind, t.S(0)),
                    imm=mask, scale=1)

    for op in "fF":
        for bank in (False, True):
            def narrow(t, s, p):
                base = s + (BANK_STRIDE * p[0] if bank else 0)
                t._indexed_word(Ins(op, 0, base, "abs"), store=op == "F")
            pattern(out, op, narrow)
        for low in (False, True):
            def wide(t, s, p):
                base = s + (p[0] * 256 if low else 0) + p[1] * 4096
                t._indexed_word(Ins(op, 0, base, "abs24"), store=op == "F")
            pattern(out, "v" if op == "f" else "V", wide)

    # Constant Y seeks use low-first hexadecimal digits and a fixed stride.
    for sign in (1, -1):
        for n in range(2, 5):
            for bits in range(1 << (n - 1), 1 << n):
                def seek(t, s, p):
                    cells = list(range(ORIGIN + WALK, ORIGIN + WALK + n))
                    for i, cell in enumerate(cells):
                        if bits & (1 << i):
                            t.b.add(cell, p[i])
                    t._walk(cells, sign * SLOT * 16, batched=True)
                pattern(out, "N" if sign < 0 else "P", seek, imm=0)


if __name__ == "__main__":
    with open(sys.argv[1], "wb") as file:
        generate(file)
