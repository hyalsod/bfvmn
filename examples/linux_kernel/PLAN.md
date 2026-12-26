# Linux on Brainfuck plan

[简体中文](PLAN.zh.md)

This document records the working plan for the `examples/linux_kernel`
effort: booting a real minimal Linux kernel on a Brainfuck target built with
the bfvmn toolchain. It is updated when the chosen route changes.

## Goal and constraints

The target is the real Linux kernel, not a Linux-ABI replacement. The current
machine model is a single-hart RV32IMA core with M/S/U privilege, Zicsr,
CLINT, PLIC and an 8250 UART, running a nommu RV32 Linux 6.12 kernel with a
built-in initramfs. The reference model is
[`sim/rv32sim.c`](sim/rv32sim.c); it boots the image to
`/bin/bash -c 'uname -a'`.

The Brainfuck target has these constraints:

- freestanding C subset accepted by [`compiler.py`](../../compiler.py):
  no libc, no `malloc`, no file I/O, no 64-bit integers, no floating point;
- statically mapped memory: every mapped word occupies one stage1 cell, and
  BF code size depends on the distance between the current cell and the
  accessed cell;
- BF input reserves byte zero for EOF, so binary images must be transported
  as text (hex) through `vm_getbyte`;
- BF execution is much slower than native execution; correctness comes first
  for this milestone.

## Route

The immediate route is a full simulator written in the bfvmn C subset and
compiled to Brainfuck (`sim/spike_rv32sim.c`). The simulator interprets the
kernel image, so the kernel itself does not need to be lowered to BF yet.
This is an explicitly slow prototype used to prove that the Linux image can
run on a BF-compiled machine model.

Two later routes remain open after this spike:

1. direct kernel lowering: extend stage2 to cover the kernel's CSR, atomic,
   privileged and trap instructions, then compile the kernel to BF;
2. kernel-to-C-to-BF: statically translate kernel basic blocks to C and
   compile them with the existing C-to-BF path, keeping only a small runtime.

The simulator route is kept as the reference implementation and fallback,
not as the final performance path.

## Work items

### 1. Minimal BF-compatible simulator

`sim/spike_rv32sim.c` ports the reference model to the restricted C subset:

- guest RAM: 4 MiB at `0x80000000`, DTB at `0x80200000` (top minus 2 MiB);
- kernel and DTB are read from the BF input stream as ASCII hex: 8 hex
  digits for the little-endian kernel length, then kernel bytes, then DTB
  bytes until EOF;
- UART THR writes call `vm_putbyte`, so guest console output is BF stdout;
- 64-bit CLINT/mcycle state is represented as pairs of 32-bit words;
- execution stops after a fixed guest-instruction budget (120M for the
  current image) and returns from `main_`.

### 2. Large-memory support in the compiler

A 4 MiB guest RAM has 1,048,576 32-bit words. The original `f`/`F` indexed
access is limited to 16-bit offsets (65536 words per bank), so a large RAM
would split into many banks with far-apart base cells and produce enormous
BF programs. The compiler now supports a 24-bit indexed form:

- stage1 `fN%k` / `FN%k` uses a 24-bit index mask (0xFFFFFF) and a third walk
  level with stride `65536 * SLOT`; existing `fN@k` / `FN@k` keep the 16-bit
  mask and their existing code shape;
- stage2 raises `MEM_BANK_WORDS` to `1 << 24` and emits `%` for banks larger
  than 65536 words; large banks start at cell 65536 so the top-level rewind
  stays non-negative;
- the resulting 4 MiB test array compiles in about 15 s to a 455 KB `.bfc`
  and runs with a tape span of about 71 MB (`--max-tape 134217728`).

### 3. Validation

1. Native build of `spike_rv32sim.c` boots the 4 MiB DTB image and prints
   `Run /init as init process` and the `uname -a` line.
2. BF-compiled build is checked with a short host step budget to confirm
   early kernel output; a full BF boot is expected to be very slow and is
   not a gate for the spike.
3. Record size, compile time and measured throughput in
   [`phase0/sim_bf_spike.txt`](phase0/sim_bf_spike.txt) or a follow-up
   report.

Current status: native boot reaches `uname -a` within 120M guest
instructions.  The BF build is 776,471 bytes, compiles in about 16.8 s, and
loads the hex kernel/DTB stream in 6.53e15 BF steps (73.5 s).  A 5e16-step
BF run (170.7 s) has not yet reached the first kernel console message, so
full BF boot remains a long-running background experiment; the BF path is
verified for compilation, input loading and toy-guest UART output.

### 4. Direct kernel lowering

Direct lowering is the chosen main route. Stage2 now supports the privileged
subset needed by the kernel image: CSR read/write, RV32A atomics, `mret`,
`wfi`, `ebreak`, `fence`, a kernel-mode entry state and CLINT/UART MMIO hooks.
The build entry is `scripts/build_kernel_bf.py`:

```text
python examples/linux_kernel/scripts/build_kernel_bf.py \
  examples/linux_kernel/build/phase0/vmlinux.sim.elf \
  examples/linux_kernel/build/phase0/virt4m.dtb \
  examples/linux_kernel/build/phase0/kernel.s1 \
  examples/linux_kernel/build/phase0/kernel.bfc
```

The 4 MiB image currently lowers to 229,311 RISC-V instructions, a 23.1 MB
stage1 file and a 24.0 MB `.bfc` with 6,738,289,882 BF commands and
242,716,533 folded ops. Stage2 generation takes about 8 s and stage1-to-BF
streaming takes about 72 s. The main size reductions are:

- `NEXT` holds a block address; direct and indirect jumps both target the
  shared dispatch tree, so the separate indirect-jump tree is gone;
- dispatch leaves scan up to 16 block guards linearly, removing most
  binary-tree partition nodes;
- the kernel build maps guest RAM and compiler RAM as one contiguous writable
  bank, so the memory service has one `%` bank instead of many high-base banks;
- block-local constant tracking keeps only nearby cells on the static
  load/store fast path; far cells use the shared bank walk;
- indexed memory copies use a low temporary cell to avoid repeated
  low-to-high pointer sweeps in the emitted BF source;
- stage1 cell copies clear all destination bytes first and keep the copy
  temporary next to the source, reducing low/high pointer crossings;
- all RV32A read-modify-write opcodes share one bank-store expansion.

### 5. Execution backend status

`bfr`'s JIT/AOT native backend does not currently accelerate this program:

- `--max-steps N` with `N != 0` disables native compilation outright;
- AOT compiles the whole program only when the estimated image fits 32 MB;
  larger programs statically compile explicit loops (backward `JZ`/`JNZ`),
  cache loops and nearby glue as hot regions within a 48 MB budget, and the
  interpreter runs the rest;
- JIT starts in the interpreter and compiles a candidate hot region after its
  start pc has been entered 512 times, so only regions exercised by the run
  become native code; compiled hot regions are persisted in `.bfr_cache` and
  reused on later JIT runs;
- the kernel program still has 242,716,533 folded ops, and optimizer memory
  for it remains a practical limit;
- as a result, direct kernel runs have not produced kernel output yet.

The next step is reducing optimizer memory and IR size before attempting a full
direct-kernel boot. The simulator
spike remains the reference path for validating kernel/DTB input and UART
behavior.

## Files

- [`sim/rv32sim.c`](sim/rv32sim.c): native reference model;
- [`sim/spike_rv32sim.c`](sim/spike_rv32sim.c): BF-compatible simulator;
- [`phase0/sim_bf_spike.txt`](phase0/sim_bf_spike.txt): minimal spike
  measurements;
- [`scripts/make_spike_input.py`](scripts/make_spike_input.py): packs the
  kernel and DTB into the simulator's hex input stream;
- [`scripts/build_kernel_bf.py`](scripts/build_kernel_bf.py): lowers the
  kernel ELF and DTB directly to stage1 and `.bfc`;
- [`scripts/build_sim_kernel.sh`](scripts/build_sim_kernel.sh): kernel build
  entry;
- [`configs/sim-nommu-rv32.config`](configs/sim-nommu-rv32.config): kernel
  configuration.
