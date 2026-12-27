# Linux on Brainfuck plan

[简体中文](PLAN.zh.md)

This document records the working plan for the `examples/linux_kernel`
effort: booting a real minimal Linux kernel on a Brainfuck target built with
the bfvmn toolchain. It is updated when the chosen route changes.

## Goal and constraints

The target is the real Linux kernel, not a Linux-ABI replacement. The current
machine model is a single-hart RV32IMA core with M/S/U privilege, Zicsr,
CLINT, PLIC and an 8250 UART, running a nommu RV32 Linux 6.12 kernel with a
built-in initramfs. The machine model is implemented by
[`sim/spike_rv32sim.c`](../sim/spike_rv32sim.c); its native host build boots
the image to an interactive BusyBox ash shell.

The Brainfuck target has these constraints:

- freestanding C subset accepted by [`compiler.py`](../../../compiler.py):
  no libc, no `malloc`, no file I/O, no 64-bit integers, no floating point;
- statically mapped memory: every mapped word occupies one stage1 cell, and
  BF code size depends on the distance between the current cell and the
  accessed cell;
- BF input reserves byte zero for EOF, so binary images must be transported
  as text (hex) through `vm_getbyte`;
- BF execution is much slower than native execution; correctness comes first
  for this milestone.

## Route

The current feasible route is a full simulator written in the bfvmn C subset
and compiled to Brainfuck (`../sim/spike_rv32sim.c`). The simulator interprets
the kernel image, so the kernel itself does not need to be lowered to BF. It
is slow, but it preserves the full RV32IMA machine model needed by the image.

Directly lowering the kernel to BF is currently technically impractical.
Stage2 can lower the privileged instruction subset, but the resulting program
is very large, lacks complete trap/interrupt/privilege/userland semantics, and
faces optimizer-memory and runtime limits. The direct-lowering scripts remain
under `../scripts/experimental/` for experiments and future work.

Kernel-to-C-to-BF remains a possible future route, but is not implemented. The
simulator route is currently the most viable approach and the reference
implementation for validating kernel/DTB input and UART behavior.

## Work items

### 1. Minimal BF-compatible simulator

`../sim/spike_rv32sim.c` implements the machine model in the restricted C subset:

- guest RAM: 4 MiB at `0x80000000`, DTB at `0x80200000` (top minus 2 MiB);
- without `--linux-syscalls`, kernel and DTB are read from the BF input
  stream as ASCII hex: 8 hex digits for the little-endian kernel length,
  then kernel bytes, then DTB bytes until EOF;
- with `--linux-syscalls`, the BF build opens `SPIKE_KERNEL_PATH` and
  `SPIKE_DTB_PATH` (defaults
  `examples/linux_kernel/build/phase0/vmlinux.sim.bin` and
  `examples/linux_kernel/build/phase0/virt4m.dtb`, relative to the
  repository root) and loads them with `openat`/`read`, capped at 4096
  bytes per read by the syscall transport;
- load progress and periodic guest progress lines use the `spike:` prefix
  on the BF output stream; `--progress-steps N` and `--no-progress` control
  the periodic guest reports in host runs and, after `--`, in BF runs;
- UART THR writes call `vm_putbyte`, so guest console output is BF stdout;
- host and BF builds arm UART input after ash writes the first `# ` prompt,
  preventing `/init` setup from consuming command bytes; the host build polls
  terminal input while the BF build receives bytes through the syscall
  transport;
- the initramfs starts `/bin/sh -i`; BusyBox is built with
  `CONFIG_FEATURE_SH_NOFORK` and enabled applets are marked NOFORK, so commands
  such as `ls`, `uname` and `whoami` run in-process; the native smoke test
  sends `pwd` and `true` through the emulated console;
- 64-bit CLINT/mcycle state is represented as pairs of 32-bit words;
- the default execution has no guest-instruction timeout and returns when the
  guest writes the structured exit mailbox; an explicit `--max-steps` value
  remains available for diagnostics;
- the current spike DTB exposes `test@100000` at `0x00100000`. Offset 0 keeps
  the syscon values `0x5555` for poweroff and `0x7777` for reboot. Offset 4 is
  the panic mailbox, with `0x42465001` for panic and `0x42465002` for an
  explicit halt;
- UART text remains console output and never changes the protocol stop state;
- host and BF stop reports contain `reason`, `code`, `mmio`, `pc`, `priv` and
  `mtime` fields. The first matching exit write wins.

### 2. Large-memory support in the compiler

A 4 MiB guest RAM contains 1,048,576 words. The 24-bit `fN%k` and `FN%k`
operations let the simulator address it as one bank. Stage2 selects this form
above 65,536 words and places the bank at slot 65,536 or higher to keep the
rewind on the tape. Each bank can contain up to `1 << 24` words.

The walk uses strides of 65,536, 4,096, 256, 16 and 1 slots. The two low
bytes form four nibbles, each requiring at most 15 moves. The largest
stride generates long pointer runs even when few moves execute. See the
[lowering cost model](../../../LOWERING.md).

### 3. Validation

The native run feeds `pwd` and `true` after ash prints its first prompt, then
sends `exit`. With `CONFIG_BFVMN_SPIKE_EXIT`, the panic notifier writes the
panic mailbox and ends the run. `test_spike_poweroff.sh` and
`test_spike_reboot.sh` exercise the two syscon values. The BF-side milestone
compiles the same simulator to `.bfc` with Linux syscall transport. BF
execution is deferred until a separate performance and console-input
measurement.

### 4. Experimental direct kernel lowering

Direct lowering is not the current route. Stage2 supports the privileged
subset needed by the kernel image: CSR read/write, RV32A atomics, `mret`,
`wfi`, `ebreak`, `fence`, a kernel-mode entry state and CLINT/UART MMIO hooks,
but the resulting program is too large to be practical and the model lacks
complete trap, interrupt, privilege and userland execution semantics. The
experimental entry is `../scripts/experimental/build_kernel_bf.py`:

```text
python examples/linux_kernel/scripts/experimental/build_kernel_bf.py \
  examples/linux_kernel/build/phase0/vmlinux.sim.elf \
  examples/linux_kernel/build/phase0/virt4m.dtb \
  examples/linux_kernel/build/phase0/kernel.s1 \
  examples/linux_kernel/build/phase0/kernel.bfc
```

The 4 MiB image contained 229,311 RISC-V instructions. One Windows x86-64
build generated 26,829,738 stage1 characters in 11.9 s (`stage2 gen`). Streaming
translation and compression (`stage1->BF`) took 53.6 s for 6,161,798,947 BF
commands and a 19,009,857-byte `.bfc`. These timings cover the two generation
phases reported by the script. The generated code shares work across blocks.

- `NEXT` holds the block address for both direct and indirect jumps.
- The dispatch tree partitions addresses by one byte at a time. Each leaf
  checks at most four full block addresses.
- The kernel build maps guest RAM and compiler RAM as one contiguous
  writable bank, so the memory service handles a single `%` bank.
- Block-local constant tracking lets nearby cells use static loads and
  stores. Distant cells use the shared bank walk.
- Indexed memory copies use a low temporary cell to reduce long pointer
  moves. Stage1 cell copies keep the temporary next to the source.
- All RV32A read-modify-write opcodes share one bank-store expansion.

### 5. Execution backend status

A nonzero `--max-steps` selects the interpreter. To time JIT startup and
execution, use the simulator command in [SPIKE.md](SPIKE.md) and stop at a
chosen guest progress line. JIT tracks dispatches in 256-operation windows
with an initial threshold of 65,536 dispatches. AOT selects regions before
execution when the whole program exceeds its size estimate limit. The
[runner manual](../../../stage0/bfr/README.md) gives both code budgets and
cache rules.

Direct lowering still requires the optimizer to process the full kernel IR
before execution. The simulator uses a smaller RV32 program and implements
the traps and interrupts needed for the guest to boot.

## Files

- [`../sim/spike_rv32sim.c`](../sim/spike_rv32sim.c): native and BF-compatible simulator;
- [`SPIKE.md`](SPIKE.md) gives native milestones and BF timings.
- [`reports/sim_bf_spike.txt`](reports/sim_bf_spike.txt): spike measurements;
- [`../scripts/tools/make_spike_input.py`](../scripts/tools/make_spike_input.py):
  packs the kernel and DTB into the simulator's hex input stream;
- [`../scripts/experimental/build_kernel_bf.py`](../scripts/experimental/build_kernel_bf.py):
  experimental direct lowering of the kernel ELF and DTB to stage1 and `.bfc`;
- [`../scripts/build/build_sim_kernel.sh`](../scripts/build/build_sim_kernel.sh):
  kernel build entry;
- [`../configs/sim-nommu-rv32.config`](../configs/sim-nommu-rv32.config): kernel
  configuration.
