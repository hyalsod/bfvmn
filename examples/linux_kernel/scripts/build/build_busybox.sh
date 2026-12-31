#!/usr/bin/env bash
# Build a soft-float rv32ima static-PIE busybox for the nommu kernel.
# Uses the soft-float musl libc from build_musl_soft.sh and the minimal
# libgcc replacement in libgcc_min.c (the musl.cc toolchain only has
# hard-float ilp32d libgcc).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../paths.sh"
TC="$WORK/riscv32-linux-musl-cross/bin"
SRC="$WORK/busybox-1.36.1"
SOFT="$WORK/musl32-soft"
OUT="${OUT:-$WORK/rootfs}"
REPO="${REPO:-/mnt/c/Data/code/bfvmn}"

export PATH="$TC:$PATH"
mkdir -p "$OUT/bin"
cd "$SRC"

# Build the minimal libgcc replacement (integer helpers + long double stubs).
"$TC/riscv32-linux-musl-gcc" -march=rv32ima -mabi=ilp32 -O2 -ffreestanding \
    -fno-builtin -c "$REPO/examples/linux_kernel/scripts/tools/libgcc_min.c" \
    -o "$WORK/libgcc_min.o"

make ARCH=riscv CROSS_COMPILE=riscv32-linux-musl- allnoconfig >/dev/null

python3 - <<PY
from pathlib import Path
p = Path('.config')
lines = p.read_text().splitlines()
want = {
    'CONFIG_LFS': 'y',
    'CONFIG_FEATURE_SH_STANDALONE': 'y',
    'CONFIG_FEATURE_PREFER_APPLETS': 'y',
    'CONFIG_FEATURE_SH_NOFORK': 'y',
    'CONFIG_SH_IS_ASH': 'y',
    'CONFIG_BASH_IS_ASH': 'y',
    'CONFIG_ASH': 'y',
    'CONFIG_ASH_BASH_COMPAT': 'y',
    'CONFIG_UNAME': 'y',
    'CONFIG_WHOAMI': 'y',
    'CONFIG_ECHO': 'y',
    'CONFIG_PRINTF': 'y',
    'CONFIG_CAT': 'y',
    'CONFIG_LS': 'y',
    'CONFIG_PWD': 'y',
    'CONFIG_TRUE': 'y',
    'CONFIG_FALSE': 'y',
    'CONFIG_SLEEP': 'y',
    'CONFIG_POWEROFF': 'y',
    'CONFIG_REBOOT': 'y',
    'CONFIG_CLEAR': 'y',
    'CONFIG_BUSYBOX_EXEC_PATH': '/bin/busybox',
    'CONFIG_STATIC': 'n',
    'CONFIG_PIE': 'n',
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

# The nommu kernel shares memory between fork parent and child, so the shell
# must run applets in-process instead of forking. Mark every enabled applet
# NOFORK so FEATURE_SH_NOFORK handles them without a child process. The
# //applet: comments feed include/applets.h generation during make.
replacements = [
    ('coreutils/cat.c',
     '//applet:IF_CAT(APPLET(cat, BB_DIR_BIN, BB_SUID_DROP))',
     '//applet:IF_CAT(APPLET_NOFORK(cat, cat, BB_DIR_BIN, BB_SUID_DROP, cat))'),
    ('coreutils/ls.c',
     '//applet:IF_LS(APPLET_NOEXEC(ls, ls, BB_DIR_BIN, BB_SUID_DROP, ls))',
     '//applet:IF_LS(APPLET_NOFORK(ls, ls, BB_DIR_BIN, BB_SUID_DROP, ls))'),
    ('coreutils/sleep.c',
     '//applet:IF_SLEEP(APPLET(sleep, BB_DIR_BIN, BB_SUID_DROP))',
     '//applet:IF_SLEEP(APPLET_NOFORK(sleep, sleep, BB_DIR_BIN, BB_SUID_DROP, sleep))'),
    ('init/halt.c',
     '//applet:IF_POWEROFF(APPLET_ODDNAME(poweroff, halt, BB_DIR_SBIN, BB_SUID_DROP, poweroff))',
     '//applet:IF_POWEROFF(APPLET_NOFORK(poweroff, halt, BB_DIR_SBIN, BB_SUID_DROP, poweroff))'),
    ('init/halt.c',
     '//applet:IF_REBOOT(  APPLET_ODDNAME(reboot,   halt, BB_DIR_SBIN, BB_SUID_DROP, reboot))',
     '//applet:IF_REBOOT(  APPLET_NOFORK(reboot,   halt, BB_DIR_SBIN, BB_SUID_DROP, reboot))'),
]
for rel, old, new in replacements:
    p = Path(rel)
    text = p.read_text()
    if old in text:
        p.write_text(text.replace(old, new))
    elif new not in text:
        raise SystemExit(f'missing applet entry in {rel}: {old}')

# PID 1 is the ash shell, not BusyBox init, so there is no init process to
# handle poweroff/reboot signals. Always call reboot() directly.
halt = Path('init/halt.c')
text = halt.read_text()
marker = '\tif (flags & 8) /* -w */\n\t\treturn EXIT_SUCCESS;\n'
patch = ('\n\t/* No init process runs on this nommu image; always call reboot(). */\n'
         '\tflags |= 4;\n')
if 'always call reboot()' not in text:
    if marker not in text:
        raise SystemExit('missing halt.c marker')
    halt.write_text(text.replace(marker, marker + patch, 1))
PY

yes '' | make ARCH=riscv CROSS_COMPILE=riscv32-linux-musl- oldconfig >/dev/null 2>&1 || true
make ARCH=riscv CROSS_COMPILE=riscv32-linux-musl- clean >/dev/null 2>&1 || true
EXTRA_LDLIBS="-nostdlib -static -pie -Wl,--undefined=main -Wl,$SOFT/lib/rcrt1.o -Wl,$SOFT/lib/crti.o -Wl,$SOFT/lib/crtn.o -Wl,$WORK/libgcc_min.o -L$SOFT/lib -lc"
make ARCH=riscv CROSS_COMPILE=riscv32-linux-musl- -j"$(nproc)" \
    CONFIG_EXTRA_LDLIBS="$EXTRA_LDLIBS" busybox \
    >/tmp/busybox_build.log 2>&1
cp busybox "$WORK/busybox.elf"
python3 "$REPO/examples/linux_kernel/scripts/tools/elf_to_flat.py" \
    "$WORK/busybox.elf" "$OUT/bin/busybox"
chmod 755 "$OUT/bin/busybox"
ls -l "$OUT/bin/busybox" "$WORK/busybox.elf"
file "$WORK/busybox.elf"
