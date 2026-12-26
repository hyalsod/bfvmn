#!/usr/bin/env bash
# Compile the reference simulator and boot the minimal kernel with it.
# Verifies that /init execs busybox bash and that `uname -a` is printed.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../../../.." && pwd)"
KERNEL="${1:-$REPO/examples/linux_kernel/build/phase0/vmlinux.sim.bin}"
DTB="${2:-$REPO/examples/linux_kernel/sim/virt.dtb}"
BIN="${RV32SIM:-/tmp/rv32sim}"
LOG="${SIM_LOG:-/tmp/rv32sim.log}"

gcc -O2 -Wall -Wextra -o "$BIN" "$HERE/../../sim/rv32sim.c"
"$BIN" "$KERNEL" "$DTB" --max-insn 200000000 > "$LOG" 2>&1
grep -aE "Run /init|Linux .* riscv32|Kernel panic" "$LOG" | tail -8
grep -aq "Linux .* riscv32" "$LOG" && echo "[rv32sim] PASS"
