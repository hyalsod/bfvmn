#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Convert a static PIE ELF32 (RISC-V, nommu) to a Linux bFLT flat binary.

The nommu Linux flat loader maps text at textpos+64 and data at
ALIGN(textpos + data_start, FLAT_DATA_ALIGN).  With the RISC-V patch
0001-riscv-flat-data-align.patch, FLAT_DATA_ALIGN is 4, so laying out the
flat file with data_start = 64 + vaddr_data preserves the ELF's PC-relative
segment displacement.  The musl static PIE startup code (rcrt1.o) then
performs its own R_RISCV_RELATIVE relocations at runtime, so no flat
relocation table is needed (reloc_count = 0).

This is a Phase 0/1 bridge until a full RISC-V flat toolchain (elf2flt or
FDPIC) is available.  It only handles the two-PT_LOAD layout produced by
musl static PIE binaries.

Usage:
    python examples/linux_kernel/scripts/tools/elf_to_flat.py input.elf output.flat
"""

from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

PT_LOAD = 1
PT_INTERP = 3
ET_DYN = 3
EM_RISCV = 243
FLAT_MAGIC = b"bFLT"
FLAT_VERSION = 4
FLAT_FLAG_RAM = 0x0001
FLAT_DATA_ALIGN = 0x4
FLAT_HDR_SIZE = 64


def convert(elf: bytes, stack_size: int = 0x20000) -> bytes:
    if elf[:4] != b"\x7fELF" or elf[4] != 1 or elf[5] != 1:
        raise SystemExit("not a little-endian ELF32 file")
    (e_type, e_machine, _ver, e_entry, e_phoff, _shoff, _flags, _ehsize,
     e_phentsize, e_phnum, _shentsize, _shnum, _shstrndx) = \
        struct.unpack_from("<HHIIIIIHHHHHH", elf, 16)
    if e_machine != EM_RISCV:
        raise SystemExit(f"not a RISC-V ELF (e_machine={e_machine})")
    if e_type != ET_DYN:
        raise SystemExit("expected ET_DYN static PIE (compile with -static-pie)")
    loads = []
    for i in range(e_phnum):
        off = e_phoff + i * e_phentsize
        (p_type, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz,
         p_flags, p_align) = struct.unpack_from("<IIIIIIII", elf, off)
        if p_type == PT_INTERP:
            raise SystemExit("dynamic ELF with PT_INTERP is not supported")
        if p_type == PT_LOAD:
            loads.append({
                "offset": p_offset, "vaddr": p_vaddr, "filesz": p_filesz,
                "memsz": p_memsz, "flags": p_flags,
            })
    loads.sort(key=lambda s: s["vaddr"])
    if len(loads) != 2:
        raise SystemExit(f"expected exactly 2 PT_LOAD segments, got {len(loads)}")
    text_seg, data_seg = loads
    if text_seg["vaddr"] != 0:
        raise SystemExit("first PT_LOAD must start at virtual address 0")
    data_vaddr = data_seg["vaddr"]
    if data_vaddr % FLAT_DATA_ALIGN != 0:
        raise SystemExit(
            f"RW segment vaddr 0x{data_vaddr:x} is not "
            f"{FLAT_DATA_ALIGN}-byte aligned")
    if data_vaddr < text_seg["vaddr"] + text_seg["filesz"]:
        raise SystemExit("RW segment overlaps text segment")

    # Flat address space is relative to start_code; it equals ELF vaddr.
    text_len = data_vaddr
    data_start = FLAT_HDR_SIZE + data_vaddr
    data_len = data_seg["filesz"]
    bss_len = data_seg["memsz"] - data_seg["filesz"]
    data_end = data_start + data_len
    bss_end = data_end + bss_len

    out = bytearray(FLAT_HDR_SIZE + text_len + data_len)
    # text segment: ELF file bytes from text_seg offset, zero-padded to data_vaddr
    text_src = elf[text_seg["offset"]:text_seg["offset"] + text_seg["filesz"]]
    out[FLAT_HDR_SIZE:FLAT_HDR_SIZE + len(text_src)] = text_src
    # data segment
    data_src = elf[data_seg["offset"]:data_seg["offset"] + data_len]
    out[data_start:data_start + data_len] = data_src

    entry = FLAT_HDR_SIZE + e_entry
    hdr = struct.pack(
        ">4sIIIIIIIIII5I",
        FLAT_MAGIC, FLAT_VERSION, entry, data_start, data_end, bss_end,
        stack_size, 0, 0, FLAT_FLAG_RAM, 0, 0, 0, 0, 0, 0)
    assert len(hdr) == FLAT_HDR_SIZE
    out[:FLAT_HDR_SIZE] = hdr
    return bytes(out)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("elf", type=Path)
    ap.add_argument("flat", type=Path)
    args = ap.parse_args(argv)
    data = convert(args.elf.read_bytes())
    args.flat.write_bytes(data)
    print(f"{args.elf} -> {args.flat}: {len(data)} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
