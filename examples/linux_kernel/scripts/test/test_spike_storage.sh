#!/usr/bin/env bash
# Test Sv32 page protections and disk writeback across two native boots.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PHASE0="${PHASE0:-$HERE/../../build/phase0}"
KERNEL="${1:-$PHASE0/vmlinux.sim.bin}"
DTB="${2:-$PHASE0/virt16m.dtb}"
ROOTFS_TYPE="${ROOTFS_TYPE:-ext2}"
DISK="${3:-$PHASE0/rootfs.$ROOTFS_TYPE}"
TIMEOUT="${SPIKE_TIMEOUT:-120}"
WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT

gcc -O2 -Wall -Wextra -DSPIKE_HOST \
    -o "$WORK/spike" "$HERE/../../sim/spike_rv32sim.c"
riscv64-linux-gnu-gcc -Os -Wall -Wextra -march=rv32ima -mabi=ilp32 \
    -static -nostdlib -fno-stack-protector -o "$WORK/mmu-check" "$HERE/mmu_check.c"
cp -- "$DISK" "$WORK/disk.img"
debugfs -w -R "write \"$WORK/mmu-check\" /mmu-check" "$WORK/disk.img"

cat > "$WORK/first.input" <<'EOF'
set -e
/mmu-check
grep -E ' / ext[24] rw,' /proc/mounts
grep -q ' /proc proc ' /proc/mounts
grep -q ' /sys sysfs ' /proc/mounts
grep -q ' /dev devtmpfs ' /proc/mounts
grep -q ' /dev/pts devpts ' /proc/mounts
grep -q ' /dev/shm tmpfs ' /proc/mounts
grep -q ' /run tmpfs ' /proc/mounts
grep -q ' /tmp tmpfs ' /proc/mounts
test -c /dev/ptmx
test -d /dev/fd
test -e /dev/stdin
test -e /dev/stdout
test -e /dev/stderr
test -d /sys/block/vda
printf '%s\n' volatile-data > /tmp/spike-test
test "$(cat /tmp/spike-test)" = volatile-data
mkdir /root/spike-test
printf '%s\n' durable-data > /root/spike-test/original
ln /root/spike-test/original /root/spike-test/link
mv /root/spike-test/link /root/spike-test/renamed
rm /root/spike-test/original
ln -s renamed /root/spike-test/symlink
sync
exec reboot -f
EOF
cat > "$WORK/second.input" <<'EOF'
set -e
test ! -e /tmp/spike-test
test ! -e /root/spike-test/original
cat /root/spike-test/symlink
printf '%s\n' snapshot-data > /root/spike-test/renamed
cat /root/spike-test/symlink
sync
exec poweroff -f
EOF

if ! timeout "$TIMEOUT" "$WORK/spike" "$KERNEL" "$DTB" \
        --disk-writeback "$WORK/disk.img" --no-progress \
        --input "$WORK/first.input" > "$WORK/first.log" 2>&1 ||
   ! grep -aFq " / $ROOTFS_TYPE rw," "$WORK/first.log" ||
   ! grep -aEq $'^(# )*sv32 mmap/cow/mprotect passed\r*$' "$WORK/first.log" ||
   ! grep -aq '^reason=reboot$' "$WORK/first.log"; then
    cat "$WORK/first.log" >&2
    exit 1
fi
cp -- "$WORK/disk.img" "$WORK/writeback.img"

if ! timeout "$TIMEOUT" "$WORK/spike" "$KERNEL" "$DTB" \
        --disk "$WORK/disk.img" --no-progress \
        --input "$WORK/second.input" > "$WORK/second.log" 2>&1 ||
   ! grep -aEq $'^(# )*durable-data\r*$' "$WORK/second.log" ||
   ! grep -aEq $'^(# )*snapshot-data\r*$' "$WORK/second.log" ||
   ! grep -aq '^reason=power down$' "$WORK/second.log"; then
    cat "$WORK/second.log" >&2
    exit 1
fi
if ! cmp -s "$WORK/disk.img" "$WORK/writeback.img"; then
    echo "snapshot mode modified the host disk image" >&2
    exit 1
fi
echo "[spike_rv32sim] Sv32, runtime mounts, $ROOTFS_TYPE writeback and snapshot isolation PASS"
