#!/usr/bin/env bash
# Build the Phase 0 minimal 32-bit RISC-V !MMU (M-mode) Linux kernels.
#
# Run inside a Linux environment (WSL2 or a container) with:
#   bison flex bc libssl-dev libelf-dev cpio rsync gcc-riscv64-linux-gnu
#
# Usage:
#   examples/linux_kernel/scripts/build/build_kernel.sh [--work DIR] [--variant min|console|all]
#
# The resulting vmlinux files are copied to
#   examples/linux_kernel/build/phase0/
# where the analyzer and stage2 trial scripts can read them.

set -euo pipefail

LINUX_VERSION="${LINUX_VERSION:-6.12}"
WORK="${WORK:-/root/phase0}"
VARIANT="all"
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../../../.." && pwd)"
CONFIG_DIR="$HERE/../../configs"
OUT_DIR="$REPO/examples/linux_kernel/build/phase0"
CROSS="${CROSS_COMPILE:-riscv64-linux-gnu-}"
MIRROR="${KERNEL_MIRROR:-https://mirrors.tencent.com/linux-kernel/v6.x}"
JOBS="${JOBS:-$(nproc)}"

export KBUILD_BUILD_USER="${KBUILD_BUILD_USER:-kernel}"
export KBUILD_BUILD_HOST="${KBUILD_BUILD_HOST:-bfvmn.hyalsod.com}"
GIT_COMMIT="$(git -c safe.directory="$REPO" -C "$REPO" rev-parse --short=12 HEAD 2>/dev/null || true)"
if [ -z "${LOCALVERSION:-}" ] && [ -n "$GIT_COMMIT" ]; then
    LOCALVERSION="-g$GIT_COMMIT"
fi
export LOCALVERSION="${LOCALVERSION:-}"

while [ $# -gt 0 ]; do
    case "$1" in
        --work) WORK="$2"; shift 2 ;;
        --variant) VARIANT="$2"; shift 2 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done

if ! command -v "${CROSS}gcc" >/dev/null 2>&1; then
    echo "missing ${CROSS}gcc; install gcc-riscv64-linux-gnu and bison/flex/bc/libssl-dev/libelf-dev" >&2
    exit 1
fi

mkdir -p "$WORK" "$OUT_DIR"
SRC="$WORK/linux-$LINUX_VERSION"
if [ ! -d "$SRC" ]; then
    TAR="$WORK/linux-$LINUX_VERSION.tar.xz"
    if [ ! -f "$TAR" ]; then
        echo "Downloading linux-$LINUX_VERSION ..."
        curl -fsSL --retry 5 --retry-delay 2 -o "$TAR" \
            "$MIRROR/linux-$LINUX_VERSION.tar.xz"
    fi
    echo "Extracting $TAR ..."
    tar -xf "$TAR" -C "$WORK"
fi

# Apply the nommu flat-loader patches if they are not present yet.
for p in "$HERE/../../patches"/*.patch; do
    if patch -p1 -d "$SRC" --dry-run --silent < "$p" >/dev/null 2>&1; then
        echo "Applying $(basename "$p") ..."
        patch -p1 -d "$SRC" < "$p" >/dev/null
    fi
done

build_one() {
    local name="$1" cfg="$2"
    local out="$WORK/out-$name"
    rm -rf "$out"
    mkdir -p "$out"
    cp "$CONFIG_DIR/$cfg" "$out/.config"
    make -C "$SRC" ARCH=riscv CROSS_COMPILE="$CROSS" O="$out" \
        olddefconfig >/dev/null
    echo "Building variant '$name' ..."
    make -C "$SRC" ARCH=riscv CROSS_COMPILE="$CROSS" O="$out" \
        -j"$JOBS" vmlinux >/dev/null
    cp "$out/vmlinux" "$OUT_DIR/vmlinux.$name"
    cp "$out/System.map" "$OUT_DIR/System.map.$name"
    echo "  -> $OUT_DIR/vmlinux.$name"
}

case "$VARIANT" in
    min) build_one min minimal-nommu-rv32.config ;;
    console) build_one console minimal-console-nommu-rv32.config ;;
    all)
        build_one min minimal-nommu-rv32.config
        build_one console minimal-console-nommu-rv32.config
        ;;
    *) echo "unknown variant: $VARIANT" >&2; exit 2 ;;
esac

echo "Done. Run:"
echo "  python examples/linux_kernel/scripts/tools/elf_reader.py examples/linux_kernel/build/phase0/vmlinux.min"
