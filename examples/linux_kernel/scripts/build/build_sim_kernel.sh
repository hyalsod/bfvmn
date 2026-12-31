#!/usr/bin/env bash
# Build the S-mode MMU simulator kernel and device tree.
#
# The kernel boots in S-mode with Sv32 paging, uses SBI for timer/IPI/rfence,
# and mounts an ext2 or ext4 root disk over virtio-mmio. The raw image and
# DTB are placed in PHASE0 alongside the disk from make_rootfs.sh.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../../../.." && pwd)"
WORK="${WORK:-/root/phase0}"
SRC="$WORK/linux-6.12"
PHASE0="${PHASE0:-$REPO/examples/linux_kernel/build/phase0}"
ROOTFS_TYPE="${ROOTFS_TYPE:-ext2}"
CONFIG="$REPO/examples/linux_kernel/configs/sim-mmu-rv32.config"
DTS="$REPO/examples/linux_kernel/configs/virt16m.dts"
JOBS="${JOBS:-$(nproc)}"
CROSS="${CROSS_COMPILE:-riscv64-linux-gnu-}"

case "$ROOTFS_TYPE" in
    ext2) OUT="${OUT:-$WORK/out_mmu}" ;;
    ext4) OUT="${OUT:-$WORK/out_mmu_ext4}" ;;
    *) echo "ROOTFS_TYPE must be ext2 or ext4" >&2; exit 1 ;;
esac

for tool in dtc "${CROSS}gcc"; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "missing $tool; install the device tree and RISC-V build tools" >&2
        exit 1
    fi
done
if [ ! -f "$SRC/Makefile" ]; then
    echo "missing Linux 6.12 source tree at $SRC" >&2
    exit 1
fi

export KBUILD_BUILD_USER="${KBUILD_BUILD_USER:-kernel}"
export KBUILD_BUILD_HOST="${KBUILD_BUILD_HOST:-bfvmn.hyalsod.com}"
GIT_COMMIT="$(git -c safe.directory="$REPO" -C "$REPO" rev-parse --short=12 HEAD 2>/dev/null || true)"
if [ -z "${LOCALVERSION:-}" ] && [ -n "$GIT_COMMIT" ]; then
    LOCALVERSION="-g$GIT_COMMIT"
fi
export LOCALVERSION="${LOCALVERSION:-}"

for p in "$REPO/examples/linux_kernel/patches"/*.patch; do
    if patch -p1 -d "$SRC" --forward --dry-run --silent < "$p" >/dev/null 2>&1; then
        patch -p1 -d "$SRC" --forward --batch < "$p" >/dev/null
    elif ! patch -p1 -d "$SRC" --reverse --dry-run --silent < "$p" >/dev/null 2>&1; then
        echo "cannot apply or verify $(basename "$p") in $SRC; use a clean Linux 6.12 source tree" >&2
        exit 1
    fi
done

mkdir -p "$OUT" "$PHASE0"
cp "$CONFIG" "$OUT/.config"
"$SRC/scripts/config" --file "$OUT/.config" \
    --set-str CMDLINE "console=ttyS0 earlycon=uart8250,mmio,0x10000000 root=/dev/vda rw rootwait rootfstype=$ROOTFS_TYPE" \
    --disable EXT2_FS --disable EXT4_FS --enable "${ROOTFS_TYPE^^}_FS" \
    --enable CMDLINE_FORCE \
    --set-str INITRAMFS_SOURCE ""
make -C "$SRC" ARCH=riscv CROSS_COMPILE="$CROSS" O="$OUT" olddefconfig >/dev/null
make -C "$SRC" ARCH=riscv CROSS_COMPILE="$CROSS" O="$OUT" -j"$JOBS" Image \
    > "$OUT/build.log" 2>&1 || {
    tail -50 "$OUT/build.log" >&2
    exit 1
}

if [ "$(stat -c %s "$OUT/arch/riscv/boot/Image")" -gt $((10 * 1024 * 1024)) ]; then
    echo "RV32 Image exceeds the 10 MiB region between its entry and the DTB" >&2
    exit 1
fi
cp "$OUT/arch/riscv/boot/Image" "$PHASE0/vmlinux.sim.bin"
dtc -q -I dts -O dtb -o "$PHASE0/virt16m.dtb" "$DTS"
ls -l "$PHASE0/vmlinux.sim.bin" "$PHASE0/virt16m.dtb" "$OUT/vmlinux"
