#!/usr/bin/env bash
# Assemble a tiny initramfs: busybox (flat) + /init script + device nodes.
# The kernel runs /init; /init replaces itself with an interactive ash shell
# on /dev/console.  Input/output is expected on the serial console.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../paths.sh"
REPO="$(cd "$HERE/../../../.." && pwd)"
source "$HERE/tapelet_release.sh"

ROOT="${ROOT:-$WORK/rootfs}"
OUT="${1:-$WORK/rootfs.cpio}"

mkdir -p "$ROOT/bin" "$ROOT/dev" "$ROOT/etc" "$ROOT/proc" "$ROOT/sys" "$ROOT/tmp"
rm -f "$ROOT/bin/sh" "$ROOT/bin/bash" "$ROOT/bin/uname" \
      "$ROOT/bin/echo" "$ROOT/bin/cat" "$ROOT/bin/ls" \
      "$ROOT/bin/pwd" "$ROOT/bin/true" "$ROOT/bin/false" \
      "$ROOT/bin/whoami"
ln -sf busybox "$ROOT/bin/sh"
ln -sf busybox "$ROOT/bin/bash"
ln -sf busybox "$ROOT/bin/uname"
ln -sf busybox "$ROOT/bin/echo"
ln -sf busybox "$ROOT/bin/cat"
ln -sf busybox "$ROOT/bin/ls"
ln -sf busybox "$ROOT/bin/pwd"
ln -sf busybox "$ROOT/bin/true"
ln -sf busybox "$ROOT/bin/false"
ln -sf busybox "$ROOT/bin/whoami"

cat > "$ROOT/etc/passwd" <<'EOF'
root:x:0:0:root:/root:/bin/sh
EOF
tapelet_os_release > "$ROOT/etc/os-release"

cat > "$ROOT/init" <<'EOF'
#!/bin/sh
exec /bin/sh -i </dev/console >/dev/console 2>&1
EOF
chmod 755 "$ROOT/init"

mknod -m 600 "$ROOT/dev/console" c 5 1 2>/dev/null || true
mknod -m 666 "$ROOT/dev/ttyS0" c 4 64 2>/dev/null || true
mknod -m 666 "$ROOT/dev/null" c 1 3 2>/dev/null || true

(cd "$ROOT" && find . -print0 | cpio --null -o -H newc --quiet --owner=0:0 > "$OUT")
ls -l "$OUT"
