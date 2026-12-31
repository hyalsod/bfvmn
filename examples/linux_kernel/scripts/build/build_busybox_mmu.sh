#!/usr/bin/env bash
# Build a soft-float rv32ima static-PIE BusyBox ELF for the MMU kernel.
# Uses the soft-float musl libc from build_musl_soft.sh and the minimal
# libgcc replacement in libgcc_min.c (the musl.cc toolchain only ships
# hard-float ilp32d libgcc).  The result is a normal ELF executable loaded by
# the kernel's binfmt_elf, so shell pipelines and fork/exec work normally.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../../../.." && pwd)"
WORK="${WORK:-/root/phase0}"
TC="$WORK/riscv32-linux-musl-cross/bin"
SRC="${BUSYBOX_SRC:-$WORK/busybox-mmu}"
SOFT="$WORK/musl32-soft"
OUT="${OUT:-$WORK/busybox.mmu.elf}"

export PATH="$TC:$PATH"

if [ ! -d "$SRC" ]; then
    mkdir -p "$SRC"
    tar -xf "$WORK/busybox-1.36.1.tar.bz2" -C "$SRC" --strip-components=1
fi

# Build the minimal libgcc replacement (integer helpers + long double stubs).
"$TC/riscv32-linux-musl-gcc" -march=rv32ima -mabi=ilp32 -O2 -ffreestanding \
    -fno-builtin -c "$REPO/examples/linux_kernel/scripts/tools/libgcc_min.c" \
    -o "$WORK/libgcc_min.o"

cd "$SRC"
make ARCH=riscv CROSS_COMPILE=riscv32-linux-musl- allnoconfig >/dev/null

python3 - <<PY
from pathlib import Path
p = Path('.config')
lines = p.read_text().splitlines()
want = {
    'CONFIG_LFS': 'y',
    'CONFIG_SH_IS_ASH': 'y',
    'CONFIG_BASH_IS_ASH': 'y',
    'CONFIG_BASH_IS_NONE': 'n',
    'CONFIG_ASH': 'y',
    'CONFIG_ASH_BASH_COMPAT': 'y',
    'CONFIG_LS': 'y',
    'CONFIG_CAT': 'y',
    'CONFIG_ECHO': 'y',
    'CONFIG_PRINTF': 'y',
    'CONFIG_PWD': 'y',
    'CONFIG_TRUE': 'y',
    'CONFIG_FALSE': 'y',
    'CONFIG_UNAME': 'y',
    'CONFIG_WHOAMI': 'y',
    'CONFIG_SLEEP': 'y',
    'CONFIG_POWEROFF': 'y',
    'CONFIG_REBOOT': 'y',
    'CONFIG_MOUNT': 'y',
    'CONFIG_UMOUNT': 'y',
    'CONFIG_MKDIR': 'y',
    'CONFIG_RMDIR': 'y',
    'CONFIG_RM': 'y',
    'CONFIG_CP': 'y',
    'CONFIG_MV': 'y',
    'CONFIG_LN': 'y',
    'CONFIG_TOUCH': 'y',
    'CONFIG_CHMOD': 'y',
    'CONFIG_HEAD': 'y',
    'CONFIG_TAIL': 'y',
    'CONFIG_WC': 'y',
    'CONFIG_GREP': 'y',
    'CONFIG_PS': 'y',
    'CONFIG_KILL': 'y',
    'CONFIG_TEST': 'y',
    'CONFIG_BASENAME': 'y',
    'CONFIG_DIRNAME': 'y',
    'CONFIG_ENV': 'y',
    'CONFIG_ID': 'y',
    'CONFIG_HOSTNAME': 'y',
    'CONFIG_DMESG': 'y',
    'CONFIG_FREE': 'y',
    'CONFIG_DF': 'y',
    'CONFIG_SYNC': 'y',
    'CONFIG_STAT': 'y',
    'CONFIG_FIND': 'y',
    'CONFIG_TEE': 'y',
    'CONFIG_DD': 'y',
    'CONFIG_TR': 'y',
    'CONFIG_CUT': 'y',
    'CONFIG_SEQ': 'y',
    'CONFIG_CLEAR': 'y',
    'CONFIG_BUSYBOX_EXEC_PATH': '/bin/busybox',
    'CONFIG_STATIC': 'n',
    'CONFIG_PIE': 'n',
    # Exercise the normal fork/exec path instead of running applets in-process.
    'CONFIG_FEATURE_SH_STANDALONE': 'n',
    'CONFIG_FEATURE_PREFER_APPLETS': 'n',
    'CONFIG_FEATURE_SH_NOFORK': 'n',
    'CONFIG_EXTRA_CFLAGS': '-march=rv32ima -mabi=ilp32 -I$SOFT/include',
    'CONFIG_EXTRA_LDFLAGS': '',
    'CONFIG_EXTRA_LDLIBS': '',
}
out = []
seen = set()
for line in lines:
    key = None
    if line.startswith('CONFIG_') and '=' in line:
        key = line.split('=', 1)[0]
    elif line.startswith('# CONFIG_') and line.endswith(' is not set'):
        key = line[2:-len(' is not set')]
    if key is not None and key in want:
        seen.add(key)
        val = want[key]
        if val == 'y':
            out.append(f'{key}=y')
        elif val == 'n':
            out.append(f'# {key} is not set')
        else:
            out.append(f'{key}="{val}"')
        continue
    out.append(line)
for key, val in want.items():
    if key not in seen:
        if val == 'y':
            out.append(f'{key}=y')
        elif val == 'n':
            out.append(f'# {key} is not set')
        else:
            out.append(f'{key}="{val}"')
p.write_text('\n'.join(out) + '\n')
PY

make ARCH=riscv CROSS_COMPILE=riscv32-linux-musl- oldconfig < <(yes '') >/dev/null
EXTRA_LDLIBS="-nostdlib -static -pie -Wl,--undefined=main -Wl,$SOFT/lib/rcrt1.o -Wl,$SOFT/lib/crti.o -Wl,$SOFT/lib/crtn.o -Wl,$WORK/libgcc_min.o -L$SOFT/lib -lc"
make ARCH=riscv CROSS_COMPILE=riscv32-linux-musl- -j"$(nproc)" \
    CONFIG_EXTRA_LDLIBS="$EXTRA_LDLIBS" busybox \
    >"$WORK/busybox_mmu_build.log" 2>&1 || {
    tail -50 "$WORK/busybox_mmu_build.log" >&2
    exit 1
}
cp busybox "$OUT"
chmod 755 "$OUT"
ls -l "$OUT"
file "$OUT"
