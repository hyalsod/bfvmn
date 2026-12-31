#!/usr/bin/env bash
# Verify that BusyBox reboot reaches the DTB syscon mailbox.
# The image runs a shell as PID 1 rather than a BusyBox init daemon, so the
# script uses `exec reboot -f` to invoke the reboot syscall in PID 1 directly.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../paths.sh"
KERNEL="${1:-$BUILD_DIR/vmlinux.sim.bin}"
DTB="${2:-$BUILD_DIR/virt16m.dtb}"
INPUT="${3:-$HERE/reboot.input}"
DISK="${4:-$BUILD_DIR/rootfs.${ROOTFS_TYPE:-ext2}}"
BIN="${SPIKE_RV32SIM:-/tmp/spike_rv32sim_reboot}"
LOG="${SPIKE_LOG:-/tmp/spike_rv32sim_reboot.log}"
TIMEOUT="${SPIKE_TIMEOUT:-120}"

gcc -O2 -Wall -Wextra -DSPIKE_HOST \
    -o "$BIN" "$HERE/../../sim/spike_rv32sim.c"
timeout "$TIMEOUT" "$BIN" "$KERNEL" "$DTB" --disk "$DISK" \
    --input "$INPUT" > "$LOG" 2>&1
grep -aq "Restarting system" "$LOG"
grep -aq "reason=reboot" "$LOG"
grep -aq "code=00007777" "$LOG"
grep -aq "mmio=00100000" "$LOG"
echo "[spike_rv32sim] reboot PASS"
