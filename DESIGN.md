[简体中文](DESIGN.zh.md)

# Architecture

This document explains how the four stages fit together, why the boundaries are
drawn where they are, and how memory and control flow are represented at each
level. The language-level details live in
[stage1/SPEC.md](stage1/SPEC.md), and the cost model lives in
[LOWERING.md](LOWERING.md).

## 1. Stages

Four stages, each lowered to the next. The output of an upper stage can run on
the stage below it, and every stage has an independent runner or interpreter so
a program can be checked at each boundary.

```
  C source
    │  gcc -march=rv32i|rv32im -mabi=ilp32 -O2 -S   (external tool, no C front end here)
    ▼
  RV32I assembly
    │  stage2/rvasm.py                              (assembler + linker)
    ▼
  RV32I flat binary + symbol table                  ← stage2 view: RV32I subset
    │  stage2/rv32i_to_s1.py                        (RV32I → stage1 compiler)
    ▼
  stage1 program: three-tape 32-bit BF              ← stage1 view: word ops + byte lanes
    │  stage1/s1_to_bf.py                           (polyfill: stage1 → stage0)
    ▼
  standard Brainfuck                                ← stage0 view: 8-bit cells
    │  stage0/bfr                                   (executor)
    ▼
  execution
```

| Stage | Language | Unit | Memory model | Implementation |
| --- | --- | --- | --- | --- |
| stage0 | standard Brainfuck | 8-bit cell | one tape, one pointer, unbounded to the right | `stage0/bfr` |
| stage1 | three-tape 32-bit BF with word ops | 32-bit × 3 tapes | three independent pointers | `stage1/s1_to_bf.py` translates to stage0 |
| stage2 | RV32I | 32-bit registers + memory | flat byte addressing | `stage2/rv32i_to_s1.py` compiles to stage1 |
| front end | C | — | — | real GCC (rv32i/rv32im) |

The C front end is not implemented here. GCC already produces a well-defined
RV32I assembly file, so the project starts at the assembly boundary and focuses
on the translation layers below it. This also makes the C subset easy to state:
it is exactly the set of RV32I instructions that `rv32i_to_s1.py` implements
(plus the M extension when `--arch rv32im` is used).

## 2. Memory models

### 2.1 stage0: standard Brainfuck

An 8-bit cell wraps modulo 256, and the tape grows to the right on demand. This
is the only real execution layer. `bfr` grows the tape as needed; the default
span limit is `1<<26` bytes. Reading input at EOF writes 0.

### 2.2 stage1: three-tape 32-bit BF

The specification is [stage1/SPEC.md](stage1/SPEC.md). The language exists to
give the upper compiler a machine that is still close to Brainfuck (so the
polyfill stays small) but has the operations RV32I needs:

- three tapes, 32-bit cells, one independent pointer per tape;
- base instructions `+N -N >N <N [N ]N .N ,N` plus counted moves `>N#k` / `<N#k`
  and `{N` / `}N` (loop on the low byte);
- word operations `q r & | ^ * u d e s t` and unary `~ g h i n z`;
- three operand forms: adjacent `qN` (operand at `P+1`, cleared after the
  operation), immediate `qN#v`, and absolute index `qN@k` (not cleared);
- indirect word access `fN@k` / `FN@k` (16-bit index) and `fN%k` / `FN%k`
  (24-bit index);
- byte-lane operations `pN=j` / `PN=j` (extract / insert byte j);
- `YN@k:hex` initializes consecutive little-endian 32-bit words.

Absolute operands let the compiler place registers and temporaries at fixed
addresses. For example, with the pointer on `acc`, `q1@7` adds the counter in
cell 7 without moving the stage1 pointer. The BF head still has to travel
between the two words. Keeping frequently used values close reduces the
number of pointer commands in the generated program.

### 2.3 stage2: RV32I subset

- 32 general registers `x0..x31` (`x0` is constant zero);
- little-endian, byte-addressed memory with per-section permissions.
  The default workspace is 256 bytes. In the default execution mode,
  `sp` starts 64 bytes below the top, rounded down to a 16-byte boundary.
  Linux syscall mode uses a separate argument area. Kernel mode starts
  with `sp` equal to zero.
- implemented instructions: `lui auipc jal jalr`, six branches, `lb/lh/lw/lbu/lhu`
  and `sb/sh/sw`, all OP-IMM and OP instructions, `fence` (no-op), `ecall`
  (service 1=exit, 2=putc, 3=getc), `ebreak`, and all RV32M multiply/divide
  instructions;
- not implemented: CSR, exceptions, interrupts, F/D/A/C extensions.

The `ecall` services 1–3 are the project's own minimal interface for exit and
byte I/O. They are not Linux syscalls; Linux syscall mode is a separate
lowering selected by `--linux-syscalls` (see [SYSCALLS.md](SYSCALLS.md)).

### 2.4 Mapping guest words to stage1 cells

[RV32Compiler](stage2/rv32i_to_s1.py) maps each aligned four-byte word to
one stage1 cell. RAM larger than 256 KiB and the whole words of writable,
non-executable `NOBITS` sections larger than 256 KiB are represented by
ranges. For example, a 4 MiB zero-filled array needs no per-word entries
for its aligned interior. The compiler derives a cell from the range's
base and the word offset. It records partial boundary words explicitly
so adjacent sections can share a word with different byte permissions.

Outside kernel mode, workspaces up to 3072 bytes get the first cells
starting at 256. A larger dense workspace shares the address-ordered
allocation pass with other writable words. For example, with
`--ram-bytes 4096`, lower-address globals can still use direct accesses
through cell 1024. Stack alignment and guest addresses stay the same.

Outside kernel mode the compiler places the large zero-filled ranges after the ordinary
writable words and ROM. Small globals and literals can then stay close to
the registers regardless of the size of a zero-filled array. In kernel
mode with such ranges, ROM comes first and writable memory follows in
guest address order. This keeps adjacent data, BSS and RAM contiguous.
The placement changes stage1 cell numbers and preserves guest addresses.

The compiler visits explicitly mapped words in cell order and emits runs
of up to 1024 consecutive nonzero words as `Y` instructions. Zero-filled
ranges require no initializers. If two runs are far apart, the BF head
can cross the gap with a counted loop. [LOWERING.md](LOWERING.md)
describes how the same scratch cells support indexed access.

The BF tape still grows when the program accesses a high cell. Each guest
word uses a [64-byte slot](stage1/bytebf.py). For example, a 4 MiB array
starting at cell 65536 spans 64 MiB of tape after a 4 MiB offset. Reaching
its last word exceeds the default 64 MiB tape limit. In this example,
passing `--max-tape 134217728` to `bfr` allows a span of 128 MiB.

## 3. Why compile RV32I instead of writing an interpreter

There are two ways to run RV32I on top of stage1:

- (a) write an RV32I interpreter in stage1 (a fetch-decode-execute loop);
- (b) compile RV32I directly to stage1.

Option (b) is used, for three reasons:

1. **Performance.** Stage2 decodes each RV32I instruction at compile time.
   At runtime the generated program dispatches by basic block, so a sequence
   of arithmetic instructions can share one address check.
2. **Lower implementation cost.** Decoding, immediate expansion, 32-bit division
   and the rest of the compiler work happen in the Python generator using host
   integers, not in stage1 code. Only the generated program needs to run under
   Brainfuck.
3. **Better coverage and testing.** Each RV32I instruction is implemented and
   tested in Python against a reference simulator, which is much easier to keep
   complete than hand-written stage1 interpreter code.

stage2 therefore treats RV32I as a high-level language whose target is stage1.

## 4. Control flow

The compiler splits RV32 code into basic blocks at jump targets, dynamic
memory accesses and Linux system calls. In the outer `RUN` loop, `NEXT` holds a
block's byte address or a shared service number. A direct jump writes a
constant address. An indirect jump writes the address computed by `jalr`.

For fewer than 64 blocks the compiler emits a sequence of exact address tests.
Larger images use a binary tree. Each node selects the highest byte in which
the first and last block addresses differ and divides the range near its
median, keeping equal byte values together. Each leaf tests up to four full
addresses. For example, starts at `0x12fc` and `0x1300` can be separated by
comparing byte 1 with `0x13`. A full address guard still rejects `0x1302`.

Each partition takes one arm even if the selected block changes `NEXT`. A
forward branch can reach another guard in the same leaf during this pass.
Other block targets enter on the next iteration. The single-byte `RUN` flag
controls termination.

### 4.1 Constant propagation

At each block entry the code generator knows only `x0 = 0`. It evaluates
RV32I arithmetic on known operands and can use an immediate when one
operand is constant. For example, `li t1, 11` followed by `srl a0, a0, t1`
in the same block needs only a fixed shift of `a0`. The generator still
writes the value 11 to `t1` so that a successor can read it. A load
invalidates its destination, and a system instruction clears the local
register facts. Branches can use known comparisons directly. A `jalr`
can use a known target only if the block itself establishes the base
register value and the target is a block start.

Target discovery and code generation use the same RV32I folding rules.
For example, `andi t1, t1, 0` establishes zero even at an unknown entry.
If the following `jalr` uses that value to reach an instruction without
a label, the compiler adds a block there and repeats address analysis.
It decides which loads and stores need separate continuations after these
targets are known. Otherwise a premature split at a direct load could
hide the base of another jump from the analysis.

### 4.2 Choosing a memory access

Address analysis separately tracks `sp` and `s0` across control-flow
edges, discarding values that disagree at a join. A known address can
use ROM constants or direct access to writable cells up to and including
`STATIC_CELL_MAX` (1024). An unaligned access must satisfy this limit for
both writable words. A distant word or an unknown address routes the
instruction through a shared read or write service. This shares the bank
selection and indexed access code across call sites. The dispatcher then
resumes at the continuation block.

The compiler records the widths used by dynamic loads and stores separately.
When a service handles halfwords outside kernel mode, offsets 0, 1 and 2
fit in a single mapped word. For example, `sh` at offset 1 replaces the
middle two bytes in one read and one write. The store still applies the
word's write mask. Offset 3 spans two words and uses byte accesses. Kernel
mode keeps halfword accesses bytewise to preserve device side effects.

The Linux startup bank starts zeroed. The compiler writes `argc` and each
aligned `argv` pointer with one indexed word store. Argument strings use
byte addresses, so two strings can share a word. The two null pointers
after the argument vector occupy untouched words.

## 5. Risks and countermeasures

| Risk | Countermeasure |
| --- | --- |
| long pointer moves enlarge BF files | place small objects near registers and use shared indexed access for distant words |
| C uses an unimplemented RV32I instruction | `rv32i_to_s1.py` reports an error and lists the instruction instead of emitting wrong code |
| gcc emits `__mulsi3` or other libgcc calls | `-nostdlib -ffreestanding`; `--arch rv32im` inlines 32-bit multiply/divide as M instructions |
| execution is too slow | stages are testable separately: stage1 reference interpreter first, then stage0; `--max-steps` bounds execution |
| stack or heap overflow | RAM size is configurable. Direct accesses check permissions at compile time. Unmapped dynamic reads return zero and writes are ignored. |

## 6. Files

```
stage0/bfr/                  stage0 executor (optimizing interpreter, word backend, JIT/AOT, heatmaps, syscalls)
stage1/SPEC.md               stage1 language specification (authoritative)
stage1/ref_s1.py             Python reference interpreter for stage1
stage1/s1_to_bf.py           stage1 → stage0 polyfill
stage1/bfcore.py             BF code buffer and absolute head tracking
stage1/bytebf.py             4×8-bit byte-lane macro library
stage1/wordops.py            32-bit runtime word operations
stage1/runtimeops.py         runtime bitwise / shift / comparison operations
stage2/rvasm.py              RV32I assembler + linker
stage2/rv32i_to_s1.py        RV32I → stage1 compiler
stage2/rv32i_sim.py          RV32I reference simulator
stage2/linux_syscalls.py     Linux RV32 syscall lowering
stage2/README_rvasm.md       assembler manual
compiler.py                  end-to-end CLI: C → BF
tests/                       test suite
```
