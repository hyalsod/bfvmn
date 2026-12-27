# spike_rv32sim native run and BF build

[简体中文](SPIKE.zh.md)

[`sim/spike_rv32sim.c`](../sim/spike_rv32sim.c) is the freestanding RV32IMA
simulator used by the BF route. A host build is useful for checking the kernel,
DTB and console model before compiling the same source to Brainfuck.

## Native shell run

The host build uses `fread` for the kernel and DTB. With no `--input` option,
the simulator connects its emulated UART to the host terminal. The terminal is
put into byte mode so ash receives command bytes and remains responsible for
echoing and line editing:

```bash
gcc -O2 -Wall -Wextra -DSPIKE_HOST \
  examples/linux_kernel/sim/spike_rv32sim.c -o /tmp/spike_rv32sim_host

/tmp/spike_rv32sim_host \
  examples/linux_kernel/build/phase0/vmlinux.sim.bin \
  examples/linux_kernel/build/phase0/virt4m.dtb \
  --interactive
```

`spike_rv32sim` uses the 4 MiB `virt4m.dtb`. The 128 MiB reference model uses
`sim/virt.dtb` instead. A scripted console can be supplied with
`--input FILE`. Bytes from that file, or from the terminal, are held until the
simulator observes BusyBox ash writing its first `# ` prompt. The native
output then contains the `Run /init as init process` line, the ash banner, the
command echoes and the `/` result from `pwd`.

The default run has no instruction timeout. It returns after the guest writes
the structured exit mailbox. Use `--max-steps N` for a diagnostic limit. A
value of zero keeps the default unlimited behavior.

The current `virt4m.dtb` maps the test device at `0x00100000`. Linux syscon
poweroff writes `0x5555` at offset 0 and reboot writes `0x7777` at the same
offset. The panic notifier writes `0x42465001` at offset 4. The simulator
records the first matching write and reports it with the PC, privilege level
and mtime. A host report has this form:

```text
[spike_rv32sim] stopped after N instructions
reason=kernel panic
code=42465001
mmio=00100004
pc=...
priv=...
mtime=...
```

UART output remains visible on stdout and never changes the protocol stop
state. The BF build emits the same fields on its `spike: stopped` line.
`--max-steps` remains a diagnostic limit and is reported as
`reason=instruction limit`. A kernel without `CONFIG_BFVMN_SPIKE_EXIT` does
not generate the panic mailbox write.

The reference simulator has the same prompt-gated input behavior. Run its
wrapper with `bash examples/linux_kernel/scripts/test/test_sim.sh` when the
128 MiB image is available.

The complete native smoke test for this simulator is:

```bash
bash examples/linux_kernel/scripts/test/test_spike.sh
```

It compiles with `-DSPIKE_HOST`, boots the shell image, checks `pwd` and
`true`, then sends `exit`. PID 1 exiting invokes the panic notifier and writes
the mailbox value that ends the test without a timeout. The poweroff and
reboot variants are available as `test_spike_poweroff.sh` and
`test_spike_reboot.sh`. Their inputs use `exec poweroff -f` and
`exec reboot -f` because this nommu kernel shares memory between a forked
child and its parent; `-f` makes BusyBox call the reboot syscall directly so
the syscon driver performs the mailbox write. All four wrappers run the
simulator under `timeout` so a broken exit path fails instead of hanging.

## BF compilation

Compile the simulator with the Linux syscall transport:

```bash
python compiler.py examples/linux_kernel/sim/spike_rv32sim.c \
  -o examples/linux_kernel/build/phase0/spike_rv32sim_linux.bfc \
  --arch rv32im --ram-bytes 4096 --linux-syscalls
```

`--linux-syscalls` makes the BF program load the kernel and DTB through
`openat`, `read` and `close`. The startup transport also provides the guest
`argv` area used by the simulator. The console input file can be passed to
the runner with `--input` when a runtime measurement is needed:

```bash
build/bfr.exe --linux-syscalls --jit --no-cache --quiet \
  --max-tape 134217728 \
  --input examples/linux_kernel/scripts/test/shell.input \
  examples/linux_kernel/build/phase0/spike_rv32sim_linux.bfc
```

This milestone performs the `.bfc` compilation as the BF-side check. It does
not use BF execution as a shell validation. Native execution remains the
acceptance test for the prompt, `pwd` and `true` path.

## Input and machine-model boundaries

The host-only invocation accepts either `kernel.bin dtb` or `--hex input.hex`.
`--input FILE` supplies scripted console bytes. Omitting it uses the host
terminal. `--max-steps N` is an optional diagnostic limit and is unlimited by
default. The BF build reads the kernel and DTB from the paths selected by
`SPIKE_KERNEL_PATH` and `SPIKE_DTB_PATH`, then reads console bytes from the
Linux syscall transport. The simulator marks fd 0 as non-blocking; the runner
returns `-EAGAIN` when host stdin has no data, so both `--input FILE` and an
interactive host stdin work.

`CONFIG_BFVMN_SPIKE_EXIT` is enabled by the console and simulator kernel
configurations. If it is disabled, a panic mailbox write is not generated.

The model implements RV32IMA, M/U traps, CLINT, PLIC and the 8250 UART needed
by this nommu image. It does not implement compressed instructions, floating
point execution, an MMU, SMP, storage or networking. The native smoke test
uses ash built-ins. Commands that fork or exec another flat binary require
separate validation.
