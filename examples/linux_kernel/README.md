# Linux kernel port (`examples/linux_kernel`)

[简体中文](README.zh.md)

This directory contains the bring-up work for running a real Linux kernel on
the bfvmn stack. It shrinks Linux 6.12 to a 32-bit `!MMU` M-mode image, builds
a tiny soft-float busybox userland, and boots the image on a small RV32IMA
machine model.

Directly lowering the whole kernel to Brainfuck is currently not practical:
the 4 MiB image produces a large native/BF program (about 19.0 MB `.bfc` and
6.16 billion BF commands) whose optimizer memory, runtime and missing
trap/interrupt/privilege/userland semantics prevent a full boot. The most
feasible route at present is the BF-compiled RV32IMA simulator
([`sim/spike_rv32sim.c`](sim/spike_rv32sim.c)), which interprets the kernel
image on the BF target. The native host build of the same simulator is used to
validate the kernel, DTB and console model before compiling to Brainfuck.

The initramfs starts BusyBox `ash` as PID 1. The spike simulator connects the
emulated 8250 console to the host terminal, so commands can be entered after
the first prompt. A short input file is also supported. BusyBox is built with
`CONFIG_FEATURE_SH_NOFORK` and marks the enabled applets NOFORK, so commands
such as `ls`, `uname`, `whoami`, `echo`, `cat` and `sleep` run inside the shell
process without forking. The default run ends when the guest writes a
structured panic, poweroff, reboot or halt event. A small smoke test runs the
`pwd` and `true` applets and then exits the shell:

```
Run /init as init process
BusyBox v1.36.1 (...) built-in shell (ash)
# pwd
true
/
exit
```

## Quick start

Run all commands from the repository root. The prebuilt kernel image and DTB
are expected at `examples/linux_kernel/build/phase0/vmlinux.sim.bin` and
`examples/linux_kernel/build/phase0/virt4m.dtb`. If these files are missing,
rebuild them with the scripts in [Build pipeline](#build-pipeline-wsl).

### 1. Native spike simulator (fast)

The host build boots the kernel in about one second. It uses the 4 MiB DTB,
checks the ash prompt, `pwd` and `true`, then waits for the kernel panic caused
by PID 1 exiting:

```bash
bash examples/linux_kernel/scripts/test/test_spike.sh
```

Or compile and run it directly:

```bash
gcc -O2 -Wall -Wextra -DSPIKE_HOST \
  examples/linux_kernel/sim/spike_rv32sim.c -o /tmp/spike_rv32sim_host
/tmp/spike_rv32sim_host examples/linux_kernel/build/phase0/vmlinux.sim.bin \
  examples/linux_kernel/build/phase0/virt4m.dtb \
  --input examples/linux_kernel/scripts/test/shell.input
```

To run the simulator with a live terminal, omit `--input`. The optional
`--max-steps N` argument is a diagnostic limit. It is unlimited by default.
`--progress-steps N` sets the interval of `spike: guest steps=...` reports and
`--no-progress` disables them; in the BF build pass these options after `--` as
guest arguments.

### Structured spike exit protocol

The current `virt4m.dtb` contains `test@100000` at `0x00100000`. The syscon
poweroff and reboot drivers write `0x5555` and `0x7777`, respectively, at
offset 0. The simulator also accepts `0x42465001` at `0x00100004` as the
panic mailbox value and `0x42465002` as an explicit halt value. The first
matching write stops the guest. Host and BF reports include the stop
`reason`, `code`, `mmio` address, `pc`, privilege level and `mtime`.

UART text remains visible for logs and never changes the protocol stop state.
The console and simulator kernel configurations enable `CONFIG_BFVMN_SPIKE_EXIT`,
and the panic notifier performs one 32-bit write without depending on UART
output or a user process.

`test_spike_poweroff.sh` and `test_spike_reboot.sh` verify the syscon mailbox
values. Because this nommu kernel shares memory between a forked child and its
parent, BusyBox is built with `CONFIG_FEATURE_SH_NOFORK` and its enabled
applets are marked NOFORK, so the shell runs them in-process. The build script
also patches `halt.c` to call `reboot()` directly because PID 1 is the shell,
not BusyBox init; `poweroff` and `reboot` therefore work with or without `-f`.
The input scripts use `exec poweroff -f` and `exec reboot -f` so the applet
replaces PID 1.

### 2. BF-compiled spike simulator (current feasible BF route)

Compile the freestanding simulator to `.bfc`:

```bash
python compiler.py examples/linux_kernel/sim/spike_rv32sim.c \
  -o examples/linux_kernel/build/phase0/spike_rv32sim_linux.bfc \
  --arch rv32im --ram-bytes 4096 --linux-syscalls
```

The BF runner can receive the same console script through `--input` (Windows
uses `build/bfr.exe`; WSL/Linux uses `stage0/bfr/target/release/bfr`):

```bash
build/bfr.exe --linux-syscalls --jit --no-cache --quiet --max-tape 134217728 \
  --input examples/linux_kernel/scripts/test/shell.input \
  examples/linux_kernel/build/phase0/spike_rv32sim_linux.bfc
```

`--linux-syscalls` makes the simulator open and read the kernel/DTB files
directly; `spike:` progress lines show file loading and guest execution. Run
the commands from the repository root because the simulator resolves the
kernel and DTB paths relative to the current directory.

With the current kernel image and a cold JIT run (`--jit --no-cache`, default
10,000-instruction progress output) on Windows, using an input file containing
`uname` and `exit`:

| Event | Time after process start | Guest instructions |
|---|---:|---:|
| bfr parse and optimize | 17.71s | - |
| kernel and DTB loaded via Linux syscalls | 20.60s | - |
| first kernel message (`Linux version ...`) | 24.29s | ~0.43M |
| shell prompt `# ` | 220.61s | 22.45M |
| `uname` output `Linux` | 221.13s | ~20k for the command |
| panic and simulator stop | 221.46s | 22.53M |

The run executes `592,868,410,074,709,343` BF steps in `203.68s`
(`run_seconds`), with `752` JIT regions and `8,379,049` bytes of generated
code; end-to-end wall time is `221.47s`. The guest execution phase averages
about 112,000 guest instructions per second (about 8.9 µs per guest
instruction), plus about 20.6s of startup (17.7s bfr parse, 2.8s kernel/DTB
load). The `uname` command takes about 0.27s from echoed input to output, or
about 0.52s from prompt to output. The native host simulator finishes the same
run in about 0.13-0.19s.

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
| [`sim/spike_rv32sim.c`](sim/spike_rv32sim.c) | freestanding simulator for the native and BF-compiled paths |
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
| `sim` image | 1,324,540 raw bytes | - | - | `vmlinux.sim.bin`, includes 225,280-byte initramfs |

The final `vmlinux.sim.bin` is larger than the console code because it embeds
the busybox rootfs (`221,884`-byte flat busybox plus `/init`, `/etc/passwd`
and device nodes). Kernel code and initramfs are separate build inputs in the
console configuration.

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
   `CONFIG_FEATURE_SH_STANDALONE=y`, `CONFIG_FEATURE_PREFER_APPLETS=y`,
   `CONFIG_FEATURE_SH_NOFORK=y`, `CONFIG_BUSYBOX_EXEC_PATH="/bin/busybox"`
   (there is no `/proc`), and a small applet set (`pwd`, `true`, `false`,
   `uname`, `whoami`, `echo`, `printf`, `cat`, `ls`, `sleep`, ...). The build
   script marks `cat`, `ls`, `sleep`, `poweroff` and `reboot` NOFORK in their
   `//applet:` lines so the shell never forks on this nommu kernel, and patches
   `halt.c` to call `reboot()` directly because PID 1 is ash rather than
   BusyBox init.
4. Static PIE is linked with `-static -pie` instead of `-static-pie`: the
   toolchain's `-static-pie` links against `libc.so` and leaves unresolved
   `R_RISCV_JUMP_SLOT` entries, while `-static -pie` links the static archive
   and emits only `R_RISCV_RELATIVE` relocations.
5. `/init` is `exec /bin/sh -i`. `/bin/sh` is the BusyBox ash applet, and the
   shell inherits the kernel console as its standard input, output and error.
   The native smoke test validates the `pwd` and `true` applets, then exits
   the shell so the kernel reports its terminal panic.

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
bash examples/linux_kernel/scripts/test/test_spike.sh
```

`build_kernel.sh` leaves the `min`/`console` ELF images in
`examples/linux_kernel/build/phase0/`. `build_sim_kernel.sh` copies
`vmlinux.sim.bin` to `/root/phase0`; `test_spike.sh` uses the local copy under
`examples/linux_kernel/build/phase0/`. `test_bash_qemu.sh` builds the external
cpio and runs the same userland under QEMU for comparison.

Both kernel build scripts set `KBUILD_BUILD_USER=kernel` and
`KBUILD_BUILD_HOST=bfvmn.hyalsod.com`, and the kernel Makefile patch sets
`EXTRAVERSION=-bfvmn`. The configs enable `CONFIG_LOCALVERSION_AUTO=y`; because
the kernel source tree is not a git repository, the build scripts read the
parent repository's 12-character commit id and pass it as `LOCALVERSION`
(`-g<commit>`). The resulting release string is
`6.12.0-bfvmn-g<commit>`, for example `6.12.0-bfvmn-g46eecb048b17`.

## Known limits and next steps

- Direct kernel lowering is currently not technically practical. The 4 MiB
  image lowers to about 19.0 MB of `.bfc` with 6.16 billion BF commands, and
  trap/interrupt/privilege/userland semantics and optimizer memory remain
  blockers for a full boot. The experimental scripts stay under
  [`scripts/experimental/`](scripts/experimental); the BF-compiled spike
  simulator is the current feasible route.
- The simulator intentionally implements only 32-bit instructions and
  soft-float; compressed instructions and F/D arithmetic are absent.
- The shell runs enabled BusyBox applets in-process (`ls`, `uname`, `whoami`,
  `echo`, `cat`, `sleep`, ...) via `CONFIG_FEATURE_SH_NOFORK`, so no second
  process is created. Long-running applets such as `sleep` or `cat` block the
  shell, and arbitrary external binaries that require fork/exec are not
  supported on this nommu kernel.
- Long double and single/double float libgcc helpers are stubs and must not be
  executed; they exist only to satisfy static links of musl's printf/strtod
  code.
- There is no MMU, SMP, block layer, network stack, or general driver support.
  The timer model advances deterministically with instruction count.
