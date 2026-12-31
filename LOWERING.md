# Polyfill: stage1 → stage0 layout and cost model

[简体中文](LOWERING.zh.md)

[The stage1 translator](stage1/s1_to_bf.py) emits standard Brainfuck.
This document describes the layout, how the translator selects byte
operations and indexed accesses, and what determines the size and
execution cost of the result. See [REPRESENTATION.md](REPRESENTATION.md)
for the choice of byte lanes.

## 1. Three stage1 pointers and one BF head

The translator tracks the three stage1 pointers in `Translator.P`. A move
such as `>1#4` changes a compile-time cell number and emits no BF. The
polyfill requires each loop to restore the pointer positions on its back
edge. That lets it calculate the locations of registers, scratch cells and
absolute operands throughout the loop.

The physical BF head only moves when an operation needs a particular byte.
For example, moving between the same byte of two slots 100 words apart
takes `100 × 64` literal pointer commands. An arithmetic macro can have a
fixed number of byte operations while its BF text grows with the distance
between operands.

## 2. Indexed access

For `f` and `F`, the pointer identifies the index cell. The target depends on
its value at runtime. The `@` form keeps the low 16 bits and requires a base
of at least 256. The `%` form keeps 24 bits and requires at least 65536.
The translator masks the index before adding the base, preserving the carry.
For example, `f1@256` with index `0x1ffff` reads cell `256 + 65535 = 65791`
into the cell just after the index.

The walk starts no farther right than the base. For RV32 addresses the
translator measures the gap as `max(base - index_slot, 0)`. The index width
and gap determine the strides.

* **16-bit index with a gap below 65536 slots.** The low two hexadecimal
  digits of the index count strides of 1 and 16 slots. The entire high
  byte counts strides of 256 slots. This takes at most `15 + 15 + 255`
  steps each way for the index. For gaps up to 256 slots the walk starts
  at the base. For larger gaps the starting slot absorbs `gap % 257`.
  After the index steps a separate counter takes `gap // 257` strides of
  257 slots. For example, from cell 0, `f1@1025` starts at slot 254 and
  adds three such strides. The maximum gap is `255 × 257`, so this count
  fits in one byte even when the high index byte is also 255. The odd
  stride distributes the markers across cache sets on x86-64.
* **Other 16-bit accesses.** The translator adds
  the gap to the masked index and splits the displacement into hexadecimal
  digits. For `0x123` the head takes three single steps, two strides of 16
  and one of 256. Higher digits repeat the 256-slot stride in batches of
  16. This bounds the length of an individual move in the loop body even
  when the bank starts millions of cells away. The number of iterations
  still depends on the displacement.
* **24-bit accesses.** The strides are 1, 16, 256, 4096 and 65536 slots.
  A displacement of 1,048,576 slots takes 16 of the largest steps. When
  `gap // 4096 <= 240`, the origin absorbs `gap % 256`. The translator adds
  `(gap >> 8) & 15` and `gap >> 12` to the 256- and 4096-slot counts.
  Each starts with one index nibble, so the larger count fits in a byte
  even at `15 + 240`. The full high index byte counts 65536-slot steps.
  For larger gaps the translator adds the gap to the masked index and
  batches higher hexadecimal digits at the 65536-slot stride.

Each arrival leaves a marker for its stride. The return loops consume the
markers in reverse order, skipping strides with no arrivals. A store
carries four data bytes out to the target. A load brings four bytes back.
Each slot reserves 16 `WALK` cells for up to eight counters, three markers,
one copy temporary and four data bytes. A nearby 16-bit bank borrows an
unused counter for its fourth marker. A 24-bit walk reuses the first two
consumed counters for the 4096- and 65536-slot markers. The
walk clears these cells and preserves all three words in intermediate slots.

The forward loop decrements the control byte, moves the remaining counters
and any four consecutive payload bytes, then moves the control byte last.
The 16-bit form marks the arrival before these transfers. The 24-bit form
marks it afterwards to avoid a round trip across the stride. These
operations use disjoint lanes. This order lets
[bfr](stage0/bfr/README.md) carry the next control byte and the data word
in registers. Clearing all four destination bytes before a word copy also
exposes the zero destinations to the JIT.

### 2.1 Sparse data initialization

The addresses in `Y` instructions are known at compile time. For a gap of
at least 1024 slots in either direction, `_seek_data` uses a counted loop
with a 16-slot stride. The next direct move covers the remainder. The
loop needs no return markers because the translator knows the final slot.
Each of the 16 `WALK` cells can hold one hexadecimal digit of the step
count. The translator rejects a single gap of `2^68` slots or more because
the number of 16-slot strides would need more than 16 digits.
Consecutive `Y` instructions share the BF head, even across tape changes.
Only the last one seeks back toward its tape's stage1 pointer.

For example, `Y1@1114112:01020304 Y1@1114113:05060708 .1` writes two
adjacent words. The head crosses the gap once in each direction. The
skipped words keep their contents, and `.1` reads the original current cell.

## 3. Representation: 4 × 8-bit byte lanes

Each 32-bit stage1 cell is stored in 4 BF cells (little-endian), one byte per
cell. A BF cell is already an 8-bit container, so byte operations use the
interpreter's arithmetic directly. See [REPRESENTATION.md](REPRESENTATION.md)
for the full layout and cost comparison.

### 3.1 Scratch layout inside a slot

Each slot has 64 cells. The three tapes' words occupy 12 cells, arithmetic
scratch occupies 36 (`S[0..35]`), and indexed accesses and data seeks share
the last 16 (`WALK`, cells 48..63). The translator allocates scratch as follows.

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
| `AN#v` / `ON#v` / `XN#v` | handle full bytes directly, scan partial masks up to their highest set bit | up to 8 bits per byte |
| `q` `r` (runtime) | `w_add_var` with a byte carry or borrow | 4 byte rounds |
| `&` `\|` `^` (runtime) | `byte_bitop` splits and recombines bits | 4 × 8 bits |
| `*` (runtime) | shift-add on the bytes that contribute to the low word | up to 32 rounds |
| `s` `t` (runtime) | word comparison by borrow | 4 byte rounds |
| `u` (unsigned high product) | 32-round shift-add, keeping high word and carry | 32 word rounds |
| `d` / `e` (unsigned div / rem) | 32-round restoring division | 32 word rounds |
| `fN@k` / `FN@k` (16-bit index) | strides of 1, 16 and 256 slots, with a separate base adjustment for nearby banks | depends on index and base |
| `fN%k` / `FN%k` (24-bit index) | strides of 1, 16, 256, 4096 and 65536 slots | depends on index and base |
| `YN@k:hex` | seek across large gaps in 16-slot strides, then write consecutive words | depends on gap and payload length |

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

### 3.4 Combining copies with shifts, masks and comparisons

The translator looks for an absolute copy followed by immediate operations
on the same tape. With the destination at cell 2, `c1@7 H1#8 A1#255`
copies only byte 1 of cell 7 into byte 0 of cell 2 and clears the other
destination bytes. A mask can select several bytes. Partial byte masks
are applied at the destination. In-place extraction uses the ordinary
shift and mask operations so that clearing the destination cannot erase
the input.

For a distinct destination, `c1@7 X1#42 L1#1` tests cell 7 for equality
with 42, reusing one scratch byte for each lane at the source. A direct
unsigned comparison such as `c1@7 L1#42` uses a scratch word to propagate
borrows. Both transfer only the boolean. If extraction uses `A1#255` and
the following `L1` constant fits in a byte, the translator saves the
selected byte before clearing the destination and writes the comparison
result directly there. This also works when source and destination coincide.

Some combinations need only a clear. For example, `c1@7 H1#24 A1#256`
keeps no bits of the shifted word. With a distinct destination, this
sequence never visits cell 7. An unsigned comparison with zero (`L1#0`)
after a fused word copy or byte extraction also always yields zero.

### 3.5 Streaming compression

Streaming translation caches BF fragments. The key includes the operation,
tape, slot, incoming BF head position and any combined operation with its
byte offset and constant. This keeps different extractions from the same
source distinct. The cache holds at most 4096 entries and 8 MiB of BF text.

[The compiler](compiler.py) feeds the BF stream to a single LZMA worker
in generation order. At most eight chunks are in flight. This lets long pointer runs
compress while the translator emits more complicated word operations.
The compiler checks every queued write before finalizing the BFC file.

## 4. Control flow: direct mapping

The translator emits BF brackets for stage1 loops. The condition determines
which BF cell the brackets test. This translation needs no program counter
or dispatch tree.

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
| Absolute index (`@k` form) | `c w q r & \| ^ * u d e s t` |
| Indexed word (`@k` / `%k`) | `f F` |
| Adjacent operand | `c w x q r & \| ^ * u d e s t` |
| Data | `YN@k:hex` |

The translator raises `LowerError` for `g h i n` (unary shifts and zero test),
`MN#v` and `*N#v` (immediate low product), and `pN=j` and `PN=j` (byte lanes).
The [reference interpreter](stage1/ref_s1.py) provides the expected results
for differential tests.

## 6. stage2 cost structure

The stage2 compiler assigns register and service cells at compile time.
Keeping them close together limits the distances traveled for frequent
direct transfers. The table lists their positions on tape 1.

| Resource | Location (tape 1) | Access |
| --- | --- | --- |
| `x0..x31` | cells 0..31 | fixed offsets |
| temporaries `t0..t8` | cells 32..40 | fixed offsets |
| NEXT, GUARD, MATCHFLAG, RUN, EXIT, PC, DVAL | cells 41..47 | NEXT, GUARD and MATCHFLAG are adjacent for guard tests |
| dynamic memory state and partition flags | cells 48..63 | MEM_INDEX and its data word occupy cells 58 and 59 |
| Linux syscall state | cells 64..130 | fixed offsets |
| RV32A service and timers | cells 131..141 | fixed offsets |
| control and status registers | cells 150..255 | assigned to the registers used by the image |
| mapped memory words | from cell 256, one word per cell | direct access for nearby cells, indexed access for distant or dynamic addresses |

The [stage2 compiler](stage2/rv32i_to_s1.py) groups full words that are
consecutive in both guest address and stage1 cell number into banks of up
to `1 << 24` words. The shared memory services select a bank by guest word
address, subtract its starting word and check the unsigned index against
the bank size. A bank with up to 65536 words uses `f1@base` or `F1@base`.
Larger banks use `f1%base` or `F1%base` and start at cell 65536 or above.
Cell `MEM_INDEX` holds the index, and the next cell holds the value.

Words with partial permissions use a separate selection tree. For a
distant writable boundary word, the service reads that word at index zero,
applies the byte mask locally and uses the same index to write back on a
store. This avoids repeated literal pointer moves across the entire bank.

Initialization visits explicitly mapped words in cell order. A `Y1` line
contains at most 1024 consecutive nonzero words (`INIT_CHUNK_WORDS`).
Zero-filled ranges need no initialization commands. See [DESIGN.md](DESIGN.md)
for the allocation order and rules for direct access.

The outer `RUN` loop dispatches on the byte address in `NEXT`. Large images
partition block starts by address byte, then check full addresses at the
leaves. This also handles targets computed at runtime by `jalr`.

Generated BF length, executed BF steps and interpreter dispatches measure
different costs. A literal pointer run contributes its full length to the
source and to the step count each time it runs. The parser can fold the
run into a single operation. Conversely, a short loop can execute many
times. See [FINDINGS.md](FINDINGS.md) for whole-program measurements.
