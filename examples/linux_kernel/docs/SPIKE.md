[简体中文](SPIKE.zh.md)

# Spike simulator

[spike_rv32sim.c](../sim/spike_rv32sim.c) models an RV32IMA machine with
M/S/U privilege, one hart, an instruction-driven timer, a PLIC, and an 8250
UART. The MMU Linux image starts in S-mode at `0x80400000` and uses SBI for
the timer. Sv32 walks both page-table levels and supports 4 KiB pages, 4 MiB
superpages, permission checks, and hardware updates of accessed and dirty
bits. Successful instruction and data translations are cached. Writing
`satp` or executing `sfence.vma` invalidates the caches. The machine has
16 MiB of RAM and models RV32IMA without compressed instructions, hardware
floating point, or a network adapter.

The instruction TLB has 64 entries and the data TLB has 16. Fetches,
loads and stores each remember their last successfully checked RAM page.
Traps, SYSTEM instructions and TLB flushes discard these shortcuts.
Fetches read the current instruction from RAM, so a write to code is
visible on the next fetch. Misaligned accesses and device I/O still use
the normal checks. Stores with an active LR/SC reservation check for
overlap using physical addresses.

## Console and block disk

From the repository root, after [building the images](../README.md), run:

```bash
gcc -O2 -Wall -Wextra -DSPIKE_HOST \
  examples/linux_kernel/sim/spike_rv32sim.c -o /tmp/spike_rv32sim_host

/tmp/spike_rv32sim_host examples/linux_kernel/build/vmlinux.sim.bin \
  examples/linux_kernel/build/virt16m.dtb \
  --disk examples/linux_kernel/build/rootfs.ext2 --no-progress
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
build_dir=examples/linux_kernel/build
disk="$(mktemp -d)/rootfs.ext2"
cp "$build_dir/rootfs.ext2" "$disk"

/tmp/spike_rv32sim_host "$build_dir/vmlinux.sim.bin" "$build_dir/virt16m.dtb" \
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

## Run the same kernel under Brainfuck

The [compiler](../../../compiler.py) can build the simulator as a compressed
Brainfuck program. Run the following from the repository root after building
the native executable above. The two invocations share the same arguments.
Set `BFR` to select a specific [runner](../../../stage0/bfr/README.md).

~~~bash
dir=examples/linux_kernel/build
python compiler.py examples/linux_kernel/sim/spike_rv32sim.c \
  --arch rv32im --linux-syscalls --ram-bytes 4096 -o "$dir/spike-linux.bfc"

set -- "$dir/vmlinux.sim.bin" "$dir/virt16m.dtb" --disk "$dir/rootfs.ext2" \
  --input examples/linux_kernel/scripts/test/poweroff.input \
  --progress-steps 10000 --max-steps 350000
/tmp/spike_rv32sim_host "$@"
"${BFR:-build/bfr}" --linux-syscalls --jit --max-tape 536870912 \
  "$dir/spike-linux.bfc" -- "$@"
~~~

After `--`, `--max-steps` limits guest RISC-V instructions. Before `--` it
limits Brainfuck steps in the runner. Compare the `pc`, `priv` and `mtime`
fields of corresponding progress lines. A stop at the instruction limit
can occur well before ash receives the [poweroff script](../scripts/test/poweroff.input).

With a nonzero guest limit, the BF simulator reads the DTB in full and
fetches 4 KiB pages of the kernel and disk on first access, including
writes. Keep the source files unchanged during the run. With no limit
it reads the images in full before starting. Disk writes stay in memory.
The BF disk must be nonempty, at most 4 MiB and a multiple of 512 bytes.
`--disk-writeback` is native only.

An explicit kernel and DTB pair starts without a disk unless `--disk` is
given. Without the pair, the BF simulator uses the three default paths
shown above and tolerates a missing default disk. `--input -` selects
stdin. `--no-progress` disables periodic guest reports.

To boot through shutdown, reuse `dir` and the compiled program above.
The script runs `exec poweroff -f` at the first ash prompt.

```bash
"${BFR:-build/bfr}" --linux-syscalls --word --stats-json --max-tape 536870912 \
  "$dir/spike-linux.bfc" -- "$dir/vmlinux.sim.bin" "$dir/virt16m.dtb" \
  --disk "$dir/rootfs.ext2" --input examples/linux_kernel/scripts/test/poweroff.input \
  --progress-steps 1000000 --max-steps 0
```

Check for `reason=power down code=00005555 mmio=00100000`. Divide the
stopped instruction count by the seconds from `spike: starting guest` to
`spike: stopped` for guest throughput. Record startup separately. The
runner reports `steps_per_second: null` on the word backend. Check for
`"backend":"word"` and a positive `jit_code_bytes` for native word execution.
Use `--jit` for a comparison that counts BF steps.

### Verify guest throughput

On x86-64, build `bfr` with `python stage0/build.py` and reuse the native
executable, BFC and ext2 images above. Run from the repository root.

```bash
python tests/bench_spike.py /tmp/spike_rv32sim_host "$dir/spike-linux.bfc" "$dir" \
  --steps 3000000 --progress 100000
python tests/bench_spike.py /tmp/spike_rv32sim_host "$dir/spike-linux.bfc" "$dir" \
  --repeat 3
```

The first command checks demand paging. The second runs through poweroff
three times. Each command runs the native reference once outside the timed
interval. The [script](../../../tests/bench_spike.py) checks progress lines,
UART bytes after removing carriage returns, the stop report and guest exit.
It prints one JSON record per successful run. `--backend jit` selects JIT
instead of the default `word`. Both require native code in this benchmark.
See the [measurements](../../../FINDINGS.md) for timing details.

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
