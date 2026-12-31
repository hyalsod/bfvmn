#!/usr/bin/env bash
# Verify that BusyBox poweroff reaches the DTB syscon mailbox.
# The image runs a shell as PID 1 rather than a BusyBox init daemon, so the
# script uses `exec poweroff -f` to invoke the reboot syscall in PID 1 directly.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../../../.." && pwd)"
PHASE0="${PHASE0:-$REPO/examples/linux_kernel/build/phase0}"
KERNEL="${1:-$PHASE0/vmlinux.sim.bin}"
DTB="${2:-$PHASE0/virt16m.dtb}"
INPUT="${3:-$HERE/poweroff.input}"
DISK="${4:-$PHASE0/rootfs.${ROOTFS_TYPE:-ext2}}"
BIN="${SPIKE_RV32SIM:-/tmp/spike_rv32sim_poweroff}"
LOG="${SPIKE_LOG:-/tmp/spike_rv32sim_poweroff.log}"
TIMEOUT="${SPIKE_TIMEOUT:-120}"

gcc -O2 -Wall -Wextra -DSPIKE_HOST \
    -o "$BIN" "$HERE/../../sim/spike_rv32sim.c"
timeout "$TIMEOUT" "$BIN" "$KERNEL" "$DTB" --disk "$DISK" \
    --input "$INPUT" > "$LOG" 2>&1
grep -aq "Power down" "$LOG"
grep -aq "reason=power down" "$LOG"
grep -aq "code=00005555" "$LOG"
grep -aq "mmio=00100000" "$LOG"
echo "[spike_rv32sim] poweroff PASS"
