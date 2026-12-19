#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage2/rv32i_sim.py —— RV32I 参考模拟器（编译链的对拍基准）。

## 用途
`stage2/rv32i_to_s1.py` 把 RV32I 镜像编译成 stage1 程序。要判断这个编译器
是否正确，需要一个**独立实现的 RV32I 语义参考**：

    RV32I 镜像 --rv32i_sim.py--> 寄存器/内存最终状态   （真值）
    RV32I 镜像 --stage2--> stage1 --> 执行             （被测）

两者必须一致。这个模拟器只依赖 `stage2/rvasm.py` 的译码表，与 stage2 的
代码生成**没有任何共享逻辑**，所以能真正起到对拍作用。

## 支持的指令
RV32I 基本整数指令全集（不含 load/store 以外的 CSR/异常），加上 M 扩展的
RV32M。`ecall` 按本项目约定：a7=1 退出（a0 为退出码）、a7=2 输出 a0 低字节、
a7=3 读入一字节到 a0。

## 约定
- 内存按字节寻址，小端；默认 64 KiB。
- `x0` 恒为 0。
- 遇到非法指令或 PC 越界抛 `SimError`（不静默）。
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
    """RV32I 参考模拟器。"""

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

    # ---------------- 内存 ----------------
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

    # ---------------- 寄存器 ----------------
    def wr(self, i: int, v: int) -> None:
        if i:
            self.x[i] = v & MASK32

    def rd(self, i: int) -> int:
        return 0 if i == 0 else self.x[i]

    # ---------------- 单步 ----------------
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
        elif op == 0x63:                                 # 分支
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
            if f7 == 0x01:                               # M 扩展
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
        """从 entry 跑起，直到 halt 或步数上限。

        `sp` 可显式指定初始栈指针。与 `stage2/rv32i_to_s1.py` 对拍时应传
        同一个值（stage2 用 `RAM_BASE + 4*RAM_WORDS - 64`），否则两边栈地址
        不同、无法逐条比对。
        """
        self.pc = entry
        self.inbuf = inp
        self.x = [0] * 32
        # 栈指针：默认指向内存顶部（留出余量）；对拍时由调用方指定
        self.x[2] = sp if sp is not None else len(self.mem) - 0x100
        # ra 哨兵：main_ 的 `ret` 会跳到 0xFFFFFFFC（非对齐、不可取指），
        # 此时视为程序正常结束。否则 ra=0 会让 `ret` 跳回镜像开头重跑。
        self.x[1] = 0xFFFFFFFC
        while not self.halted:
            if self.steps >= max_steps:
                raise SimError(f"超过步数上限 {max_steps}（PC=0x{self.pc:x}）")
            # ra 哨兵：`ret` 跳到 0xFFFFFFFC 表示"返回到代码段外"= 程序结束。
            # ⚠ 不能把 PC==0 也当结束：本项目的镜像常常把 main_ 放在地址 0。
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
