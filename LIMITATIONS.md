# Implemented and unimplemented features

[简体中文](LIMITATIONS.zh.md)

This file lists what the current code supports, what it does not, and why.
Every implemented item has corresponding tests in `tests/`.

## 1. End-to-end: C → Brainfuck

```
C source --gcc (riscv-none-elf-gcc 15.2.0, rv32i or rv32im)--> .s
         --stage2/rvasm.py--> flat image + symbol table
         --stage2/rv32i_to_s1.py--> stage1 program
         --stage1/s1_to_bf.py--> standard Brainfuck
         --stage0/bfr--> execution
```

### Verified C programs

`tests/test_e2e.py` runs each case through both the stage1 reference
interpreter and real BF execution; both must agree with the expected value.

| Case | Content | Expected |
| --- | --- | --- |
| Arithmetic / bitwise | `+ - & \| ^ << >>` and negation | 60 |
| for loop | `Σi, i<10` | 45 |
| Comparison / conditionals | `< > == != <= >=` and ternary | 13 |
| Nested loops | double for loop | 12 |
| Function call | `add3(1,2,3)*2` | 12 |
| M-extension multiply | `mul_(6,7)` (`--arch rv32im`) | 42 |
| Recursion | `fib(10)` | 55 |
| ecall output | `vm_putbyte('H','i','!','\n')` | `Hi!\n` |

Additional tests: `tests/test_array.py` (arrays, stack frames, sub-word access)
and `tests/test_md5.py` (MD5 streaming hash compared with `hashlib`).

## 2. stage2: RV32I instruction coverage

The supported C subset is determined by the instructions `rv32i_to_s1.py`
implements, because GCC translates C into this instruction set. Instructions
outside the table fail at compile time with an error naming the instruction;
they are never silently lowered to something else.

### Implemented

| Category | Instructions |
| --- | --- |
| Upper immediate | `lui` `auipc` |
| Jump | `jal` `jalr` |
| Branch | `beq` `bne` `blt` `bge` `bltu` `bgeu` |
| OP-IMM | `addi` `slti` `sltiu` `xori` `ori` `andi` `slli` `srli` `srai` |
| OP | `add` `sub` `sll` `slt` `sltu` `xor` `srl` `sra` `or` `and` |
| Load / store | `lb` `lh` `lw` `lbu` `lhu` `sb` `sh` `sw` |
| System | `ecall` (1=exit / 2=putc / 3=getc), `ebreak` |
| M extension | `mul` `mulh` `mulhsu` `mulhu` `div` `divu` `rem` `remu` |
| Other | `fence` (no-op) |

### Not implemented

| Item | Reason |
| --- | --- |
| `fence.i`, CSR, exceptions, interrupts | outside the base RV32I integer subset |
| F / D / A / C / Zbb extensions | outside project scope |

Unimplemented instructions fail compilation with an explicit error.

## 3. Memory and I/O

The guest sees a flat 32-bit address space assembled from the image sections,
the stack/workspace and the Linux syscall buffers (when enabled). The mapping
is fixed at compile time. Direct accesses use known ROM values or writable
cells up to cell 1024. A cross-word access must meet the limit for every
writable word. Other addresses use a shared memory service.

- Stack and workspace default to 256 bytes and start at `0x10000`; use
  `--ram-bytes` to change the size (minimum 64, multiple of 4). If the range
  overlaps image sections, the workspace moves after the image. In the default
  mode, `sp` starts 64 bytes below the top, aligned to 16 bytes. Linux syscall
  mode has a separate startup area. Kernel mode starts with `sp` equal to zero.
- Writable data and BSS sections are mapped at their link addresses; BSS starts
  as zero. Code and read-only data are readable. Dynamic accesses support byte,
  half-word and word widths, little-endian, unaligned and cross-word.
- Direct accesses check each byte's permissions at compile time. Dynamic
  accesses to unmapped bytes read zero and ignore writes; writes to read-only
  bytes are ignored. There are no runtime out-of-bounds exceptions and no
  `malloc`.
- Every mapped memory word occupies one stage1 cell. Contiguous runs are split
  into banks of at most `1 << 24` words; banks up to 65536 words use the 16-bit
  `f`/`F` form (`@`). Larger banks use the 24-bit form (`%`) with a base of
  at least 65536. Boundary words with partial permissions have separate
  checks. Only nonzero words need `Y` initializers, in runs of at most 1024
  words. Large zero-filled regions can therefore have small BF programs.
  Execution still needs a tape extending to the highest word touched, and
  a distant indexed access takes more loop iterations. See
  [DESIGN.md](DESIGN.md) for tape sizing and [LOWERING.md](LOWERING.md)
  for the cost of indexed access.
- Dynamic loads and stores end their basic block and call a shared service; the
  service returns to the continuation block through the outer dispatch loop.
  This keeps uncompressed BF and heatmap output bounded, at the cost of a
  service round trip per dynamic access.
- ecall service 3 reads one byte on demand and returns 0 on EOF. `printf` in
  `vm_stdio.h` writes through ecall service 2 and supports literal text, `%%`,
  `%s`, `%c`; an unsupported conversion writes the prefix and returns `-1`.
  Numeric and width formatting are not implemented.
- Floating point: RV32I / ILP32 is soft-float. Compile-time constant expressions
  (IEEE 754 bit patterns, constant arithmetic/comparison/conversion, `Inf`,
  `NaN`) are folded by GCC and run end-to-end. Runtime `float`/`double`
  operations call libgcc helpers such as `__addsf3`, `__nesf2`, `__floatsisf`;
  the `-nostdlib` link fails at assembly time with an undefined-symbol error.
  `printf` has no `%f`.
- Linux RV32 syscalls (`--linux-syscalls`) cover file/directory/descriptor,
  time, random, `uname` and process identity calls; see
  [SYSCALLS.md](SYSCALLS.md). Process creation/exec, `mmap`/`brk`, signals,
  `readv`/`writev`, `poll`, and other unsupported calls return `-ENOSYS`.
  Single I/O buffers are capped at 4096 bytes. Syscall buffers cannot point into
  executable code sections (treated as `-EFAULT`); they must be in RAM, data/BSS
  or read-only data.

## 4. stage1 instruction coverage (`stage1/s1_to_bf.py`)

The full stage1 specification is in [stage1/SPEC.md](stage1/SPEC.md). The
polyfill implements the subset below; unimplemented instructions raise
`LowerError` and include the offending instruction in the message. The
reference interpreter implements the full specification.

| Category | Implemented |
| --- | --- |
| Base | `+ - > < [ ] { } . , z ~` plus `>N#k` / `<N#k` |
| Immediate | `k a b A O X q r & \| ^ L J s t G H I u d e D E` with `#imm` |
| Absolute index | `c w q r & \| ^ * u d e s t` with `@k` |
| Indirect word access | `f F` with `@k` (base ≥ 256) or `%k` (base ≥ 65536) |
| Adjacent operand | `c w x q r & \| ^ * u d e s t` |
| Data | `YN@k:hex` |
| Not implemented | `g h i n` (unary shift / zero test), `MN#v` and `*N#v` (immediate multiply), `p P` (byte lanes) |

Unimplemented instructions raise `LowerError`; they are not silently
miscompiled. `stage2/rv32i_to_s1.py` does not emit them, so the end-to-end chain
is unaffected. `stage1/ref_s1.py` implements the full specification and is used
for differential testing.

## 5. Boundaries

- stage1 polyfill does not implement `g/h/i/n`, `M`, `p/P`; it raises an error
  for each.
- Runtime float/double arithmetic is unsupported (requires libgcc soft-float).
- Linux syscall mode has no process creation, signals, mmap/brk or vectored
  I/O; see [SYSCALLS.md](SYSCALLS.md).
- `compiler.py` uses GCC 15.2.0 output conventions and requires `-mno-relax`.
  Other GCC versions may emit unsupported directives or pseudo-instructions.
