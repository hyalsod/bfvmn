#!/usr/bin/env bash
# Build the simulator-ready kernel image: same minimal nommu console kernel,
# with the tiny busybox rootfs embedded as initramfs and a built-in command
# line so the reference simulator only has to load kernel + DTB.
set -euo pipefail

WORK="${WORK:-/root/phase0}"
SRC="$WORK/linux-6.12"
OUT="${OUT:-$WORK/out_sim}"
ROOTFS="${ROOTFS:-$WORK/rootfs}"
REPO="${REPO:-/mnt/c/Data/code/bfvmn}"
CONFIG="$REPO/examples/linux_kernel/configs/minimal-console-nommu-rv32.config"

export KBUILD_BUILD_USER="${KBUILD_BUILD_USER:-kernel}"
export KBUILD_BUILD_HOST="${KBUILD_BUILD_HOST:-bfvmn.hyalsod.com}"
GIT_COMMIT="$(git -c safe.directory="$REPO" -C "$REPO" rev-parse --short=12 HEAD 2>/dev/null || true)"
if [ -z "${LOCALVERSION:-}" ] && [ -n "$GIT_COMMIT" ]; then
    LOCALVERSION="-g$GIT_COMMIT"
fi
export LOCALVERSION="${LOCALVERSION:-}"

for p in "$REPO/examples/linux_kernel/patches"/*.patch; do
    if patch -p1 -d "$SRC" --dry-run --silent < "$p" >/dev/null 2>&1; then
        patch -p1 -d "$SRC" < "$p" >/dev/null
    fi
done

mkdir -p "$OUT"
cp "$CONFIG" "$OUT/.config"
"$SRC/scripts/config" --file "$OUT/.config" \
    --set-str CMDLINE "console=ttyS0 earlycon=uart8250,mmio,0x10000000" \
    --enable CMDLINE_FORCE \
    --set-str INITRAMFS_SOURCE "$ROOTFS"
make -C "$SRC" ARCH=riscv CROSS_COMPILE=riscv64-linux-gnu- O="$OUT" olddefconfig >/dev/null
make -C "$SRC" ARCH=riscv CROSS_COMPILE=riscv64-linux-gnu- O="$OUT" -j"$(nproc)" vmlinux \
    > /tmp/build_sim.log 2>&1
riscv64-linux-gnu-objcopy -O binary "$OUT/vmlinux" "$WORK/vmlinux.sim.bin"
cp "$OUT/.config" "$REPO/examples/linux_kernel/configs/sim-nommu-rv32.config"
ls -l "$WORK/vmlinux.sim.bin" "$OUT/vmlinux"
