# Linux kernel port (`examples/linux_kernel`)

[简体中文](README.zh.md)

This directory contains the bring-up work for running a real Linux kernel on
the bfvmn stack. It shrinks Linux 6.12 to a 32-bit `!MMU` M-mode image, builds
a tiny soft-float busybox userland, and boots the image on a small reference
RV32IMA machine model.

Directly lowering the whole kernel to Brainfuck is currently not practical:
the 4 MiB image produces a large native/BF program (about 19.0 MB `.bfc` and
6.16 billion BF commands) whose optimizer memory, runtime and missing
trap/interrupt/privilege/userland semantics prevent a full boot. The most
feasible route at present is the BF-compiled RV32IMA simulator
([`sim/spike_rv32sim.c`](sim/spike_rv32sim.c)), which interprets the kernel
image on the BF target. The native reference model remains the correctness
oracle.

In both the reference simulator and BF-compiled Spike, `/init` executes
busybox `bash` and prints:

```
Run /init as init process
Linux (none) 6.12.0 #2 Sat Dec 26 15:59:49 CST 2026 riscv32
Kernel panic - not syncing: Attempted to kill init! exitcode=0x00000000
```

The panic is expected: `bash -c 'uname -a'` exits after printing `uname`, and
PID 1 exiting panics the kernel.

## Quick start

Run all commands from the repository root. The prebuilt kernel image and DTB
are expected at `examples/linux_kernel/build/phase0/vmlinux.sim.bin` and
`examples/linux_kernel/build/phase0/virt4m.dtb`; the reference simulator uses
`examples/linux_kernel/sim/virt.dtb`. If these files are missing, rebuild
them with the scripts in [Build pipeline](#build-pipeline-wsl).

### 1. Native reference simulator (fast)

This is the correctness reference and boots the kernel in about one second:

```bash
bash examples/linux_kernel/scripts/test/test_sim.sh
```

Or compile and run it directly:

```bash
gcc -O2 -Wall -Wextra -o /tmp/rv32sim examples/linux_kernel/sim/rv32sim.c
/tmp/rv32sim examples/linux_kernel/build/phase0/vmlinux.sim.bin \
  examples/linux_kernel/sim/virt.dtb --max-insn 200000000
```

Expected output includes `Run /init as init process`,
`Linux (none) 6.12.0 ... riscv32`, the PID 1 panic, and `[rv32sim] PASS`
when using the wrapper script.

### 2. BF-compiled spike simulator (current feasible BF route)

Compile the freestanding simulator to `.bfc`:

```bash
python compiler.py examples/linux_kernel/sim/spike_rv32sim.c \
  -o examples/linux_kernel/build/phase0/spike_rv32sim_linux.bfc \
  --arch rv32im --ram-bytes 4096 --linux-syscalls
```

Run it with the BF runner (Windows uses `build/bfr.exe`; WSL/Linux uses
`stage0/bfr/target/release/bfr`):

```bash
build/bfr.exe --linux-syscalls --jit --no-cache --quiet --max-tape 134217728 \
  examples/linux_kernel/build/phase0/spike_rv32sim_linux.bfc
```

`--linux-syscalls` makes the simulator open and read the kernel/DTB files
directly; `spike:` progress lines show file loading and guest execution.
In a Windows x86-64 JIT run with disk caching disabled, `bfr` reached `/init`
in 183.64 s and printed `uname` in 192.62 s. Through 22,300,000 guest
instructions the simulator averaged 121,434 guest steps/s after loading.
See [docs/SPIKE.md](docs/SPIKE.md) for timing and validation. Use `Ctrl-C`
after the expected PID 1 panic to skip the idle loop. The default budget
is 120 million guest instructions. A nonzero `--max-steps` selects the
interpreter and limits BF steps.

## Layout

| Path | Purpose |
| --- | --- |
| [`docs/PLAN.md`](docs/PLAN.md) | route decision, constraints and work items |
| [`docs/SPIKE.md`](docs/SPIKE.md) | spike native run, boot milestones and BF measurements |
| [`docs/reports/`](docs/reports) | Phase 0 ELF statistics, stage2 trial and spike measurements |
| [`configs/minimal-nommu-rv32.config`](configs/minimal-nommu-rv32.config) | smallest kernel, no console or printk |
| [`configs/minimal-console-nommu-rv32.config`](configs/minimal-console-nommu-rv32.config) | adds 8250 console, printk, TTY, initrd and flat/script loaders |
| [`configs/sim-nommu-rv32.config`](configs/sim-nommu-rv32.config) | console config plus built-in command line and embedded initramfs |
| [`patches/`](patches) | two `binfmt_flat` fixes needed by static PIE userland |
| [`scripts/build/`](scripts/build) | kernel, musl, busybox, initramfs and sim image build scripts |
| [`scripts/tools/`](scripts/tools) | ELF/flat/input helpers and `libgcc_min.c` |
| [`scripts/experimental/`](scripts/experimental) | direct kernel lowering and stage2 trial scripts (not the current route) |
| [`scripts/test/`](scripts/test) | simulator and QEMU verification wrappers |
| [`sim/rv32sim.c`](sim/rv32sim.c) | reference RV32IMA simulator with CLINT, PLIC and 8250 UART |
| [`sim/spike_rv32sim.c`](sim/spike_rv32sim.c) | freestanding simulator for the BF-compiled path |
| [`sim/virt.dtb`](sim/virt.dtb) | QEMU `virt` device tree consumed by the kernel |
| [`build/`](build) | generated images, `.bfc` files and caches (gitignored) |

## Kernel minimization

The kernel is Linux 6.12 built from `tinyconfig` with the RISC-V options
needed by this milestone. The main choices are:

- 32-bit (`CONFIG_32BIT`), no MMU (`!MMU`), no SBI, kernel runs in M-mode;
- `CONFIG_LD_DEAD_CODE_DATA_ELIMINATION=y`, no SMP, no FPU, no C extension,
  no optional bit-manipulation/vector extensions;
- `CONFIG_BINFMT_FLAT=y` and `CONFIG_BINFMT_SCRIPT=y`, no ELF loader;
- the console variant enables only the 8250 UART through `SERIAL_OF_PLATFORM`
  plus printk and TTY, and nothing else from the driver tree.

Measured from [`docs/reports/report.min.txt`](docs/reports/report.min.txt) and
[`docs/reports/report.console.txt`](docs/reports/report.console.txt):

| Variant | Executable bytes | Instructions | Static blocks | Notes |
| --- | ---: | ---: | ---: | --- |
| `min` | 731,612 | 182,888 | 48,250 | no console/printk |
| `console` | 917,268 | 229,302 | 60,559 | 8250 console, TTY, flat loader |
| `sim` image | 1,316,284 raw bytes | - | - | `vmlinux.sim.bin`, includes 220,160-byte initramfs |

The final `vmlinux.sim.bin` is larger than the console code because it embeds
the busybox rootfs (`217,788`-byte flat busybox plus `/init` and device
nodes). Kernel code and initramfs are separate build inputs in the console
configuration.

## nommu flat loader patches

RISC-V nommu Linux has no mainline `elf2flt`, so userland is converted from a
static PIE ELF to bFLT by [`scripts/tools/elf_to_flat.py`](scripts/tools/elf_to_flat.py).
Two small loader changes are required:

- [`0001-riscv-flat-data-align.patch`](patches/0001-riscv-flat-data-align.patch)
  sets `FLAT_DATA_ALIGN` to 4 bytes on RISC-V. The generic 0x20 alignment
  would move the data segment relative to the text segment and break
  PC-relative addressing in the static PIE.
- [`0002-riscv-flat-minimal-auxv.patch`](patches/0002-riscv-flat-minimal-auxv.patch)
  pushes `AT_BASE`, `AT_ENTRY`, `AT_PAGESZ` and `AT_NULL` after `envp`. musl's
  `rcrt1.o` uses `AT_BASE` as the load bias for its `R_RISCV_RELATIVE`
  self-relocation loop; without an auxv the base is zero and the program
  faults at link-time addresses.

`build_kernel.sh` and `build_sim_kernel.sh` apply any patch that is not already
present in the kernel source tree.

## Userland

The musl.cc cross compiler defaults to `ilp32d` with the C extension. Because
the minimal kernel has no FPU and the simulator only implements 32-bit
instructions, userland is rebuilt for `rv32ima` + `ilp32`:

1. `build_musl_soft.sh` rebuilds musl `libc.a` and CRT objects with
   `-march=rv32ima -mabi=ilp32` into `/root/phase0/musl32-soft`.
2. The prebuilt toolchain only has hard-float `libgcc.a`.
   `libgcc_min.c` supplies the integer helpers plus no-op float/long-double
   stubs that satisfy the linker; the shell path never calls floating point.
3. busybox is configured with `CONFIG_ASH=y`, `CONFIG_BASH_IS_ASH=y`,
   `CONFIG_FEATURE_SH_STANDALONE=y`, `CONFIG_FEATURE_PREFER_APPLETS=y`, and a
   small applet set (`uname`, `echo`, `printf`, `cat`, `ls`, ...).
4. Static PIE is linked with `-static -pie` instead of `-static-pie`: the
   toolchain's `-static-pie` links against `libc.so` and leaves unresolved
   `R_RISCV_JUMP_SLOT` entries, while `-static -pie` links the static archive
   and emits only `R_RISCV_RELATIVE` relocations.
5. `/init` is `exec /bin/bash -c 'uname -a'`. busybox `bash` is the ash
   applet; a fully interactive multi-process shell is not yet validated in
   this nommu configuration.

## Reference simulator

[`sim/rv32sim.c`](sim/rv32sim.c) models the machine the kernel expects:

- 128 MiB RAM at `0x80000000`; kernel loaded at `0x80000000`, DTB at
  `0x87e00000` (passed in `a1`, hart ID in `a0`);
- RV32IMA + Zicsr, M and U privilege modes, traps, `mret`, `wfi`, `fence.i`,
  LR/SC and AMO instructions;
- CLINT at `0x02000000` with `mtime`/`mtimecmp` timer interrupts;
- PLIC at `0x0c000000` with two contexts and UART source 10;
- 8250 UART at `0x10000000`, including THRE/RX interrupt modelling so tty
  output works, not just polled console output.

Build and run it from WSL/Linux:

```bash
gcc -O2 -Wall -Wextra -o /tmp/rv32sim examples/linux_kernel/sim/rv32sim.c
/tmp/rv32sim examples/linux_kernel/build/phase0/vmlinux.sim.bin \
    examples/linux_kernel/sim/virt.dtb --max-insn 200000000
```

Or run the verification wrapper:

```bash
bash examples/linux_kernel/scripts/test/test_sim.sh
```

The wrapper compiles the model, boots the image, and checks for the
`Linux ... riscv32` line. The simulator exits after `--max-insn` instructions
(default 200,000,000) and prints a one-line stop report to stderr. `--debug`
prints trap transitions to stderr; `--input FILE` feeds bytes to the UART.

`virt.dtb` is generated by `qemu-system-riscv32 -M virt,dumpdtb=... -m 128M
-smp 1`. The kernel parses it for memory, CLINT, PLIC, UART and CPU nodes.

## Build pipeline (WSL)

The scripts assume sources, toolchain and intermediate outputs under
`/root/phase0` (`WORK=/root/phase0`), with this repository mounted at
`/mnt/c/Data/code/bfvmn` (`REPO`). They require `gcc`, `make`, `bison`,
`flex`, `bc`, `libssl-dev`, `libelf-dev`, `cpio`, `riscv64-linux-gnu-gcc`,
`qemu-system-riscv32`, and the musl.cc
`riscv32-linux-musl-cross` toolchain plus the musl and busybox source trees.

From a WSL shell at the repository root:

```bash
bash examples/linux_kernel/scripts/build/build_kernel.sh --variant console
bash examples/linux_kernel/scripts/build/build_musl_soft.sh
bash examples/linux_kernel/scripts/build/build_busybox.sh
bash examples/linux_kernel/scripts/build/make_initramfs.sh /root/phase0/rootfs.cpio
bash examples/linux_kernel/scripts/build/build_sim_kernel.sh
bash examples/linux_kernel/scripts/test/test_sim.sh
```

`build_kernel.sh` leaves the `min`/`console` ELF images in
`examples/linux_kernel/build/phase0/`. `build_sim_kernel.sh` copies
`vmlinux.sim.bin` to `/root/phase0`; the local copy under
`examples/linux_kernel/build/phase0/` is the one used by `test_sim.sh` here.
`test_bash_qemu.sh` builds the external cpio and runs the same userland under
QEMU for comparison.

## Known limits and next steps

- Direct kernel lowering is currently not technically practical. The 4 MiB
  image lowers to about 19.0 MB of `.bfc` with 6.16 billion BF commands, and
  trap/interrupt/privilege/userland semantics and optimizer memory remain
  blockers for a full boot. The experimental scripts stay under
  [`scripts/experimental/`](scripts/experimental); the BF-compiled spike
  simulator is the current feasible route.
- The reference simulator intentionally implements only 32-bit instructions
  and soft-float; compressed instructions and F/D arithmetic are absent.
- Interactive busybox shell commands that fork/exec a second flat binary are
  not validated on this nommu kernel; `/init` uses a single `exec` into bash.
- Long double and single/double float libgcc helpers are stubs and must not be
  executed; they exist only to satisfy static links of musl's printf/strtod
  code.
- There is no MMU, SMP, block layer, network stack, or general driver support.
  The timer model advances deterministically with instruction count.
