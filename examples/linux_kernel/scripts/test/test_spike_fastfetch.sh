#!/usr/bin/env bash
# Run the upstream fastfetch executable from the guest root filesystem.
# The module output covers uname, procfs, RAM statistics, and disk usage.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PHASE0="${PHASE0:-$HERE/../../build/phase0}"
KERNEL="${1:-$PHASE0/vmlinux.sim.bin}"
DTB="${2:-$PHASE0/virt16m.dtb}"
ROOTFS_TYPE="${ROOTFS_TYPE:-ext2}"
DISK="${3:-$PHASE0/rootfs.$ROOTFS_TYPE}"
TIMEOUT="${SPIKE_TIMEOUT:-120}"
WORK="$(mktemp -d)"
LOG="${SPIKE_LOG:-$WORK/spike.log}"
trap 'rm -rf -- "$WORK"' EXIT

gcc -O2 -Wall -Wextra -DSPIKE_HOST \
    -o "$WORK/spike" "$HERE/../../sim/spike_rv32sim.c"

cat > "$WORK/input" <<'EOF'
set -e
grep '^PRETTY_NAME=' /etc/os-release
uname -r
/usr/bin/fastfetch --version
/usr/bin/fastfetch
/usr/bin/fastfetch --pipe true --logo none --structure OS:Kernel:CPU:Memory:Disk
mount -o remount,ro /dev/vda /
/usr/bin/fastfetch --pipe true --logo none --structure Disk
exec poweroff -f
EOF

if ! timeout "$TIMEOUT" "$WORK/spike" "$KERNEL" "$DTB" --disk "$DISK" \
        --no-progress --input "$WORK/input" > "$LOG" 2>&1; then
    cat "$LOG" >&2
    exit 1
fi

# Normalize terminal color and CRLF for assertions while preserving the raw log.
PLAIN="$WORK/spike.txt"
LC_ALL=C sed -E 's/\x1b\[[0-9;:]*m//g; s/\r$//' "$LOG" > "$PLAIN"
# Check the image's own build ID, even when the host has moved to another HEAD.
OS_NAME="$(sed -nE 's/^(# )*PRETTY_NAME="(Tapelet Linux [0-9]+\.[0-9]+\.[0-9]+(-g[0-9a-f]{8})?)"$/\2/p' "$PLAIN")"
RELEASE="$(sed -nE 's/^(# )*([0-9]+\.[0-9]+\.[0-9]+-tapelet-[^ ]+)$/\2/p' "$PLAIN")"
EXPECTED="${OS_NAME#Tapelet Linux }"
if [ -n "${LOCALVERSION:-}" ]; then
    EXPECTED="${EXPECTED%-g*}$LOCALVERSION"
fi
if ! grep -aEq '^(# )*fastfetch [0-9].*\(riscv\)' "$PLAIN" ||
   [ -z "$OS_NAME" ] || ! grep -aFq "OS: $OS_NAME riscv32" "$PLAIN" ||
   [[ "$RELEASE" != *"-tapelet-$EXPECTED" ]] ||
   ! grep -aFxq "Kernel: Linux $RELEASE" "$PLAIN" ||
   ! grep -aEq '^CPU: rv32ima' "$PLAIN" ||
   ! grep -aEq "^Disk [(]/[)]: [0-9].+ / [0-9].+$ROOTFS_TYPE$" "$PLAIN" ||
   ! grep -aEq "^(# )*Disk [(]/[)]: [0-9].+$ROOTFS_TYPE \[Read-only\]$" "$PLAIN" ||
   ! grep -aEq '^Memory: [0-9].+ / [0-9].+' "$PLAIN" ||
   ! grep -aq '^reason=power down$' "$PLAIN"; then
    cat "$PLAIN" >&2
    exit 1
fi

grep -aE '^(# )*(fastfetch [0-9]|OS: |Kernel: |CPU: |Memory: [0-9].+ / |Disk \(/\): )' "$PLAIN"
echo "[spike_rv32sim] fastfetch PASS"
