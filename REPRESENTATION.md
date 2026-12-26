# 32-bit cell representation: 4 × 8-bit byte lanes

[简体中文](REPRESENTATION.zh.md)

stage1 cells are 32-bit while stage0 cells are 8-bit. How a 32-bit value is
stored in 8-bit cells decides both generated code size and execution cost. This
document describes the chosen layout and the reasoning behind it.

## 1. Layout

A 32-bit value is stored in 4 BF cells, little-endian, one byte per cell:

```
byte j (j = 0..3) = BF cell at addr(i, tape, j)
```

A BF cell is already an 8-bit modulo-256 container, so byte-level arithmetic
can use the interpreter's built-in `+` and `-` directly instead of building
gates. The value is kept as four bytes at all times; no conversion between
"packed" and "unpacked" forms is needed.

Each tape cell index `i` occupies a 64-cell slot:

| Offset in slot | Cells | Use |
| --- | --- | --- |
| 0..3 | 4 | tape 1 word at index `i` |
| 4..7 | 4 | tape 2 word at index `i` |
| 8..11 | 4 | tape 3 word at index `i` |
| 12..47 | 36 | arithmetic / logic scratch (`SCRATCH_N = 36`) |
| 48..63 | 16 | bounded indirect word access (`WALK`) |

Address formulas (see `stage1/bytebf.py`):

```
addr(i, tape t, byte j) = i * 64 + t * 4 + j
scratch(i, s)           = i * 64 + 12 + s      (0 <= s < 36)
```

Keeping all three tapes' words and the scratch cells in the same slot means a
single slot base is enough to address any operand, and the polyfill never needs
to move between distant tape regions.

## 2. Costs

All costs are compile-time constants; they do not depend on runtime values or
tape position.

| Operation | Implementation | Cost |
| --- | --- | --- |
| `+n` / `-n` (constant) | direct `+` / `-` | O(1) |
| byte `C += O` (mod 256) | `O[- C+ ]` | O(1) |
| byte `&` / `\|` / `^` | bit decomposition and recombination | O(256) constant |
| 32-bit add with carry | 4 byte adds plus carry chain | O(4·256) constant |
| 32-bit multiply / divide | shift-add / restoring division | O(32·256) constant |
| `pN=j` / `PN=j` | direct byte addressing | O(1) |
| `>N` / `<N` | compile-time pointer bookkeeping, no BF emitted | O(0) |

Bitwise operations need bit decomposition because BF has no bitwise
instructions: each byte is split into 8 one-bit cells, the operation is applied
bit by bit, and the result is recombined. The cost is a constant O(256) per
byte, independent of the values involved. In typical RV32I code, bitwise and
shift instructions are a small fraction of the instruction stream; arithmetic,
loads, stores and branches dominate, and those are cheap in this
representation.

## 3. Why not bit-slicing

Storing a 32-bit value as 32 cells of 0/1 (one cell per bit) also gives
position-independent O(1) access, and bitwise operations become small gate
sequences. The problem is code size: every operation expands into explicit BF
gate logic, discarding the interpreter's built-in 8-bit arithmetic. A 32-bit
add with a constant becomes hundreds of kilobytes of BF source instead of a few
kilobytes. For a program with tens of thousands of RV32I instructions, that
difference would turn a few megabytes of Brainfuck into gigabytes.

The byte-lane representation keeps generated programs small while still
allowing static addressing. For example, the current `w_add_const` macro for a
32-bit constant generates a few thousand BF characters, whereas a bit-sliced
adder needs roughly two orders of magnitude more.

## 4. Byte-lane instructions and the polyfill

The byte-lane instructions `pN=j` / `PN=j` map directly to the four cells of a
slot: `pN=j` extracts byte `j` into the adjacent operand cell, and `PN=j`
inserts the low byte of the operand into byte `j` of the current cell. They are
part of [stage1/SPEC.md](stage1/SPEC.md) and implemented by
`stage1/ref_s1.py`. The polyfill `stage1/s1_to_bf.py` reports them as
unimplemented because stage2 does not emit them; the polyfill uses the byte
layout internally, so the upper layer never needs to address bytes directly.
