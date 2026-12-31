#!/usr/bin/env bash
# Compile and run the freestanding spike simulator on the native host.
# The shell input is delivered through the emulated 8250 UART after ash's
# first prompt. It exercises the S-mode MMU kernel, writable root filesystem,
# proc/sysfs/devtmpfs/tmpfs mounts, fork/exec pipelines and tmpfs writes.
# `exit` lets PID 1 exit, which panics the kernel and makes the panic
# notifier write the exit mailbox that terminates this smoke test.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../../../.." && pwd)"
PHASE0="${PHASE0:-$REPO/examples/linux_kernel/build/phase0}"
KERNEL="${1:-$PHASE0/vmlinux.sim.bin}"
DTB="${2:-$PHASE0/virt16m.dtb}"
INPUT="${3:-$HERE/shell.input}"
ROOTFS_TYPE="${ROOTFS_TYPE:-ext2}"
DISK="${4:-$PHASE0/rootfs.$ROOTFS_TYPE}"
BIN="${SPIKE_RV32SIM:-/tmp/spike_rv32sim_host}"
LOG="${SPIKE_LOG:-/tmp/spike_rv32sim_host.log}"
TIMEOUT="${SPIKE_TIMEOUT:-120}"
gcc -O2 -Wall -Wextra -DSPIKE_HOST \
    -o "$BIN" "$HERE/../../sim/spike_rv32sim.c"
timeout "$TIMEOUT" "$BIN" "$KERNEL" "$DTB" --disk "$DISK" \
    --input "$INPUT" > "$LOG" 2>&1
grep -aE "Mounted root|built-in shell \(ash\)|# pwd|^/$|Linux |root:x:0:0|proc on /proc|sysfs on /sys|devtmpfs on /dev|tmpfs on /tmp|mmu-ok|fs-data|Kernel panic" "$LOG" | tail -20
grep -aFq "VFS: Mounted root ($ROOTFS_TYPE filesystem)" "$LOG"
grep -aq "built-in shell (ash)" "$LOG"
grep -aq "# pwd" "$LOG"
grep -aqE $'^/\r*$' "$LOG"
grep -aq "riscv32" "$LOG"
grep -aq "root:x:0:0:root:/root:/bin/sh" "$LOG"
grep -aq "proc on /proc type proc" "$LOG"
grep -aq "sysfs on /sys type sysfs" "$LOG"
grep -aq "devtmpfs on /dev type devtmpfs" "$LOG"
grep -aq "tmpfs on /tmp type tmpfs" "$LOG"
grep -aq "tmpfs on /run type tmpfs" "$LOG"
grep -aq "devpts on /dev/pts type devpts" "$LOG"
grep -aq "tmpfs on /dev/shm type tmpfs" "$LOG"
grep -aqE $'^(# )*mmu-ok\r*$' "$LOG"
grep -aqE $'^(# )*fs-data\r*$' "$LOG"
grep -aq "Kernel panic" "$LOG"
grep -aq "reason=kernel panic" "$LOG"
grep -aq "code=42465001" "$LOG"
grep -aq "mmio=00100004" "$LOG"
echo "[spike_rv32sim] PASS"
