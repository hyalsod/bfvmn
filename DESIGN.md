# Architecture

[简体中文](DESIGN.zh.md)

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

The absolute-index form is what makes the stage practical. With only adjacent
operands, an expression such as `acc += counter` cannot be expressed unless the
two values are next to each other at runtime. The `@k` form lets the compiler
place registers, accumulators and temporaries at fixed compile-time addresses;
every operation becomes a static-offset access, which is O(1) for the polyfill
and turns stage1 into a register machine for the upper layer.

### 2.3 stage2: RV32I subset

- 32 general registers `x0..x31` (`x0` is constant zero);
- byte-addressed little-endian memory; image sections are mapped by attribute;
  stack and workspace default to 256 bytes and are configurable. Initial `sp` is
  64 bytes below the workspace top, 16-byte aligned. RAM and mapped image words
  occupy contiguous stage1 cells, grouped into banks of at most `1 << 24`
  words for indexed dynamic access; banks above 65536 words use the 24-bit
  `f`/`F` form;
- implemented instructions: `lui auipc jal jalr`, six branches, `lb/lh/lw/lbu/lhu`
  and `sb/sh/sw`, all OP-IMM and OP instructions, `fence` (no-op), `ecall`
  (service 1=exit, 2=putc, 3=getc), `ebreak`, and all RV32M multiply/divide
  instructions;
- not implemented: CSR, exceptions, interrupts, F/D/A/C extensions.

The `ecall` services 1–3 are the project's own minimal interface for exit and
byte I/O. They are not Linux syscalls; Linux syscall mode is a separate
lowering selected by `--linux-syscalls` (see [SYSCALLS.md](SYSCALLS.md)).

## 3. Why compile RV32I instead of writing an interpreter

There are two ways to run RV32I on top of stage1:

- (a) write an RV32I interpreter in stage1 (a fetch-decode-execute loop);
- (b) compile RV32I directly to stage1.

Option (b) is used, for three reasons:

1. **Performance.** An interpreter must fetch and decode each instruction at
   runtime, costing roughly 100+ stage1 instructions per RV32I instruction.
   Direct compilation leaves only the real work; fetch and decode disappear.
2. **Lower implementation cost.** Decoding, immediate expansion, 32-bit division
   and the rest of the compiler work happen in the Python generator using host
   integers, not in stage1 code. Only the generated program needs to run under
   Brainfuck.
3. **Better coverage and testing.** Each RV32I instruction is implemented and
   tested in Python against a reference simulator, which is much easier to keep
   complete than hand-written stage1 interpreter code.

stage2 therefore treats RV32I as a high-level language whose target is stage1.

## 4. Control flow

RV32I has an arbitrary CFG; stage1 has loops but no `goto`. The compiler:

1. splits the image into basic blocks at jump targets, dynamic loads/stores and
   ecall;
2. compiles each block into a guarded stage1 segment:
   `GUARD = (NEXT == k)`, with the block body inside a flag block `{1 ... }1`;
3. wraps all blocks in an outer `RUN` loop. Each block sets `NEXT` to its
   successor; the next outer iteration enters that block. `halt` (ecall exit)
   clears `RUN`.

For a branch from block `A` to block `B`, block `A` simply writes `B` into
`NEXT` and falls out to the end of its guard; the next iteration of `RUN` tests
each guard and enters `B`. Each block therefore needs one O(1) guard comparison
instead of an O(blocks) dispatch tree. `NEXT`, `GUARD` and `MATCHFLAG` are
adjacent cells, so guard and partition tests stay cheap. `jalr` targets are
runtime values; they are mapped back to block numbers by comparing the target
address against each block address and setting a match flag.

Dynamic memory accesses call shared read and write services: the bank selection
and `f`/`F` expansions are emitted once, keeping uncompressed BF size bounded
while the block tree routes the service back to the continuation block. The
32-bit lowering uses direct destination writes when `rd` aliases an operand,
folds `x0` and immediate edge cases, and uses flag blocks for conditional work
to reduce temporary copies.

## 5. Risks and countermeasures

| Risk | Countermeasure |
| --- | --- |
| polyfill size blows up BF files | generator reuses macros; runtime folding (`bfr` folds adjacent `+ - > <` into count operations) |
| C uses an unimplemented RV32I instruction | `rv32i_to_s1.py` reports an error and lists the instruction instead of emitting wrong code |
| gcc emits `__mulsi3` or other libgcc calls | `-nostdlib -ffreestanding`; `--arch rv32im` inlines 32-bit multiply/divide as M instructions |
| execution is too slow | stages are testable separately: stage1 reference interpreter first, then stage0; `--max-steps` bounds execution |
| stack or heap overflow | RAM size is configurable; statically known invalid accesses fail at compile time; unmapped dynamic reads return zero and writes are ignored |

## 6. Files

```
stage0/bfr/                  stage0 native executor (optimizing interpreter, JIT/AOT, heatmaps, syscalls)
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
