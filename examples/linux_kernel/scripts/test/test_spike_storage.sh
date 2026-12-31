#!/usr/bin/env bash
# Test Sv32 page protections and disk writeback across two native boots.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../paths.sh"
KERNEL="${1:-$BUILD_DIR/vmlinux.sim.bin}"
DTB="${2:-$BUILD_DIR/virt16m.dtb}"
ROOTFS_TYPE="${ROOTFS_TYPE:-ext2}"
DISK="${3:-$BUILD_DIR/rootfs.$ROOTFS_TYPE}"
TIMEOUT="${SPIKE_TIMEOUT:-120}"
TEST_DIR="$(mktemp -d)"
trap 'rm -rf -- "$TEST_DIR"' EXIT

gcc -O2 -Wall -Wextra -DSPIKE_HOST \
    -o "$TEST_DIR/spike" "$HERE/../../sim/spike_rv32sim.c"
riscv64-linux-gnu-gcc -Os -Wall -Wextra -march=rv32ima -mabi=ilp32 \
    -static -nostdlib -fno-stack-protector -o "$TEST_DIR/mmu-check" "$HERE/mmu_check.c"
cp -- "$DISK" "$TEST_DIR/disk.img"
debugfs -w -R "write \"$TEST_DIR/mmu-check\" /mmu-check" "$TEST_DIR/disk.img"

cat > "$TEST_DIR/first.input" <<'EOF'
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
cat > "$TEST_DIR/second.input" <<'EOF'
set -e
test ! -e /tmp/spike-test
test ! -e /root/spike-test/original
cat /root/spike-test/symlink
printf '%s\n' snapshot-data > /root/spike-test/renamed
cat /root/spike-test/symlink
sync
exec poweroff -f
EOF

if ! timeout "$TIMEOUT" "$TEST_DIR/spike" "$KERNEL" "$DTB" \
        --disk-writeback "$TEST_DIR/disk.img" --no-progress \
        --input "$TEST_DIR/first.input" > "$TEST_DIR/first.log" 2>&1 ||
   ! grep -aFq " / $ROOTFS_TYPE rw," "$TEST_DIR/first.log" ||
   ! grep -aEq $'^(# )*sv32 mmap/cow/mprotect passed\r*$' "$TEST_DIR/first.log" ||
   ! grep -aq '^reason=reboot$' "$TEST_DIR/first.log"; then
    cat "$TEST_DIR/first.log" >&2
    exit 1
fi
cp -- "$TEST_DIR/disk.img" "$TEST_DIR/writeback.img"

if ! timeout "$TIMEOUT" "$TEST_DIR/spike" "$KERNEL" "$DTB" \
        --disk "$TEST_DIR/disk.img" --no-progress \
        --input "$TEST_DIR/second.input" > "$TEST_DIR/second.log" 2>&1 ||
   ! grep -aEq $'^(# )*durable-data\r*$' "$TEST_DIR/second.log" ||
   ! grep -aEq $'^(# )*snapshot-data\r*$' "$TEST_DIR/second.log" ||
   ! grep -aq '^reason=power down$' "$TEST_DIR/second.log"; then
    cat "$TEST_DIR/second.log" >&2
    exit 1
fi
if ! cmp -s "$TEST_DIR/disk.img" "$TEST_DIR/writeback.img"; then
    echo "snapshot mode modified the host disk image" >&2
    exit 1
fi
echo "[spike_rv32sim] Sv32, runtime mounts, $ROOTFS_TYPE writeback and snapshot isolation PASS"
