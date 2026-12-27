#!/usr/bin/env bash
# Compile the reference simulator and boot the minimal kernel with it.
# Verifies that /init starts BusyBox ash and accepts a small scripted input.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../../../.." && pwd)"
DEFAULT_KERNEL="$REPO/examples/linux_kernel/build/phase0/vmlinux.sim.bin"
KERNEL="${1:-$DEFAULT_KERNEL}"
DTB="${2:-$REPO/examples/linux_kernel/sim/virt.dtb}"
INPUT="${3:-$HERE/shell.input}"
BIN="${RV32SIM:-/tmp/rv32sim}"
LOG="${SIM_LOG:-/tmp/rv32sim.log}"
MAX_INSN="${MAX_INSN:-60000000}"
TIMEOUT="${SIM_TIMEOUT:-120}"

gcc -O2 -Wall -Wextra -o "$BIN" "$HERE/../../sim/rv32sim.c"
timeout "$TIMEOUT" "$BIN" "$KERNEL" "$DTB" --max-insn "$MAX_INSN" --input "$INPUT" > "$LOG" 2>&1
grep -aE "Run /init|built-in shell \(ash\)|# pwd|^true|^/" "$LOG" | tail -12
grep -aq "built-in shell (ash)" "$LOG"
grep -aq "# pwd" "$LOG"
grep -aq "^/" "$LOG"
grep -aq "^true" "$LOG"
if grep -aq "Segmentation fault\|unhandled signal" "$LOG"; then
    echo "[rv32sim] shell command failed" >&2
    exit 1
fi
echo "[rv32sim] PASS"
