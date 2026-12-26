#!/usr/bin/env python3
"""Pack a kernel image and DTB into the hex stream read by spike_rv32sim.

Format: 4 little-endian bytes of kernel length as 8 hex digits, then the
kernel bytes as hex, then the DTB bytes as hex.  The stream is ASCII so BF
byte input, which reserves zero for EOF, can carry it without ambiguity.

Usage: examples/linux_kernel/scripts/tools/make_spike_input.py kernel.bin dtb out.hex
"""
from pathlib import Path
import sys


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print(f"usage: {argv[0]} kernel.bin dtb out.hex", file=sys.stderr)
        return 2
    kernel = Path(argv[1]).read_bytes()
    dtb = Path(argv[2]).read_bytes()
    if len(kernel) > 0xFFFFFFFF:
        raise SystemExit("kernel image is too large")
    header = len(kernel).to_bytes(4, "little").hex()
    payload = kernel.hex() + dtb.hex()
    Path(argv[3]).write_text(header + payload, encoding="ascii")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
