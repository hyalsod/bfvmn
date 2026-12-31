#!/usr/bin/env bash
# Source after setting REPO to the bfvmn checkout. Both the guest filesystem
# and the kernel identify that checkout, independent of the Linux source tree.
TAPELET_VERSION=1.0.0
TAPELET_GIT_SUFFIX=
if [ -e "$REPO/.git" ] &&
   TAPELET_COMMIT="$(git -c safe.directory="$REPO" -C "$REPO" rev-parse --verify HEAD 2>/dev/null)"; then
    TAPELET_GIT_SUFFIX="-g${TAPELET_COMMIT:0:8}"
fi

# Set both components on the make command line so that a previously patched
# source tree cannot contribute a second distribution name. A user-supplied
# LOCALVERSION replaces only the kernel's Git suffix.
TAPELET_MAKE_ARGS=(
    "EXTRAVERSION=-tapelet-$TAPELET_VERSION"
    "LOCALVERSION=${LOCALVERSION:-$TAPELET_GIT_SUFFIX}"
)

# Disable automatic SCM tagging in the staged configuration. Its Git repository
# would describe the Linux checkout instead of the project building the image.
tapelet_kernel_config() {
    sed 's/^CONFIG_LOCALVERSION_AUTO=.*/# CONFIG_LOCALVERSION_AUTO is not set/' "$1"
}

# Keep VERSION_ID stable across commits for programs comparing releases.
tapelet_os_release() {
    local release="$TAPELET_VERSION$TAPELET_GIT_SUFFIX"
    cat <<EOF
NAME="Tapelet Linux"
ID=tapelet
VERSION_ID="$TAPELET_VERSION"
VERSION="$release"
PRETTY_NAME="Tapelet Linux $release"
EOF
}
