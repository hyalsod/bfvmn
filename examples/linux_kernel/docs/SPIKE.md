# Native Spike simulator

[简体中文](SPIKE.zh.md)

[spike_rv32sim.c](../sim/spike_rv32sim.c) models an RV32IMA machine with
M/S/U privilege, one hart, an instruction-driven timer, a PLIC, and an 8250
UART. The MMU Linux image starts in S-mode at `0x80400000` and uses SBI for
the timer. Sv32 walks both page-table levels and supports 4 KiB pages, 4 MiB
superpages, permission checks, and hardware updates of accessed and dirty
bits. Successful instruction and data translations are cached. Writing
`satp` or executing `sfence.vma` invalidates the caches. The machine has
16 MiB of RAM and models RV32IMA without compressed instructions, hardware
floating point, or a network adapter.

## Console and block disk

From the repository root, after [building the images](../README.md), run:

```bash
gcc -O2 -Wall -Wextra -DSPIKE_HOST \
  examples/linux_kernel/sim/spike_rv32sim.c -o /tmp/spike_rv32sim_host

/tmp/spike_rv32sim_host examples/linux_kernel/build/phase0/vmlinux.sim.bin \
  examples/linux_kernel/build/phase0/virt16m.dtb \
  --disk examples/linux_kernel/build/phase0/rootfs.ext2
```

`--input FILE` sends script bytes after the first ash prompt. Omitting it or
passing `--input -` connects stdin to the UART. The guest tty echoes input,
and the host displays it as it arrives. Type `poweroff -f` at the ash prompt
to stop the guest and return to the host shell. Plain `poweroff` sends a
signal to PID 1, which is ash and has no shutdown handler. The simulator translates
Windows Backspace to the guest tty's DEL character. `--max-steps N` is a
diagnostic instruction limit. `--progress-steps N` changes the interval
for progress lines, and `--no-progress` disables them.

`--disk FILE` loads a writable snapshot into host memory for that run.
`--disk-writeback FILE` uses the file as the backing store and persists guest
writes. In writeback mode, virtio flush requests synchronize the host file.
A native disk image must be a nonempty multiple of 512 bytes and smaller
than 2 GiB. The kernel mounts `/dev/vda` using the filesystem selected at build
time. For [the ext4 configuration](../README.md#journaled-ext4-root-disk), use
the matching kernel, DTB and `rootfs.ext4` in the command above.

### Keep files with `--disk-writeback`

From the repository root, with the host simulator already compiled, copy the
ext2 root image to a new directory and boot from the copy. Guest writes go
directly to `$disk`.

```bash
phase0=examples/linux_kernel/build/phase0
disk="$(mktemp -d)/rootfs.ext2"
cp "$phase0/rootfs.ext2" "$disk"

/tmp/spike_rv32sim_host "$phase0/vmlinux.sim.bin" "$phase0/virt16m.dtb" \
  --disk-writeback "$disk" --no-progress
```

At the guest's `#` prompt, write a file, sync, and power off.

```sh
printf '%s\n' 'saved' > /root/note
sync
poweroff -f
```

At the host prompt, rerun the simulator command with the same `$disk`.
In the guest, `cat /root/note` prints `saved`. Files written to `/tmp` and
`/run` are stored on tmpfs and do not persist across boots.

## Exit protocol

The first matching 32-bit write to the syscon test device stops the
simulator. The report contains the reason, value, address, guest PC,
privilege level, and timer value.

| Address | Value | Action |
| --- | --- | --- |
| `0x00100000` | `0x5555` | Power off |
| `0x00100000` | `0x7777` | Reboot |
| `0x00100004` | `0x42465001` | Kernel panic |
| `0x00100004` | `0x42465002` | Explicit halt |

The MMU kernel's `CONFIG_BFVMN_SPIKE_EXIT` notifier maps the panic mailbox
through the kernel MMU. The shell smoke test intentionally exits PID 1 to
trigger this path. The poweroff and reboot tests use the corresponding
syscon writes.
