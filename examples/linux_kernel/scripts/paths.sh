#!/usr/bin/env bash
# Builders keep sources and intermediate files in WORK. Tests read the
# finished images from BUILD_DIR, relative to this example by default.
WORK="${WORK:-/root/linux_kernel}"
BUILD_DIR="${BUILD_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/build}"
