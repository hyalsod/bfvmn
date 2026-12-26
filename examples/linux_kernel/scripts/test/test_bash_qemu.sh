#!/usr/bin/env bash
# QEMU cross-check: boot the console kernel with the external cpio rootfs.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../../../.." && pwd)"
WORK="${WORK:-/root/phase0}"
KERNEL_ELF="${KERNEL_ELF:-$REPO/examples/linux_kernel/build/phase0/vmlinux.console}"
KERNEL_BIN="${KERNEL_BIN:-$WORK/vmlinux.console.bin}"
CPIO="$WORK/rootfs.cpio"

bash "$HERE/../build/make_initramfs.sh" "$CPIO"
riscv64-linux-gnu-objcopy -O binary "$KERNEL_ELF" "$KERNEL_BIN"

timeout 20 qemu-system-riscv32 -M virt -m 128M -smp 1 \
    -nographic -bios none -kernel "$KERNEL_BIN" \
    -initrd "$CPIO" \
    -append "console=ttyS0 earlycon=uart8250,mmio,0x10000000" \
    > /tmp/bash_qemu.log 2>&1 || true

grep -aE "Run /init|Linux .* riscv32|Kernel panic" /tmp/bash_qemu.log | tail -8
grep -aq "Linux .* riscv32" /tmp/bash_qemu.log && echo "[qemu] PASS"
