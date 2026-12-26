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
| `q` `r` `&` `\|` `^` (runtime operand) | `byte_bitop` / `w_add_var`, bit decomposition | O(256) constant |
| `*` `s` `t` (runtime) | `_mul_or_cmp`: shift-add / word comparison | O(256²) constant |
| `u` (unsigned high product) | 32-round shift-add, keeping high word and carry | 32 word rounds |
| `d` / `e` (unsigned div / rem) | 32-round restoring division | 32 word rounds |
| `fN@k` / `FN@k` (16-bit indirect word access) | bounded walk over slots in two 256-slot groups | O(256 + index) |
| `fN%k` / `FN%k` (24-bit indirect word access) | adds a third walk level with stride `65536 * SLOT` | O(256 + index) |

`u`, `d`, `e` use the current slot and the next slot's private scratch, then
clear it. RV32M signed high multiply adjusts the unsigned high word according to
the input signs; signed division handles absolute values and then corrects the
quotient or remainder sign. Division by zero and `INT_MIN / -1` follow the
RV32M definition.

All costs are constants independent of runtime values and tape position.

### 3.3 Byte-add carry detection

Adding two bytes with a carry-in needs care: `a + b >= 256` cannot be tested as
`result < a` in one step when a carry-in is also present. For example, with
`a = 0xFF`, `b = 0xFF`, `cin = 1`, the result is `0xFF`, and `0xFF < 0xFF` is
false even though the byte overflowed.

The implementation splits the carry into two tests and ORs them:

```
carry1 = (a + b) < a              # valid for b >= 1
carry2 = (mid + cin) < mid        # carry from carry-in
cout   = carry1 | carry2
```

The first test compares the new byte with the old byte after adding `b`; the
second compares the intermediate sum with the value after adding `cin`. See
`stage1/wordops.py` for the macro implementation.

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
`F1%base_cell` and start at cell 65536 so the top walk rewind stays
non-negative. A bank access writes the bank-local word index into
`MEM_INDEX` and reads or writes the indexed cell. Dynamic address selection
partitions the banks by word address with a binary tree; partial-mask boundary
words use a small masked fallback tree. Initialization writes every non-zero
mapped word in chunks of at most 1024 words (`INIT_CHUNK_WORDS`), so large RAM
and read-only data are emitted linearly without exceeding a bank's index range.
Each 16-bit `f` or `F` line expands to about 700 KB of BF text; the 24-bit form
expands more because its third walk level has a `65536 * SLOT` stride. The bank
tree is generated once in the shared services rather than once per access site.

Control flow: basic blocks split at jump targets, dynamic loads/stores and
ecall. All blocks are wrapped in an outer `RUN` loop and guarded by
`GUARD = (NEXT == k)`; large block counts use a binary partition tree over
block ids. `jalr` maps runtime targets to block ids by comparing block
addresses. Dynamic memory accesses call the shared read/write services, which
keep the `f`/`F` expansions and the register-writeback tree out of every access
site and keep uncompressed BF size bounded.

Because each stage1 instruction expands into tens or hundreds of BF characters,
the generated BF file is roughly two orders of magnitude larger than the stage1
source. The runtime folding in `bfr` is therefore essential: it lets one
dispatch cover a whole run of `+ - > <` characters, which keeps execution time
practical on programs with billions of BF steps.
