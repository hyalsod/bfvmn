# spike_rv32sim native run and BF timing

[简体中文](SPIKE.zh.md)

This document records the native run of `examples/linux_kernel/sim/spike_rv32sim.c`
with the 4 MiB Linux image and DTB, the guest-instruction milestones of the
boot, and a rough timing projection for the BF-compiled `--linux-syscalls`
build. The BF-compiled simulator is currently the feasible route for booting
the Linux image; direct kernel lowering remains experimental.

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

./stage0/bfr/target/release/bfr.exe --linux-syscalls \
  --max-tape 134217728 examples/linux_kernel/build/phase0/spike_rv32sim_linux.bfc
```

The resulting `.bfc` is about 3.1 MB. Loading logs progress every 64 KiB;
guest execution logs every 10,000 guest instructions with the `spike:`
prefix. In a partial BF run, 131,072 bytes of the kernel loaded within
`2e15` BF steps (5.5 seconds of run time, about 32 seconds of bfr parse
time). Extrapolating to the full kernel plus DTB gives roughly `2e16` BF
steps, or about one minute of BF execution before the guest starts.

## BF timing projection

The observed BF run had executed 150,000 guest instructions by the time of
this estimate, about 6 minutes after launch. That corresponds to roughly
400 guest instructions per second; the table below uses 400 guest
instructions per second as a conservative rate. If the sustained rate is
closer to 500 guest instructions per second, scale the times by 0.8.

| Milestone | Total time from guest start | Remaining after 150,000 steps |
| --- | ---: | ---: |
| First kernel console output (427,332) | about 18 minutes | about 12 minutes |
| `Run /init as init process` (21,376,269) | about 14.8 hours | about 14.7 hours |
| `uname` output (22,270,640) | about 15.5 hours | about 15.4 hours |
| Kernel panic (22,284,533) | about 15.5 hours | about 15.4 hours |
| 120,000,000-instruction budget | about 83 hours (3.5 days) | about 83 hours |

These are estimates: the guest rate changes with the executed kernel paths,
and the BF build has about 1.5 minutes of parse and load time before the
first guest instruction. The native instruction counts are exact for this
kernel image and DTB.
