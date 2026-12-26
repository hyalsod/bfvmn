#!/usr/bin/env python3
"""Lower the minimal Linux ELF directly to a stage1/Brainfuck program.

The kernel ELF is flattened into a 4 MiB RAM image starting at 0x80000000,
with the 4 MiB DTB placed at 0x80200000.  ELF sections keep their flags;
holes in the 4 MiB window are added as zero-filled writable sections so the
kernel's memblock, stack, initramfs and page allocator all have mapped cells.

Usage:
    build_kernel_bf.py vmlinux.elf virt4m.dtb out.s1 [out.bfc]
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "stage1"))
sys.path.insert(0, str(ROOT / "stage2"))
sys.path.insert(0, str(HERE.parent / "tools"))
sys.path.insert(0, str(HERE))

from elf_reader import Elf32
from rv32i_to_s1 import RV32Compiler

RAM_BASE = 0x80000000
RAM_SIZE = 4 * 1024 * 1024
DTB_ADDR = 0x80200000


def build_sections(elf: Elf32, dtb: bytes):
    base, image, raw_sections = elf.flatten()
    if base != RAM_BASE:
        raise SystemExit(f"unexpected kernel base 0x{base:08x}")
    if len(image) > DTB_ADDR - RAM_BASE:
        raise SystemExit("kernel image overlaps DTB address")
    if DTB_ADDR + len(dtb) > RAM_BASE + RAM_SIZE:
        raise SystemExit("DTB exceeds 4 MiB RAM")

    mem = bytearray(RAM_SIZE)
    mem[:len(image)] = image
    mem[DTB_ADDR - RAM_BASE:DTB_ADDR - RAM_BASE + len(dtb)] = dtb

    sections: dict[str, dict] = {}
    covered: list[tuple[int, int]] = []

    def add(name: str, addr: int, size: int, flags: str, nobits: bool) -> None:
        if size == 0:
            return
        for lo, hi in covered:
            if addr < hi and addr + size > lo:
                raise SystemExit(f"section {name} overlaps 0x{lo:08x}..0x{hi:08x}")
        covered.append((addr, addr + size))
        # The whole guest RAM is mapped as one contiguous writable region so
        # dynamic memory has a single bank instead of many high-base banks.
        flags = "aw" + ("x" if "x" in flags else "")
        sections[name] = {"addr": addr, "size": size, "flags": flags,
                          "nobits": nobits}

    for name, sec in raw_sections.items():
        addr, size = sec["addr"], sec["size"]
        flags = sec.get("flags", "")
        nobits = bool(sec.get("nobits"))
        if name == ".head.text":
            # 0x00 entry jump, 0x04..0x40 RISC-V image header, 0x40.. code.
            add(".head.entry", addr, 4, "ax", False)
            add(".head.header", addr + 4, 0x3C, "a", False)
            add(".head.code", addr + 0x40, size - 0x40, "ax", False)
        elif "x" in flags:
            add(name, addr, size, flags, nobits)
        else:
            add(name, addr, size, flags or "a", nobits)

    add(".dtb", DTB_ADDR, len(dtb), "aw", False)

    covered.sort()
    cursor = RAM_BASE
    gap_index = 0
    for lo, hi in covered + [(RAM_BASE + RAM_SIZE, RAM_BASE + RAM_SIZE)]:
        if lo > cursor:
            add(f".ram_gap_{gap_index}", cursor, lo - cursor, "aw", True)
            gap_index += 1
        cursor = max(cursor, hi)
    return base, bytes(mem), sections


def main(argv: list[str]) -> int:
    if len(argv) not in (4, 5):
        print(f"usage: {argv[0]} vmlinux.elf virt4m.dtb out.s1 [out.bfc]",
              file=sys.stderr)
        return 2
    elf_path, dtb_path, s1_path = Path(argv[1]), Path(argv[2]), Path(argv[3])
    elf = Elf32(elf_path)
    dtb = dtb_path.read_bytes()
    base, mem, sections = build_sections(elf, dtb)
    symbols = {name: info["addr"] for name, info in elf.symbols.items()}
    entry = elf.entry
    print(f"[1/2] flatten: {len(mem)} bytes, {len(sections)} sections, entry 0x{entry:08x}",
          file=sys.stderr)
    t0 = time.time()
    comp = RV32Compiler(mem, symbols, entry, base=base, sections=sections,
                        ram_bytes=4096, kernel_mode=True)
    print(f"[2/2] stage2: {len(comp.words)} instructions, {len(comp.memory_cells)} cells"
          f" ({time.time() - t0:.1f}s)", file=sys.stderr)
    t1 = time.time()
    code = comp.gen()
    s1_path.write_text(code, encoding="utf-8")
    print(f"[ok] {s1_path} ({len(code)} bytes, stage2 gen {time.time() - t1:.1f}s)",
          file=sys.stderr)
    if len(argv) == 5:
        import compiler as bfvmn
        t2 = time.time()
        raw, comp_bytes = bfvmn.stage1_to_bfc(s1_path, Path(argv[4]))
        print(f"[ok] {argv[4]} ({comp_bytes} bytes, {raw} BF commands,"
              f" stage1->BF {time.time() - t2:.1f}s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
