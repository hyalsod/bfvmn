# spike_rv32sim native run and BF timing

[简体中文](SPIKE.zh.md)

The [RV32IMA simulator](../sim/spike_rv32sim.c) runs the same kernel image
and DTB as a native executable and as a Brainfuck program. The native run
supplies boot milestones. The BF run checks the console and machine state
through 22,300,000 guest instructions, including the output of `uname -a`.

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

The 120,000,000-instruction run prints `Run /init as init process`, the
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

The simulator compiles to 1,043,289 bytes of `.bfc` encoding 5,141,217,182
BF commands. The compiler keeps literals close to the start of the tape and
uses five strides for the 24-bit word index into guest RAM. See the
[lowering cost model](../../../LOWERING.md).

The simulator keeps the live PC local to the fetch loop. It counts down to
the next timer transition, progress report or execution limit. At each
boundary it adds the elapsed ticks to `mtime` and the enabled CPU counters.
MMIO and SYSTEM instructions commit earlier ticks before accessing device
or CSR state, then force an interrupt check before the next fetch. For
example, a CSR write that inhibits `mcycle` affects the retiring instruction
while all earlier instructions retain the prior setting.

## BF boot timing

A Windows x86-64 release run used JIT with the disk cache disabled. A host
timer started immediately before launching `bfr` and timestamped complete
stdout lines. The build took 20.68 s separately. The simulator reports
every 64 KiB during loading and every 10,000 guest instructions thereafter.
Each guest step counts one RV32 instruction executed by Spike. The runner's
`--max-steps` option counts BF commands and selects the interpreter.

| Output observed | Seconds from launch |
| --- | ---: |
| `spike: starting guest` after loading kernel and DTB | 9.190 |
| `spike: guest steps=100000` | 10.077 |
| `Linux version 6.12.0` in the line containing the 430,000 report | 12.704 |
| `spike: guest steps=500000` | 13.333 |
| `Run /init as init process` | 183.645 |
| `Linux (none) 6.12.0 ... riscv32` | 192.616 |
| PID 1 exit panic | 192.712 |
| `spike: guest steps=22300000` | 192.829 |

The default and limited builds ran concurrently on the same machine. The
table records the default run through the 22,300,000 report. The average rate from
`starting guest` was `22,300,000 / (192.8292 - 9.1903)`, or **121,434 guest
steps/s**. The default 120,000,000-instruction budget includes the idle
loop after PID 1 exits.

For the separate limited run, set `MAX_GUEST_STEPS` to `22300000u`, rebuild
and add `--stats-json` to the runner command. The simulator reported the
stop state and returned status 0. The runner measured about `2.835e+15`
equivalent BF steps/s, including BF execution during file loading.

For comparison, build the native simulator with `SPIKE_PROGRESS_STEPS` set
to `10000u` and run it with a budget of `22300000`. All 2,230 reports matched
on step count, PC, privilege and `mtime`. The final report was
`pc=800ca558 priv=3 mtime=000000000154c64d`. A progress line can interrupt
a UART line. Remove the `spike:` reports including their line endings and
undo the Windows C runtime's stdout newline conversion for the native run.
The two UART streams matched byte for byte (3,003 bytes).
