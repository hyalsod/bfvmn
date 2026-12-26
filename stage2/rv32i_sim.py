#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage2/rv32i_sim.py -- RV32I reference simulator (cross-check oracle for the toolchain).

## Purpose
`stage2/rv32i_to_s1.py` compiles a RV32I image into a stage1 program.  To
decide whether that compiler is correct we need an **independently implemented
RV32I semantic reference**:

    RV32I image --rv32i_sim.py--> final register/memory state   (ground truth)
    RV32I image --stage2--> stage1 --> execution                (under test)

The two must agree.  This simulator depends only on the decode tables in
`stage2/rvasm.py` and shares **no code-generation logic** with stage2, so it
really serves as an independent oracle.  See DESIGN.md for the stage split,
SYSCALLS.md for the ecall convention, and stage2/README_rvasm.md for the
assembler whose decode table is reused here.

## Supported instructions
The full RV32I base integer instruction set (no CSR/exception support beyond
load/store) plus the M-extension RV32M.  `ecall` follows the project
convention: a7=1 exits (a0 is the exit code), a7=2 writes the low byte of a0,
a7=3 reads one byte into a0.

## Conventions
- Memory is byte-addressed and little-endian; 64 KiB by default.
- `x0` is always zero.
- Illegal instructions or an out-of-range PC raise `SimError` (never silent).
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

MASK32 = 0xFFFFFFFF


class SimError(Exception):
    pass


def _sext(v: int, bits: int) -> int:
    m = 1 << (bits - 1)
    v &= (1 << bits) - 1
    return (v ^ m) - m


class RV32Sim:
    """RV32I reference simulator.

    State lives in `self.x` (32 registers), `self.mem` (bytearray) and
    `self.pc`.  `step()` executes one instruction and updates `pc`; `run()`
    repeats until halt, the sentinel return address, or the step limit.
    """

    def __init__(self, image: bytes, base: int = 0, mem_size: int = 0x10000):
        self.mem = bytearray(mem_size)
        self.mem[base:base + len(image)] = image
        self.base = base
        self.x = [0] * 32
        self.pc = base
        self.steps = 0
        self.out = bytearray()
        self.inbuf = b""
        self.inpos = 0
        self.halted = False
        self.exit_code = 0

    # ---------------- memory ----------------
    def ld8(self, a: int) -> int:
        if not 0 <= a < len(self.mem):
            raise SimError(f"读越界: 0x{a:x}")
        return self.mem[a]

    def ld16(self, a: int) -> int:
        return self.ld8(a) | (self.ld8(a + 1) << 8)

    def ld32(self, a: int) -> int:
        return (self.ld8(a) | (self.ld8(a + 1) << 8)
                | (self.ld8(a + 2) << 16) | (self.ld8(a + 3) << 24))

    def st8(self, a: int, v: int) -> None:
        if not 0 <= a < len(self.mem):
            raise SimError(f"写越界: 0x{a:x}")
        self.mem[a] = v & 0xFF

    def st16(self, a: int, v: int) -> None:
        self.st8(a, v)
        self.st8(a + 1, v >> 8)

    def st32(self, a: int, v: int) -> None:
        self.st8(a, v)
        self.st8(a + 1, v >> 8)
        self.st8(a + 2, v >> 16)
        self.st8(a + 3, v >> 24)

    # ---------------- registers ----------------
    def wr(self, i: int, v: int) -> None:
        if i:
            self.x[i] = v & MASK32

    def rd(self, i: int) -> int:
        return 0 if i == 0 else self.x[i]

    # ---------------- single step ----------------
    def step(self) -> None:
        w = self.ld32(self.pc)
        op = w & 0x7F
        rd = (w >> 7) & 0x1F
        f3 = (w >> 12) & 0x7
        rs1 = (w >> 15) & 0x1F
        rs2 = (w >> 20) & 0x1F
        f7 = (w >> 25) & 0x7F
        imm_i = _sext(w >> 20, 12)
        a, b = self.rd(rs1), self.rd(rs2)
        npc = (self.pc + 4) & MASK32
        self.steps += 1

        if op == 0x37:                                   # LUI
            self.wr(rd, w & 0xFFFFF000)
        elif op == 0x17:                                 # AUIPC
            self.wr(rd, (self.pc + (w & 0xFFFFF000)) & MASK32)
        elif op == 0x6F:                                 # JAL
            imm = (((w >> 31) & 1) << 20) | (((w >> 12) & 0xFF) << 12) \
                | (((w >> 20) & 1) << 11) | (((w >> 21) & 0x3FF) << 1)
            self.wr(rd, npc)
            npc = (self.pc + _sext(imm, 21)) & MASK32
        elif op == 0x67:                                 # JALR
            t = (a + imm_i) & MASK32
            self.wr(rd, npc)
            npc = t & ~1
        elif op == 0x63:                                 # branch
            imm = (((w >> 31) & 1) << 12) | (((w >> 7) & 1) << 11) \
                | (((w >> 25) & 0x3F) << 5) | (((w >> 8) & 0xF) << 1)
            tgt = (self.pc + _sext(imm, 13)) & MASK32
            sa = a - (1 << 32) if a & 0x80000000 else a
            sb = b - (1 << 32) if b & 0x80000000 else b
            taken = {0: a == b, 1: a != b, 4: sa < sb, 5: sa >= sb,
                     6: a < b, 7: a >= b}.get(f3)
            if taken is None:
                raise SimError(f"非法分支 f3={f3} @0x{self.pc:x}")
            if taken:
                npc = tgt
        elif op == 0x03:                                 # LOAD
            addr = (a + imm_i) & MASK32
            if f3 == 0:
                self.wr(rd, _sext(self.ld8(addr), 8) & MASK32)
            elif f3 == 1:
                self.wr(rd, _sext(self.ld16(addr), 16) & MASK32)
            elif f3 == 2:
                self.wr(rd, self.ld32(addr))
            elif f3 == 4:
                self.wr(rd, self.ld8(addr))
            elif f3 == 5:
                self.wr(rd, self.ld16(addr))
            else:
                raise SimError(f"非法 load f3={f3} @0x{self.pc:x}")
        elif op == 0x23:                                 # STORE
            imm_s = _sext((((w >> 25) & 0x7F) << 5) | ((w >> 7) & 0x1F), 12)
            addr = (a + imm_s) & MASK32
            if f3 == 0:
                self.st8(addr, b)
            elif f3 == 1:
                self.st16(addr, b)
            elif f3 == 2:
                self.st32(addr, b)
            else:
                raise SimError(f"非法 store f3={f3} @0x{self.pc:x}")
        elif op == 0x13:                                 # OP-IMM
            sa = a - (1 << 32) if a & 0x80000000 else a
            if f3 == 0:
                self.wr(rd, a + imm_i)
            elif f3 == 2:
                self.wr(rd, 1 if sa < imm_i else 0)
            elif f3 == 3:
                self.wr(rd, 1 if a < (imm_i & MASK32) else 0)
            elif f3 == 4:
                self.wr(rd, a ^ (imm_i & MASK32))
            elif f3 == 6:
                self.wr(rd, a | (imm_i & MASK32))
            elif f3 == 7:
                self.wr(rd, a & (imm_i & MASK32))
            elif f3 == 1:
                self.wr(rd, a << (imm_i & 31))
            elif f3 == 5:
                sh = imm_i & 31
                if f7 & 0x20:
                    self.wr(rd, (sa >> sh) & MASK32)
                else:
                    self.wr(rd, a >> sh)
            else:
                raise SimError(f"非法 OP-IMM f3={f3} @0x{self.pc:x}")
        elif op == 0x33:                                 # OP
            sa = a - (1 << 32) if a & 0x80000000 else a
            sb = b - (1 << 32) if b & 0x80000000 else b
            if f7 == 0x01:                               # M extension
                if f3 == 0:
                    value = a * b
                elif f3 == 1:
                    value = (sa * sb) >> 32
                elif f3 == 2:
                    value = (sa * b) >> 32
                elif f3 == 3:
                    value = (a * b) >> 32
                elif f3 in (4, 6):
                    if b == 0:
                        value = MASK32 if f3 == 4 else a
                    else:
                        quotient = abs(sa) // abs(sb)
                        if (sa < 0) != (sb < 0):
                            quotient = -quotient
                        value = quotient if f3 == 4 else sa - quotient * sb
                else:
                    value = (MASK32 if f3 == 5 else a) if b == 0 else \
                        (a // b if f3 == 5 else a % b)
                self.wr(rd, value)
            elif f3 == 0:
                self.wr(rd, a - b if f7 == 0x20 else a + b)
            elif f3 == 1:
                self.wr(rd, a << (b & 31))
            elif f3 == 2:
                self.wr(rd, 1 if sa < sb else 0)
            elif f3 == 3:
                self.wr(rd, 1 if a < b else 0)
            elif f3 == 4:
                self.wr(rd, a ^ b)
            elif f3 == 5:
                self.wr(rd, (sa >> (b & 31)) & MASK32 if f7 & 0x20
                         else a >> (b & 31))
            elif f3 == 6:
                self.wr(rd, a | b)
            elif f3 == 7:
                self.wr(rd, a & b)
            else:
                raise SimError(f"非法 OP f3={f3} @0x{self.pc:x}")
        elif op == 0x0F:                                 # FENCE
            pass
        elif op == 0x73:                                 # SYSTEM
            if (w >> 20) & 0xFFF == 0:                   # ecall
                svc = self.rd(17)
                if svc == 1:
                    self.exit_code = self.rd(10)
                    self.halted = True
                    return
                elif svc == 2:
                    self.out.append(self.rd(10) & 0xFF)
                elif svc == 3:
                    if self.inbuf is None:
                        v = (sys.stdin.buffer.read(1) or b"\0")[0]
                    else:
                        v = self.inbuf[self.inpos] if self.inpos < len(self.inbuf) else 0
                    self.inpos += 1
                    self.wr(10, v)
                else:
                    raise SimError(f"未知 ecall 服务 a7={svc}")
            elif (w >> 20) & 0xFFF == 1:                 # ebreak
                self.halted = True
                return
            else:
                raise SimError(f"未实现 SYSTEM 0x{w:08x}")
        else:
            raise SimError(f"未知指令 0x{w:08x} @0x{self.pc:x}")

        self.pc = npc
        self.x[0] = 0

    def run(self, entry: int = 0, max_steps: int = 10_000_000,
            inp: bytes | None = b"", sp: int | None = None) -> "RV32Sim":
        """Run from `entry` until halt or the step limit.

        Parameters:
          entry     starting PC (default 0).
          max_steps raise `SimError` once this many instructions have run.
          inp       input bytes for ecall a7=3; `None` reads stdin lazily.
          sp        initial stack pointer.  For cross-checks against
                    `stage2/rv32i_to_s1.py` pass the same value stage2 uses
                    (`RAM_BASE + 4*RAM_WORDS - 64`), otherwise the two stacks
                    diverge and instruction-by-instruction comparison fails.

        Side effects: resets `x`, sets `pc`, fills `inbuf`, and returns self
        after `halted` is set.
        """
        self.pc = entry
        self.inbuf = inp
        self.x = [0] * 32
        # Stack pointer: defaults to the top of memory (with headroom); the
        # caller specifies it explicitly for cross-checks.
        self.x[2] = sp if sp is not None else len(self.mem) - 0x100
        # ra sentinel: main_'s `ret` jumps to 0xFFFFFFFC (unaligned, not
        # fetchable), which is treated as normal program termination.
        # Otherwise ra=0 would make `ret` jump back to the image start and re-run.
        self.x[1] = 0xFFFFFFFC
        while not self.halted:
            if self.steps >= max_steps:
                raise SimError(f"超过步数上限 {max_steps}（PC=0x{self.pc:x}）")
            # ra sentinel: a `ret` jumping to 0xFFFFFFFC means "returned outside
            # the code section" = program finished.  Warning: PC==0 must NOT be
            # treated as termination, since images here often place main_ at 0.
            if self.pc == 0xFFFFFFFC:
                self.halted = True
                self.exit_code = self.rd(10)
                break
            self.step()
        return self


def load_image(bin_path: str, sym_path: str | None = None,
               entry_name: str | None = None) -> tuple[bytes, int]:
    img = Path(bin_path).read_bytes()
    entry = 0
    if sym_path and entry_name:
        import json
        meta = json.loads(Path(sym_path).read_text(encoding="utf-8"))
        syms = meta.get("symbols", {})
        if entry_name in syms:
            entry = syms[entry_name]["addr"]
    return img, entry


def main(argv: list[str]) -> int:
    import json
    if len(argv) < 1:
        print("用法: python stage2/rv32i_sim.py <image.bin> [--sym s.json] "
              "[--entry name] [--max-steps N]", file=sys.stderr)
        return 2
    bin_path = argv[0]
    sym_path = None
    entry_name = None
    max_steps = 10_000_000
    i = 1
    while i < len(argv):
        if argv[i] == "--sym":
            sym_path = argv[i + 1]; i += 2
        elif argv[i] == "--entry":
            entry_name = argv[i + 1]; i += 2
        elif argv[i] == "--max-steps":
            max_steps = int(argv[i + 1]); i += 2
        else:
            i += 1
    img, entry = load_image(bin_path, sym_path, entry_name)
    sim = RV32Sim(img)
    try:
        sim.run(entry, max_steps, inp=None)
    except SimError as ex:
        print(f"[sim] 错误: {ex}", file=sys.stderr)
        return 1
    print(f"steps = {sim.steps}", file=sys.stderr)
    print(f"exit_code = {sim.exit_code}", file=sys.stderr)
    for r in range(32):
        if sim.x[r]:
            print(f"  x{r:<2d} = 0x{sim.x[r]:08x}", file=sys.stderr)
    if sim.out:
        sys.stdout.buffer.write(sim.out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
