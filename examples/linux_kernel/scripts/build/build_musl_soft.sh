#!/usr/bin/env bash
# Build a soft-float rv32ima static musl libc using the musl.cc cross gcc.
# The prebuilt musl.cc toolchain defaults to ilp32d (double-float) with the
# C extension; the nommu kernel has no FPU and the simulator should not need
# compressed instructions, so rebuild libc.a with -march=rv32ima -mabi=ilp32.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../paths.sh"
TC="$WORK/riscv32-linux-musl-cross/bin"
SRC="$WORK/musl-1.2.5"
PREFIX="$WORK/musl32-soft"
CFLAGS="-march=rv32ima -mabi=ilp32 -O2"

cd "$SRC"
export PATH="$TC:$PATH"
CC=riscv32-linux-musl-gcc
./configure --target=riscv32-linux-musl --host=riscv32-linux-musl \
    --prefix="$PREFIX" --disable-shared --enable-static
make clean >/dev/null 2>&1 || true
make -j"$(nproc)" CFLAGS="$CFLAGS"
make install
ls -l "$PREFIX/lib/libc.a"
