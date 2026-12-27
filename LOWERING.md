# Polyfill: stage1 → stage0 layout and cost model

[简体中文](LOWERING.zh.md)

This document describes `stage1/s1_to_bf.py`: how a stage1 program is turned into
standard Brainfuck, why each instruction has a constant cost independent of tape
position, and which parts of the specification the polyfill covers. The
representation itself is described in [REPRESENTATION.md](REPRESENTATION.md).

## 1. The problem: BF has one head

stage0 has a single data pointer; stage1 has three independent pointers
`P1 P2 P3`. Simulating multiple pointers on a single-head machine normally
requires moving between pointer positions at runtime. A naive implementation
keeps a "home" cell for each pointer, moves the head home before every access
and then moves to the target; the cost of one instruction then grows with tape
position, and real programs slow down immediately.

The polyfill avoids runtime positioning completely.

## 2. Key property: stage1 pointers are compile-time constants

`>N` and `<N` move one cell at a time, and `[N` / `]N` must be paired with the
same pointer position on entry and exit. Therefore, when any stage1 instruction
executes, `P1 P2 P3` are compile-time constants.

The translation is entirely static: the tape, cell and byte affected by each
instruction are known at compile time. No runtime positioning code is emitted.

`Translator.P = [0, 0, 0]` tracks these compile-time pointers. `>N` and `<N`
only update `P[N]` (or use the counted form `>N#k` / `<N#k`) and emit no BF code
at all.

| stage1 instruction | Implementation | Cost |
| --- | --- | --- |
| `>N` / `<N` / `>N#k` / `<N#k` | compile-time bookkeeping | O(0) |
| `+N` / `-N` | 32-bit increment/decrement at a known address | O(32) |
| `&N` `\|N` `^N` `~N` | in-place at a known address | O(32) |

This is the basis of position-independent O(1) access for all stage1
operations.

## 3. Representation: 4 × 8-bit byte lanes

Each 32-bit stage1 cell is stored in 4 BF cells (little-endian), one byte per
cell. A BF cell is already an 8-bit container, so byte operations use the
interpreter's arithmetic directly. See [REPRESENTATION.md](REPRESENTATION.md)
for the full layout and cost comparison.

### 3.1 Scratch layout inside a slot

Each slot has 64 cells: 12 cells for the three tapes' words, 36 scratch cells
(`S[0..35]`), and 16 cells for bounded indirect word access (`WALK`, cells
48..63). The constants at the top of `s1_to_bf.py` fix the scratch allocation:

| Constant | Range | Use |
| --- | --- | --- |
| `T_ADD` | `S[0..9]` | `w_add_const` needs 10 consecutive cells |
| `T_GEN` | `S[2..27]` | `byte_bitop` / `w_bitop` need 26 cells |
| `T_OUT` | `S[28]` | output cell for bitwise ops, outside `T_GEN` |
| `T_FLAG` | `S[29]` | loop flag at a fixed address, safe for nested loops |
| `T_SPARE` | `S[30..31]` | spare cells |
| result temp | `S[32..35]` | temporary word for subtract / multiply / compare |

The sizes come from what the macros need: a byte-level bit operation splits
two bytes into 16 one-bit cells, keeps 8 result cells and a few temporaries
(about 26 cells), while a 32-bit runtime comparison needs several independent
result cells in addition to its inner temporary. The 64-cell slot is the sum of
the 12 tape bytes, 36 arithmetic scratch cells and 16 indirect-access cells.

The `w_*` macros clear every cell passed to them, so the ranges used
simultaneously must not overlap. The constants above are chosen to satisfy
that.

### 3.2 Operation costs

| stage1 instruction | Implementation | Cost |
| --- | --- | --- |
| `+N` / `-N` | 4-byte carry chain | O(32) |
| `aN#v` (add immediate) | `w_add_const`: byte-wise static add | O(32) |
| `AN#v` / `ON#v` / `XN#v` | static mask; set / flip / clear selected bits | O(number of selected bits) |
| `q` `r` (runtime) | `w_add_var` with a byte carry or borrow | 4 byte rounds |
| `&` `\|` `^` (runtime) | `byte_bitop` splits and recombines bits | 4 × 8 bits |
| `*` (runtime) | shift-add on the bytes that contribute to the low word | up to 32 rounds |
| `s` `t` (runtime) | word comparison by borrow | 4 byte rounds |
| `u` (unsigned high product) | 32-round shift-add, keeping high word and carry | 32 word rounds |
| `d` / `e` (unsigned div / rem) | 32-round restoring division | 32 word rounds |
| `fN@k` / `FN@k` (16-bit indirect word access) | strides of 256, 16 and 1 slots | up to 285 steps each way |
| `fN%k` / `FN%k` (24-bit indirect word access) | strides of 65,536, 4,096, 256, 16 and 1 slots | up to 315 steps each way |

`u`, `d`, `e` use the current slot and the next slot's private scratch, then
clear it. RV32M signed high multiply adjusts the unsigned high word according to
the input signs; signed division handles absolute values and then corrects the
quotient or remainder sign. Division by zero and `INT_MIN / -1` follow the
RV32M definition.

When a low product and an unsigned high product use the same factors,
`_wide_product` can compute both in 32 rounds. For example, starting at
cell 2, `c1@0 *1@1 >1 c1@0 u1@1` writes the low word to cell 2 and the
high word to cell 3. The generator saves each bit shifted out of the sum
in the space left by a consumed multiplier bit. It checks both operands
after accounting for the intervening copies and head moves.

### 3.3 Carry and borrow

`w_add_var` compares the wrapped byte with its original value. A smaller
sum sets the carry, a larger sum clears it, and equality preserves the
incoming bit. In the equality case the addend plus carry was either 0 or
256. For example, `255 + 255 + 1` produces 255 and retains carry 1.
Subtraction reverses the comparison to propagate a borrow.

For a displacement of 1 to 255 in either direction, `w_add_const` handles
the low byte first and propagates a unit change through the remaining
bytes. For example, subtracting 16 borrows when the resulting low byte
is at least 240. The shift helper writes the quotient directly to the
vacated byte and can send the remainder to the next lower byte.

### 3.4 Streaming compression

`compiler.py` feeds the BF stream to a single LZMA worker in generation
order. At most eight chunks are in flight. This lets long pointer runs
compress while the translator emits more complicated word operations.
The compiler checks every queued write before finalizing the BFC file.

## 4. Control flow: direct mapping

stage1 `[N` / `]N` have the same zero-test semantics as BF `[` / `]`; they only
differ in which tape they act on. Since the slot address is known at compile
time, `[N` moves the head to byte 0 of the slot and emits `[`, and `]N` emits
`]`. No PC, dispatch tree or basic-block splitting is needed.

### 4.1 Loop flags

A stage1 cell is 32-bit while BF `[` tests a single 8-bit cell. Before `[N`,
the polyfill computes a single flag "is this 32-bit word nonzero":

```
_emit_flag(W, S)  ->  OR of the 4 bytes into S[T_FLAG] ∈ {0, 1}
b.loop(S[T_FLAG])         # [N
...
b.endloop(S[T_FLAG])      # ]N
```

The flag is fixed at `S[29]`, so nested loops do not interfere. The `]` side
recomputes the flag from the current word value, matching BF loop semantics.
`{N` / `}N` test the low byte directly and do not need the 4-byte OR.

## 5. Instruction coverage

[stage1/SPEC.md](stage1/SPEC.md) is authoritative. `s1_to_bf.py` implements:

| Category | Instructions |
| --- | --- |
| Base | `+N` `-N` `>N` `<N` `[N` `]N` `{N` `}N` `.N` `,N` `zN` `~N` |
| Immediate (`#` form) | `k a b A O X q r & \| ^ L J G H I u d e D E` (and `s`/`t` aliases for `J`/`L`) |
| Absolute index (`@k` form) | `f F c w q r & \| ^ * u d e s t` |
| Adjacent operand | `c w x q r & \| ^ * u d e s t` |
| Data | `YN@k:hex` |

Not implemented (reported as `LowerError`, never silently miscompiled):
`g h i n` (unary shifts / zero test), `M` (immediate multiply), `pN=j` /
`PN=j` (byte lanes). These are operations that would need extra bit-level
expansion; stage2 never emits them, so the end-to-end chain is unaffected. The
reference interpreter `stage1/ref_s1.py` implements the full specification and
is used for differential testing against the polyfill.

## 6. stage2 cost structure

Performance depends on how the upper layer uses stage1's static addressing. The
stage2 compiler keeps its state in known tape-1 cells:

| Resource | Location (tape 1) | Access cost |
| --- | --- | --- |
| `x0..x31` | cells 0..31 | O(1), fixed offset |
| temporaries `t0..t8` | cells 32..40 | O(1) |
| NEXT, GUARD, MATCHFLAG, RUN, EXIT, PC, DVAL | cells 41..47 | O(1); NEXT, GUARD and MATCHFLAG are adjacent for guard tests |
| dynamic memory state and bank selection | cells 48..62 | O(1) |
| Linux syscall state | cells 64..130 | O(1) |
| mapped memory words | from cell 256, one word per cell | static access O(1); dynamic access selects a bank and uses `f`/`F` |

Mapped words cover RAM, writable image sections, read-only data and executable
image words. Each contiguous run is split into banks of at most `1 << 24`
words (`MEM_BANK_WORDS`); banks up to 65536 words use `f1@base_cell` /
`F1@base_cell`, while larger banks use the 24-bit `f1%base_cell` /
`F1%base_cell` and start at or above cell 65536 so the top walk rewind stays
non-negative. Outside kernel mode, stage2 places whole words of writable
zero-filled sections larger than 256 KiB after the smaller sections and ROM.
This keeps pointer moves to literals short even with a 4 MiB array. RV32
addresses still follow the assembler's layout.

A bank access writes the bank-local word index into
`MEM_INDEX` and reads or writes the indexed cell. Dynamic address selection
partitions the banks by word address with a binary tree; partial-mask boundary
words use a small masked fallback tree. Initialization writes every non-zero
mapped word in chunks of at most 1024 words (`INIT_CHUNK_WORDS`), so large RAM
and read-only data are emitted linearly without exceeding a bank's index range.
The cost of reaching a bank depends on its base. At slot 0, `f1@256` emits
691,159 BF commands and `F1@256` emits 542,454. At the minimum 24-bit base,
`f1%65536` emits 211,078,971 commands and `F1%65536` emits 172,771,846.
The 24-bit walk uses one byte and four nibbles, so each direction takes at
most `255 + 4 × 15` iterations. The counters, return markers, temporary and
four data bytes occupy 15 of the 16 walk cells in each slot.
The shared memory services
contain the bank selection and register writeback trees.

The outer `RUN` loop dispatches on the byte address in `NEXT`. Large images
partition block starts by address byte, then check full addresses at the
leaves. This also handles targets computed at runtime by `jalr`.

These counts measure emitted BF text. The parser folds consecutive identical
pointer moves into a single operation and preserves their original weight for
step accounting. A longer stride can therefore increase the number of BF
steps substantially even when the number of dispatches changes little.
See [FINDINGS.md](FINDINGS.md) for measurements of complete programs.
