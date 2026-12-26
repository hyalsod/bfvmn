#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phase 0 trial: feed a kernel ELF into the existing stage2 compiler front end.

This measures the cost of merely constructing RV32Compiler and splitting the
image into basic blocks.  It intentionally does not call gen(): the minimal
kernel contains CSR, atomic and privileged instructions that the current
compiler rejects, and generating stage1 for ~183k instructions would produce
gigabytes of Brainfuck text.

Usage:
    python examples/linux_kernel/scripts/experimental/trial_stage2.py vmlinux
"""

from __future__ import annotations

import sys
import time
import tracemalloc
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
sys.path.insert(0, str(HERE.parent / "tools"))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "stage2"))

from elf_reader import Elf32  # noqa: E402
from rv32i_to_s1 import RV32Compiler  # noqa: E402


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__)
        return 2
    elf = Elf32(Path(argv[0]))
    t0 = time.time()
    base, image, sections = elf.flatten()
    print(f"flatten: base=0x{base:08x} image={len(image):,} bytes "
          f"sections={len(sections)} time={time.time() - t0:.2f}s")

    tracemalloc.start()
    t0 = time.time()
    comp = RV32Compiler(image, elf.symbols, elf.entry, base=base,
                        sections=sections, ram_bytes=65536)
    init_s = time.time() - t0
    cur, peak = tracemalloc.get_traced_memory()
    print(f"RV32Compiler init: time={init_s:.2f}s words={len(comp.words):,} "
          f"read_masks={len(comp.read_masks):,} memory_values={len(comp.memory_values):,} "
          f"tracemalloc_cur={cur / 1e6:.1f}MB peak={peak / 1e6:.1f}MB")

    t0 = time.time()
    comp.build_blocks()
    blocks_s = time.time() - t0
    cur, peak = tracemalloc.get_traced_memory()
    print(f"build_blocks: time={blocks_s:.2f}s blocks={len(comp.blocks):,} "
          f"tracemalloc_cur={cur / 1e6:.1f}MB peak={peak / 1e6:.1f}MB")
    print("gen(): skipped (unsupported CSR/atomic/privileged instructions; "
          "estimated BF size is tens of GB)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
