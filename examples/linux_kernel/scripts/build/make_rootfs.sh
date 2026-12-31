#!/usr/bin/env bash
# Build the MMU root filesystem directory and a populated ext2 or ext4 disk image.
#
# The image contains a normal static-PIE BusyBox ELF and its applet links.
# An optional FASTFETCH path overrides the default $WORK/fastfetch.riscv32.
# The kernel mounts devtmpfs, then /sbin/init mounts the other runtime
# filesystems and replaces itself with interactive ash on the serial console.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../../../.." && pwd)"
WORK="${WORK:-/root/phase0}"
PHASE0="${PHASE0:-$REPO/examples/linux_kernel/build/phase0}"
BUSYBOX="${BUSYBOX:-$WORK/busybox.mmu.elf}"
ROOTFS_TYPE="${ROOTFS_TYPE:-ext2}"
OUT="${1:-$PHASE0/rootfs.$ROOTFS_TYPE}"

case "$ROOTFS_TYPE" in
    ext2) SIZE_MIB="${ROOTFS_MIB:-4}" ;;
    ext4) SIZE_MIB="${ROOTFS_MIB:-8}" ;;
    *) echo "ROOTFS_TYPE must be ext2 or ext4" >&2; exit 1 ;;
esac

if [ ! -f "$BUSYBOX" ]; then
    echo "missing $BUSYBOX; run build_busybox_mmu.sh first" >&2
    exit 1
fi

if [[ ! "$SIZE_MIB" =~ ^[1-9][0-9]{0,3}$ ]] ||
   ((SIZE_MIB < 4 || SIZE_MIB > 2047)); then
    echo "ROOTFS_MIB must be between 4 and 2047" >&2
    exit 1
fi
if [ "${FASTFETCH+x}" = x ] && [ ! -f "$FASTFETCH" ]; then
    echo "missing FASTFETCH binary: $FASTFETCH" >&2
    exit 1
fi
FASTFETCH="${FASTFETCH:-$WORK/fastfetch.riscv32}"

mkdir -p "$(dirname "$OUT")"
ROOT="$(mktemp -d)"
IMAGE="$(mktemp "$OUT.XXXXXX")"
trap 'rm -rf -- "$ROOT"; rm -f -- "$IMAGE"' EXIT
chmod 755 "$ROOT"
mkdir -p "$ROOT"/{bin,dev,etc,home,media,mnt,opt,proc,root,run,sbin,srv,sys,tmp}
mkdir -p "$ROOT"/{usr/bin,usr/sbin,var/cache,var/log,var/tmp}
chmod 700 "$ROOT/root"
chmod 1777 "$ROOT/tmp"
chmod 1777 "$ROOT/var/tmp"
cp "$BUSYBOX" "$ROOT/bin/busybox"
chmod 755 "$ROOT/bin/busybox"

for app in sh bash ash ls cat echo printf pwd true false uname whoami \
           sleep poweroff reboot mount umount mkdir rmdir rm cp mv ln \
           touch chmod head tail wc grep ps kill test basename dirname \
           env id hostname dmesg free df sync stat find tee dd tr cut seq clear; do
    ln -sf busybox "$ROOT/bin/$app"
done
ln -sf ../bin/busybox "$ROOT/sbin/poweroff"
ln -sf ../bin/busybox "$ROOT/sbin/reboot"
if [ -f "$FASTFETCH" ]; then
    install -m 755 "$FASTFETCH" "$ROOT/usr/bin/fastfetch"
fi

cat > "$ROOT/etc/passwd" <<'EOF'
root:x:0:0:root:/root:/bin/sh
EOF

cat > "$ROOT/etc/group" <<'EOF'
root:x:0:
tty:x:5:
EOF

ln -s /proc/mounts "$ROOT/etc/mtab"
ln -s /run "$ROOT/var/run"
ln -s /run/lock "$ROOT/var/lock"
cat > "$ROOT/etc/os-release" <<'EOF'
NAME="bfvmn Linux"
ID=bfvmn
PRETTY_NAME="bfvmn Linux"
EOF

cat > "$ROOT/sbin/init" <<'EOF'
#!/bin/sh
set -e
export PATH=/sbin:/bin:/usr/sbin:/usr/bin
export HOME=/root
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t tmpfs -o mode=0755 tmpfs /run
mkdir -p /dev/pts /dev/shm /run/lock
mount -t devpts -o gid=5,mode=0620 devpts /dev/pts
mount -t tmpfs -o mode=1777 tmpfs /dev/shm
mount -t tmpfs -o mode=1777 tmpfs /tmp
ln -s /dev/pts/ptmx /dev/ptmx 2>/dev/null || test -c /dev/ptmx
ln -s /proc/self/fd /dev/fd
ln -s fd/0 /dev/stdin
ln -s fd/1 /dev/stdout
ln -s fd/2 /dev/stderr
exec /bin/sh -i </dev/console >/dev/console 2>&1
EOF
chmod 755 "$ROOT/sbin/init"

mke2fs -q -t "$ROOTFS_TYPE" -b 1024 -E root_owner=0:0 -d "$ROOT" "$IMAGE" "${SIZE_MIB}M"
if ((EUID != 0)); then
    # mke2fs imports ownership from the staging directory.
    (cd "$ROOT" && find . -mindepth 1 -print) |
        while IFS= read -r entry; do
            printf 'set_inode_field %s uid 0\nset_inode_field %s gid 0\n' \
                "${entry#.}" "${entry#.}"
        done | debugfs -w -f /dev/stdin "$IMAGE" >/dev/null
fi
chmod 644 "$IMAGE"
mv -f -- "$IMAGE" "$OUT"
ls -l "$OUT"
