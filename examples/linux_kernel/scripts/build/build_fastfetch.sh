#!/usr/bin/env bash
# Cross-build upstream fastfetch for the RV32IMA Linux guest. The simulator
# has no floating-point instructions, so libgcc must implement real soft float.
# Set FASTFETCH_TARBALL to use a local copy of the pinned upstream archive.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="${WORK:-/root/phase0}"
OUT="${OUT:-$WORK/fastfetch.riscv32}"
SOFT="${MUSL_SOFT:-$WORK/musl32-soft}"
UAPI="${RV32_UAPI:-$WORK/riscv32-linux-musl-cross/riscv32-linux-musl/include}"
CC="${RV32_CC:-riscv64-linux-gnu-gcc}"
RUNTIME_CC="${RV32_RUNTIME_CC:-riscv64-unknown-elf-gcc}"
JOBS="${JOBS:-$(nproc)}"

VERSION=2.74.0
CHECKSUM=a76d0c15d394115c313d00bc42a3ff4bb30dd3a8752230e348fd8b276c4263a0
CACHE="$WORK/fastfetch-work"
ARCHIVE="${FASTFETCH_TARBALL:-$CACHE/fastfetch-$VERSION.tar.gz}"

for tool in "$CC" cmake patch readelf; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "missing $tool" >&2
        exit 1
    fi
done
if [[ ! -f "$SOFT/lib/libc.a" || ! -f "$UAPI/linux/magic.h" ]]; then
    echo "missing RV32 musl or Linux UAPI headers; run build_musl_soft.sh first" >&2
    exit 1
fi
if [[ -z "${RV32_LIBGCC:-}" ]]; then
    if ! command -v "$RUNTIME_CC" >/dev/null 2>&1; then
        echo "missing $RUNTIME_CC; install gcc-riscv64-unknown-elf or set RV32_LIBGCC" >&2
        exit 1
    fi
    RV32_LIBGCC="$("$RUNTIME_CC" -march=rv32ima -mabi=ilp32 -print-libgcc-file-name)"
fi
if [[ ! -f "$RV32_LIBGCC" ]]; then
    echo "missing RV32 soft-float libgcc archive: $RV32_LIBGCC" >&2
    exit 1
fi

mkdir -p "$CACHE" "$(dirname "$OUT")"
BUILD="$(mktemp -d "$CACHE/build.XXXXXX")"
trap 'rm -rf -- "$BUILD"' EXIT
if [[ ! -f "$ARCHIVE" && -z "${FASTFETCH_TARBALL:-}" ]]; then
    curl --fail --silent --show-error --location --retry 2 \
        -o "$BUILD/upstream.tar.gz" \
        "https://codeload.github.com/fastfetch-cli/fastfetch/tar.gz/refs/tags/$VERSION"
    printf '%s  %s\n' "$CHECKSUM" "$BUILD/upstream.tar.gz" | sha256sum --check --status
    mv -f -- "$BUILD/upstream.tar.gz" "$ARCHIVE"
fi
if ! printf '%s  %s\n' "$CHECKSUM" "$ARCHIVE" | sha256sum --check --status; then
    echo "missing or invalid fastfetch $VERSION source archive: $ARCHIVE" >&2
    exit 1
fi
tar -xf "$ARCHIVE" -C "$BUILD"
SOURCE="$BUILD/fastfetch-$VERSION"
patch --silent -d "$SOURCE" -p1 < "$HERE/fastfetch-statvfs.patch"

CC="$(command -v "$CC")"
GCC_INCLUDE="$("$CC" -print-file-name=include)"
cat > "$BUILD/rv32.cmake" <<EOF
set(CMAKE_SYSTEM_NAME Linux)
set(CMAKE_SYSTEM_PROCESSOR riscv32)
set(CMAKE_C_COMPILER "$CC")
set(CMAKE_C_FLAGS_INIT "-march=rv32ima -mabi=ilp32 -nostdinc -isystem \"$GCC_INCLUDE\" -isystem \"$SOFT/include\" -isystem \"$UAPI\"")
set(CMAKE_EXE_LINKER_FLAGS_INIT "-nostdlib -static \"$SOFT/lib/crt1.o\" \"$SOFT/lib/crti.o\"")
set(CMAKE_C_STANDARD_LIBRARIES "-L\"$SOFT/lib\" -Wl,--start-group \"$SOFT/lib/libc.a\" \"$RV32_LIBGCC\" -Wl,--end-group \"$SOFT/lib/crtn.o\"")
set(CMAKE_FIND_ROOT_PATH "$SOFT")
set(CMAKE_FIND_ROOT_PATH_MODE_PROGRAM NEVER)
set(CMAKE_FIND_ROOT_PATH_MODE_LIBRARY ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_INCLUDE ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_PACKAGE ONLY)
EOF

# Keep the text modules and musl threads, and omit optional desktop, image
# and other libraries that are unavailable in the guest.
optional_libraries=(
    VULKAN WAYLAND XCB_RANDR XRANDR DRM VADRM VAX11 VDPAU GIO DCONF EET DBUS
    SQLITE3 RPM EGL GLX OPENCL FREETYPE ELF ZLIB LUA LIBZFS IMAGE_LOGO
)
options=()
for library in "${optional_libraries[@]}"; do
    options+=("-DENABLE_$library=OFF")
done

LOG="$CACHE/build.log"
if ! {
    cmake -S "$SOURCE" -B "$BUILD/out" \
        -DCMAKE_TOOLCHAIN_FILE="$BUILD/rv32.cmake" -DCMAKE_BUILD_TYPE=MinSizeRel \
        -DIS_MUSL=ON -DBINARY_LINK_TYPE=static -DSET_TWEAK=OFF \
        -DBUILD_FLASHFETCH=OFF -DENABLE_LTO=OFF "${options[@]}" &&
    cmake --build "$BUILD/out" --target fastfetch --parallel "$JOBS"
} > "$LOG" 2>&1; then
    tail -60 "$LOG" >&2
    exit 1
fi

install -m 755 "$BUILD/out/fastfetch" "$OUT"
readelf -h -A "$OUT" | sed -n '/Class:/p; /Machine:/p; /Flags:/p; /Tag_RISCV_arch:/p'
ls -l "$OUT"
