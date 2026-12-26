#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Minimal ELF32 reader and RV32 kernel image analyzer for the Phase 0 spike.

The kernel is linked by GNU ld (not stage2/rvasm.py), so the first step of the
Linux port is to read the ELF sections and symbols and turn them into the flat
image description expected by stage2/rv32i_to_s1.py.  This module also decodes
the executable sections to report which ISA extensions and privileged features
the minimal kernel actually uses.

Usage:
    python examples/linux_kernel/scripts/tools/elf_reader.py vmlinux [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
from collections import Counter, defaultdict
from pathlib import Path

# ELF32 constants
ELF_MAGIC = b"\x7fELF"
ET_EXEC = 2
EM_RISCV = 243
SHT_SYMTAB = 2
SHT_STRTAB = 3
SHT_NOBITS = 8
SHF_WRITE = 1
SHF_ALLOC = 2
SHF_EXECINSTR = 4

# Common RISC-V CSR numbers used by Linux (for the report only).
CSR_NAMES = {
    0x100: "sstatus", 0x104: "sie", 0x105: "stvec", 0x106: "scounteren",
    0x140: "sscratch", 0x141: "sepc", 0x142: "scause", 0x143: "stval",
    0x144: "sip", 0x180: "satp",
    0x300: "mstatus", 0x301: "misa", 0x302: "medeleg", 0x303: "mideleg",
    0x304: "mie", 0x305: "mtvec", 0x306: "mcounteren", 0x310: "mstatush",
    0x340: "mscratch", 0x341: "mepc", 0x342: "mcause", 0x343: "mtval",
    0x344: "mip", 0x34a: "mtinst", 0x34b: "mtval2",
    0xb00: "mcycle", 0xb02: "minstret", 0xb80: "mcycleh", 0xb82: "minstreth",
    0xc00: "cycle", 0xc01: "time", 0xc02: "instret",
    0xc80: "cycleh", 0xc81: "timeh", 0xc82: "instreth",
    0xf11: "mvendorid", 0xf12: "marchid", 0xf13: "mimpid", 0xf14: "mhartid",
    0xf15: "mconfigptr",
}


class ElfError(Exception):
    pass


def cstr(data: bytes, offset: int) -> str:
    end = data.find(b"\x00", offset)
    if end < 0:
        end = len(data)
    return data[offset:end].decode("utf-8", "replace")


class Elf32:
    def __init__(self, path: Path):
        self.path = path
        self.data = path.read_bytes()
        d = self.data
        if len(d) < 52 or d[:4] != ELF_MAGIC or d[4] != 1 or d[5] != 1:
            raise ElfError("not a little-endian ELF32 file")
        (self.e_type, self.e_machine, _ver, self.entry, self.phoff, self.shoff,
         self.flags, _ehsize, self.phentsize, self.phnum, self.shentsize,
         self.shnum, self.shstrndx) = struct.unpack_from("<HHIIIIIHHHHHH", d, 16)
        if self.e_machine != EM_RISCV:
            raise ElfError(f"expected RISC-V ELF, got e_machine={self.e_machine}")
        self.sections = self._read_sections()
        self.symbols = self._read_symbols()

    def _read_sections(self) -> list[dict]:
        d = self.data
        raw = []
        for i in range(self.shnum):
            off = self.shoff + i * self.shentsize
            raw.append(struct.unpack_from("<10I", d, off))
        shstr = raw[self.shstrndx]
        str_data = d[shstr[4]:shstr[4] + shstr[5]]
        sections = []
        for i, (name_off, sh_type, sh_flags, sh_addr, sh_offset, sh_size,
                sh_link, sh_info, sh_addralign, sh_entsize) in enumerate(raw):
            sections.append({
                "index": i,
                "name": cstr(str_data, name_off),
                "type": sh_type,
                "flags": sh_flags,
                "addr": sh_addr,
                "offset": sh_offset,
                "size": sh_size,
                "link": sh_link,
                "info": sh_info,
                "align": sh_addralign,
                "entsize": sh_entsize,
                "nobits": sh_type == SHT_NOBITS,
            })
        return sections

    def _read_symbols(self) -> dict[str, dict]:
        symbols: dict[str, dict] = {}
        for sec in self.sections:
            if sec["type"] != SHT_SYMTAB:
                continue
            str_sec = self.sections[sec["link"]]
            strtab = self.data[str_sec["offset"]:str_sec["offset"] + str_sec["size"]]
            entsize = sec["entsize"] or 16
            count = sec["size"] // entsize
            for i in range(count):
                off = sec["offset"] + i * entsize
                st_name, st_value, st_size, st_info, st_other, st_shndx = \
                    struct.unpack_from("<IIIBBH", self.data, off)
                if st_shndx == 0 or st_name == 0:
                    continue
                name = cstr(strtab, st_name)
                symbols[name] = {
                    "addr": st_value,
                    "size": st_size,
                    "type": st_info & 0xF,
                    "bind": st_info >> 4,
                    "shndx": st_shndx,
                }
        return symbols

    def executable_sections(self) -> list[dict]:
        return [s for s in self.sections
                if (s["flags"] & SHF_ALLOC) and (s["flags"] & SHF_EXECINSTR)
                and s["size"] > 0 and not s["nobits"]]

    def loadable_sections(self) -> list[dict]:
        return [s for s in self.sections
                if (s["flags"] & SHF_ALLOC) and s["size"] > 0]

    def flatten(self) -> tuple[int, bytes, dict[str, dict]]:
        """Build a flat image plus the sections dict expected by RV32Compiler.

        The image starts at the lowest allocatable section address.  NOBITS
        sections are represented in metadata only (the stage2 compiler
        zero-initializes them from the section descriptor).
        """
        alloc = self.loadable_sections()
        if not alloc:
            raise ElfError("no allocatable sections")
        base = min(s["addr"] for s in alloc)
        end = max(s["addr"] + s["size"] for s in alloc if not s["nobits"])
        image = bytearray(end - base)
        sections: dict[str, dict] = {}
        for s in alloc:
            flags = "a"
            if s["flags"] & SHF_WRITE:
                flags += "w"
            if s["flags"] & SHF_EXECINSTR:
                flags += "x"
            name = s["name"]
            # Merge duplicate names defensively (ELF can contain same-named
            # sections from different object files after ld? normally no).
            key = name
            n = 1
            while key in sections:
                key = f"{name}#{n}"
                n += 1
            sections[key] = {
                "addr": s["addr"],
                "size": s["size"],
                "flags": flags,
                "nobits": s["nobits"],
            }
            if not s["nobits"]:
                start = s["addr"] - base
                image[start:start + s["size"]] = \
                    self.data[s["offset"]:s["offset"] + s["size"]]
        return base, bytes(image), sections


# ---------------------------------------------------------------------------
# RV32IM + Zicsr + A + privileged decoder (reporting only)
# ---------------------------------------------------------------------------

def decode_rv32(word: int) -> tuple[str, str, dict]:
    """Return (mnemonic, category, extra) for one 32-bit instruction word."""
    op = word & 0x7F
    f3 = (word >> 12) & 7
    f7 = (word >> 25) & 0x7F
    rd = (word >> 7) & 0x1F
    rs1 = (word >> 15) & 0x1F
    rs2 = (word >> 20) & 0x1F

    if op == 0x37:
        return "lui", "base", {}
    if op == 0x17:
        return "auipc", "base", {}
    if op == 0x6F:
        return "jal", "control", {}
    if op == 0x67:
        return "jalr", "control", {}
    if op == 0x63:
        names = {0: "beq", 1: "bne", 4: "blt", 5: "bge", 6: "bltu", 7: "bgeu"}
        return names.get(f3, f"branch?{f3}"), "control", {}
    if op == 0x03:
        names = {0: "lb", 1: "lh", 2: "lw", 4: "lbu", 5: "lhu"}
        return names.get(f3, f"load?{f3}"), "load", {"rs1": rs1}
    if op == 0x23:
        names = {0: "sb", 1: "sh", 2: "sw"}
        return names.get(f3, f"store?{f3}"), "store", {"rs1": rs1}
    if op == 0x13:
        names = {0: "addi", 2: "slti", 3: "sltiu", 4: "xori",
                 6: "ori", 7: "andi", 1: "slli", 5: "srli/srai"}
        name = names.get(f3, f"opimm?{f3}")
        if f3 == 5 and (f7 & 0x20):
            name = "srai"
        return name, "base", {}
    if op == 0x33:
        if f7 == 1:
            names = {0: "mul", 1: "mulh", 2: "mulhsu", 3: "mulhu",
                     4: "div", 5: "divu", 6: "rem", 7: "remu"}
            return names.get(f3, f"m?{f3}"), "muldiv", {}
        names = {0: "add", 1: "sll", 2: "slt", 3: "sltu",
                 4: "xor", 5: "srl", 6: "or", 7: "and"}
        name = names.get(f3, f"op?{f3}")
        if f3 == 0 and f7 == 0x20:
            name = "sub"
        elif f3 == 5 and f7 == 0x20:
            name = "sra"
        return name, "base", {}
    if op == 0x0F:
        if f3 == 0:
            return "fence", "fence", {}
        if f3 == 1:
            return "fence.i", "fence", {}
        return f"misc?{f3}", "fence", {}
    if op == 0x2F:
        funct5 = (word >> 27) & 0x1F
        names = {
            0x02: "lr.w", 0x03: "sc.w", 0x01: "amoswap.w", 0x00: "amoadd.w",
            0x04: "amoxor.w", 0x0C: "amoand.w", 0x08: "amoor.w",
            0x10: "amomin.w", 0x14: "amomax.w", 0x18: "amominu.w",
            0x1C: "amomaxu.w",
        }
        name = names.get(funct5, f"amo?{funct5}")
        aq = (word >> 26) & 1
        rl = (word >> 25) & 1
        if aq and rl:
            name += ".aqrl"
        elif aq:
            name += ".aq"
        elif rl:
            name += ".rl"
        return name, "atomic", {}
    if op == 0x73:
        funct12 = (word >> 20) & 0xFFF
        if f3 == 0:
            names = {0x000: "ecall", 0x001: "ebreak", 0x102: "sret",
                     0x302: "mret", 0x105: "wfi", 0x7B2: "dret"}
            return names.get(funct12, f"sys?{funct12:03x}"), "system", {}
        csr = funct12
        names = {1: "csrrw", 2: "csrrs", 3: "csrrc",
                 5: "csrrwi", 6: "csrrsi", 7: "csrrci"}
        return names.get(f3, f"csr?{f3}"), "csr", {"csr": csr}
    return f"unknown?{op:02x}", "unknown", {}


def analyze_elf(elf: Elf32) -> dict:
    exec_secs = elf.executable_sections()
    insns: dict[int, int] = {}
    for s in exec_secs:
        for off in range(0, s["size"] - 3, 4):
            addr = s["addr"] + off
            word = struct.unpack_from("<I", elf.data, s["offset"] + off)[0]
            insns[addr] = word

    mnemonics: Counter[str] = Counter()
    categories: Counter[str] = Counter()
    csr_counts: Counter[str] = Counter()
    mem_base: Counter[str] = Counter()
    special: Counter[str] = Counter()

    branch_targets: set[int] = set()
    control_addrs: set[int] = set()
    for addr, word in insns.items():
        name, cat, extra = decode_rv32(word)
        mnemonics[name] += 1
        categories[cat] += 1
        if cat == "csr":
            csr = extra["csr"]
            csr_counts[CSR_NAMES.get(csr, f"0x{csr:03x}")] += 1
        if cat in ("load", "store"):
            r = extra["rs1"]
            if r == 2:
                mem_base["sp"] += 1
            elif r == 8:
                mem_base["s0/fp"] += 1
            elif r == 3:
                mem_base["gp"] += 1
            else:
                mem_base["other"] += 1
        if cat in ("control", "system"):
            control_addrs.add(addr)
            if name in ("jal", "beq", "bne", "blt", "bge", "bltu", "bgeu"):
                imm = decode_branch_imm(word, name)
                tgt = (addr + imm) & 0xFFFFFFFF
                if tgt in insns:
                    branch_targets.add(tgt)
        if cat in ("atomic", "csr", "system", "fence"):
            special[name] += 1

    # Static basic blocks: leaders are entry, section starts, branch/jal
    # targets, fall-through after control flow, and addresses after gaps.
    leaders: set[int] = set()
    if elf.entry in insns:
        leaders.add(elf.entry)
    for s in exec_secs:
        leaders.add(s["addr"])
    for a in insns:
        w = insns[a]
        name, cat, _ = decode_rv32(w)
        if name in ("jal", "beq", "bne", "blt", "bge", "bltu", "bgeu", "jalr"):
            if a + 4 in insns:
                leaders.add(a + 4)
            if name != "jalr":
                imm = decode_branch_imm(w, name)
                tgt = (a + imm) & 0xFFFFFFFF
                if tgt in insns:
                    leaders.add(tgt)
    for a in insns:
        if a - 4 not in insns:
            leaders.add(a)
    # Count blocks: leaders sorted; a block extends until the next leader or
    # until a gap/control-flow instruction (already covered by fall-through
    # leaders above).
    addrs_sorted = sorted(insns)
    blocks = []
    cur_start = None
    cur_count = 0
    for a in addrs_sorted:
        if cur_start is None:
            cur_start = a
            cur_count = 1
            continue
        prev = a - 4
        is_gap = prev not in insns
        prev_name = "" if is_gap else decode_rv32(insns[prev])[0]
        ends_flow = prev_name in ("jal", "beq", "bne", "blt", "bge",
                                  "bltu", "bgeu", "jalr")
        if a in leaders or is_gap or ends_flow:
            blocks.append((cur_start, cur_count))
            cur_start = a
            cur_count = 1
        else:
            cur_count += 1
    if cur_start is not None:
        blocks.append((cur_start, cur_count))

    # Upper bound on stage2 blocks: stage2 splits after every dynamic
    # load/store and after ecall/ebreak in Linux mode.  Splitting after every
    # memory instruction gives an upper bound (static stack accesses do not
    # split in practice).
    split_leaders = set(leaders)
    for a in insns:
        w = insns[a]
        name, cat, _ = decode_rv32(w)
        if cat in ("load", "store") or w in (0x00000073, 0x00100073):
            if a + 4 in insns:
                split_leaders.add(a + 4)
    upper_blocks = 0
    prev_a = None
    for a in addrs_sorted:
        if prev_a is None or a in split_leaders or a - 4 not in insns:
            upper_blocks += 1
        prev_a = a

    known_instructions = sum(v for k, v in categories.items() if k != "unknown")
    data_words = categories.get("unknown", 0)
    unsupported = {
        "csr": categories.get("csr", 0),
        "atomic": categories.get("atomic", 0),
        "system_privileged": sum(v for k, v in mnemonics.items()
                                 if k in ("mret", "sret", "wfi")),
        "fence_i": mnemonics.get("fence.i", 0),
        "ecall": mnemonics.get("ecall", 0),
        "ebreak": mnemonics.get("ebreak", 0),
    }

    section_sizes = {}
    for s in elf.loadable_sections():
        section_sizes[s["name"]] = {"size": s["size"], "addr": s["addr"],
                                    "flags": s["flags"], "nobits": s["nobits"]}
    alloc = elf.loadable_sections()
    image_span = 0
    if alloc:
        lo = min(s["addr"] for s in alloc)
        hi = max(s["addr"] + s["size"] for s in alloc)
        image_span = hi - lo

    # Symbol-based text sizes (rough breakdown of largest functions).
    funcs = []
    for name, sym in elf.symbols.items():
        if sym["type"] == 2 and sym["size"] > 0:  # STT_FUNC
            funcs.append((sym["size"], name))
    funcs.sort(reverse=True)

    return {
        "file": str(elf.path),
        "entry": elf.entry,
        "elf_sections": section_sizes,
        "image_span": image_span,
        "exec_section_bytes": sum(s["size"] for s in exec_secs),
        "instructions": known_instructions,
        "data_words_in_exec_sections": data_words,
        "categories": dict(categories),
        "mnemonics": dict(mnemonics.most_common()),
        "csr_counts": dict(csr_counts.most_common()),
        "special": dict(special.most_common()),
        "unsupported_by_stage2": unsupported,
        "mem_base": dict(mem_base),
        "basic_blocks": len(blocks),
        "stage2_blocks_upper_bound": upper_blocks,
        "block_size": {
            "min": min((n for _, n in blocks), default=0),
            "max": max((n for _, n in blocks), default=0),
            "avg": round(sum(n for _, n in blocks) / len(blocks), 2) if blocks else 0,
            "blocks_1_insn": sum(1 for _, n in blocks if n == 1),
            "blocks_le_4": sum(1 for _, n in blocks if n <= 4),
        },
        "top_functions": [{"name": n, "size": s} for s, n in funcs[:20]],
    }


def decode_branch_imm(word: int, name: str) -> int:
    if name == "jal":
        imm = (((word >> 31) & 1) << 20) | (((word >> 12) & 0xFF) << 12) \
            | (((word >> 20) & 1) << 11) | (((word >> 21) & 0x3FF) << 1)
        return sext(imm, 21)
    imm = (((word >> 31) & 1) << 12) | (((word >> 7) & 1) << 11) \
        | (((word >> 25) & 0x3F) << 5) | (((word >> 8) & 0xF) << 1)
    return sext(imm, 13)


def sext(v: int, bits: int) -> int:
    m = 1 << (bits - 1)
    v &= (1 << bits) - 1
    return (v ^ m) - m


def print_report(r: dict) -> None:
    print(f"file: {r['file']}")
    print(f"entry: 0x{r['entry']:08x}")
    print(f"image span: {r['image_span']:,} bytes")
    print(f"executable bytes: {r['exec_section_bytes']:,}")
    print(f"instructions: {r['instructions']:,} "
          f"(data words in exec sections: {r['data_words_in_exec_sections']})")
    print(f"static basic blocks: {r['basic_blocks']:,} "
          f"(avg {r['block_size']['avg']}, 1-insn {r['block_size']['blocks_1_insn']:,}; "
          f"stage2 upper bound {r['stage2_blocks_upper_bound']:,})")
    print("sections:")
    for name, sec in r["elf_sections"].items():
        kind = "NOBITS" if sec["nobits"] else "PROGBITS"
        print(f"  {name:24s} {sec['size']:9,} @ 0x{sec['addr']:08x} {kind}")
    print("categories:")
    for k, v in sorted(r["categories"].items(), key=lambda kv: -kv[1]):
        print(f"  {k:12s} {v:8,}")
    print("top mnemonics:")
    for k, v in list(r["mnemonics"].items())[:25]:
        print(f"  {k:16s} {v:8,}")
    print("special instructions:")
    for k, v in r["special"].items():
        print(f"  {k:20s} {v:8,}")
    print("CSR accesses:")
    for k, v in list(r["csr_counts"].items())[:30]:
        print(f"  {k:16s} {v:8,}")
    print("unsupported by current stage2:")
    for k, v in r["unsupported_by_stage2"].items():
        print(f"  {k:20s} {v:8,}")
    print("load/store base registers:")
    for k, v in r["mem_base"].items():
        print(f"  {k:12s} {v:8,}")
    print("top functions by size:")
    for f in r["top_functions"]:
        print(f"  {f['size']:8,} {f['name']}")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("elf", type=Path)
    ap.add_argument("--json", type=Path)
    args = ap.parse_args(argv)
    elf = Elf32(args.elf)
    report = analyze_elf(elf)
    print_report(report)
    if args.json:
        args.json.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"json written: {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
