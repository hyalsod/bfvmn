#!/usr/bin/env bash
# Compile and run the freestanding spike simulator on the native host.
# The shell input is delivered through the emulated 8250 UART after ash's
# first prompt. `exit` lets PID 1 exit, which panics the kernel and makes the
# panic notifier write the exit mailbox that terminates this smoke test.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../../../.." && pwd)"
PHASE0="$REPO/examples/linux_kernel/build/phase0"
KERNEL="${1:-$PHASE0/vmlinux.sim.bin}"
DTB="${2:-$PHASE0/virt4m.dtb}"
INPUT="${3:-$HERE/shell.input}"
BIN="${SPIKE_RV32SIM:-/tmp/spike_rv32sim_host}"
LOG="${SPIKE_LOG:-/tmp/spike_rv32sim_host.log}"
TIMEOUT="${SPIKE_TIMEOUT:-120}"
gcc -O2 -Wall -Wextra -DSPIKE_HOST \
    -o "$BIN" "$HERE/../../sim/spike_rv32sim.c"
timeout "$TIMEOUT" "$BIN" "$KERNEL" "$DTB" --input "$INPUT" > "$LOG" 2>&1
grep -aE "Run /init|built-in shell \(ash\)|# pwd|^true|^/|Kernel panic" "$LOG" | tail -14
grep -aq "built-in shell (ash)" "$LOG"
grep -aq "# pwd" "$LOG"
grep -aq "^/" "$LOG"
grep -aq "^true" "$LOG"
grep -aq "Kernel panic" "$LOG"
grep -aq "reason=kernel panic" "$LOG"
grep -aq "code=42465001" "$LOG"
grep -aq "mmio=00100004" "$LOG"
echo "[spike_rv32sim] PASS"
