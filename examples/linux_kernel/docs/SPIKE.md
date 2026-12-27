# spike_rv32sim native run and BF timing

[简体中文](SPIKE.zh.md)

The [RV32IMA simulator](../sim/spike_rv32sim.c) runs the same kernel image
and DTB as a native executable and as a Brainfuck program. The native run
supplies boot milestones. The BF measurements cover file loading and the
first 500,000 guest instructions.

## Native build and run

The native build uses the host file loader (`fread`) and the reference
RV32IMA machine model:

```bash
gcc -O2 -Wall -Wextra -DSPIKE_HOST \
  examples/linux_kernel/sim/spike_rv32sim.c -o /tmp/spike_rv32sim_host.exe

/tmp/spike_rv32sim_host.exe \
  examples/linux_kernel/build/phase0/vmlinux.sim.bin \
  examples/linux_kernel/build/phase0/virt4m.dtb 120000000
```

Input sizes:

- kernel image `vmlinux.sim.bin`: 1,316,284 bytes;
- DTB `virt4m.dtb`: 5,036 bytes.

The run completes 120,000,000 guest instructions in about 1.06 seconds and
prints the full boot log, including `Run /init as init process`, the
`uname` line (`Linux (none) 6.12.0 ... riscv32`), and the expected
`Kernel panic - not syncing: Attempted to kill init!` after PID 1 exits.

## Loading cost and boot milestones

In the native build, loading the kernel and DTB is done by host `fread`
before `run_guest()` starts, so it consumes **0 guest/spike instructions**.
The guest starts directly at `0x80000000`.

Measured guest-instruction milestones (deterministic for this image and DTB):

| Milestone | Guest instructions |
| --- | ---: |
| First kernel console output (`Linux version ...`) | 427,332 |
| `Run /init as init process` | 21,376,269 |
| `Linux (none) 6.12.0 ... riscv32` (`uname` output) | 22,270,640 |
| `Kernel panic - not syncing: Attempted to kill init!` | 22,284,533 |
| Fixed execution budget stop (idle loop, `pc=800ca0d0`) | 120,000,000 |

At the 120,000,000-instruction stop, the state is
`pc=800ca0d0 priv=3 mtime=0000000007278eed`.

## BF `--linux-syscalls` build

The BF build can load the same two files directly through Linux syscalls
(`openat`/`read`/`close`) instead of reading the ASCII hex stream:

```bash
python compiler.py examples/linux_kernel/sim/spike_rv32sim.c \
  -o examples/linux_kernel/build/phase0/spike_rv32sim_linux.bfc \
  --arch rv32im --ram-bytes 4096 --linux-syscalls

./build/bfr.exe --linux-syscalls --jit --no-cache --quiet --max-tape 134217728 examples/linux_kernel/build/phase0/spike_rv32sim_linux.bfc
```

The simulator compiled to 3,230,049 bytes of `.bfc` containing 20,927,105,562
BF commands. Long runs of pointer moves account for much of the decoded text.
The simulator reports loading progress every 64 KiB and guest progress every
10,000 instructions. The latter count refers to RV32 instructions executed by
the simulator.

## BF startup and early kernel execution

For one Windows x86-64 release run, a host timer started immediately before
launching `bfr` and recorded elapsed time as each line reached the output
pipe. C compilation was complete before the timer started. The run used JIT
with the disk cache disabled and stopped at the 500,000-instruction report.

| First observed output | Seconds from launch |
| --- | ---: |
| `spike: starting guest` after loading kernel and DTB | 37.870 |
| `spike: guest steps=100000` | 42.241 |
| `Linux version 6.12.0` in the line containing the 430,000 report | 66.209 |
| `spike: guest steps=500000` | 71.409 |

The first 500,000 instructions took 33.539 s after guest startup. The rate
varies with the kernel path. The native table above gives the instruction
counts for later milestones such as `/init` and `uname`.
