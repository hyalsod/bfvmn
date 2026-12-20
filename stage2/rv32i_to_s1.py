#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage2/rv32i_to_s1.py —— 把 RV32I 平坦镜像编译成 stage1 程序。

## 输入
`stage2/rvasm.py` 产出的平坦二进制镜像（RV32I 机器码，小端）+ 符号表 JSON。

## 输出
一个 stage1 程序，可被 `stage1/s1_to_bf.py` 编译成标准 Brainfuck。

## 内存布局（stage1 tape1 / tape2）

    tape1 cell 0..31      x0..x31（RV32I 通用寄存器；x0 恒 0，不参与写）
    tape1 cell 32..35     临时 t0
    tape1 cell 36..39     临时 t1
    tape1 cell 40..43     临时 t2
    tape1 cell 44..47     PC
    tape1 cell 48..51     下一块号（分派用）
    tape1 cell 52         RUN（运行标志）
    tape1 cell 56         退出码
    tape1 cell 104..119   动态访存服务的参数与临时单元
    tape1 cell 120+k      RAM[4k .. 4k+3]（一个字，小端字节序）

## 控制流

RV32I 是任意 CFG，而 stage1 只有循环、没有 goto。做法：

1. 按**跳转目标**把镜像切成基本块。
2. 每个块编成一段 stage1 代码，以「块号 == 本块」为守卫：
        _dispatch_flag = (next_block == k)
        _dispatch_flag[ ... 执行本块体 ... ]
   各块依次检查，可以复用同一个守卫单元。
3. `RUN` 循环按块号顺序检查各块，再检查共享服务。每个块将后继写入 `NEXT`。
   间接跳转通过共享服务将目标地址换成块号。`halt` 最终会把 `RUN` 清零。

每轮外层循环检查一次每个守卫，每个守卫与一个常量块号比较。

## 为什么直接编译而不是写解释器

在 stage1 里写 RV32I 解释器，每条指令都要「按 PC 读指令字 + 译码 + 分派」，
成本约 100+ 条 stage1 指令。直接编译后每条 RV32I 指令只剩真实工作量，且
译码在**生成器（Python）**里完成 —— 用宿主机整数运算，零运行时开销。
"""

from __future__ import annotations

import json
import struct
import sys
from pathlib import Path
from collections.abc import Callable
from linux_syscalls import LinuxSyscallsMixin

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

MASK32 = 0xFFFFFFFF

OP_LUI, OP_AUIPC, OP_JAL, OP_JALR = 0x37, 0x17, 0x6F, 0x67
OP_BRANCH, OP_LOAD, OP_STORE = 0x63, 0x03, 0x23
OP_IMM, OP_REG, OP_MISC = 0x13, 0x33, 0x0F
OP_SYSTEM = 0x73


def sext(v: int, bits: int) -> int:
    m = 1 << (bits - 1)
    v &= (1 << bits) - 1
    return (v ^ m) - m


def decode(word: int) -> dict:
    op = word & 0x7F
    d = {"op": op, "rd": (word >> 7) & 0x1F, "f3": (word >> 12) & 0x7,
         "rs1": (word >> 15) & 0x1F, "rs2": (word >> 20) & 0x1F,
         "f7": (word >> 25) & 0x7F, "word": word}
    if op == OP_LUI:
        d.update(kind="lui", imm=word & 0xFFFFF000)
    elif op == OP_AUIPC:
        d.update(kind="auipc", imm=word & 0xFFFFF000)
    elif op == OP_JAL:
        imm = (((word >> 31) & 1) << 20) | (((word >> 12) & 0xFF) << 12) \
            | (((word >> 20) & 1) << 11) | (((word >> 21) & 0x3FF) << 1)
        d.update(kind="jal", imm=sext(imm, 21))
    elif op == OP_JALR:
        d.update(kind="jalr", imm=sext(word >> 20, 12))
    elif op == OP_BRANCH:
        imm = (((word >> 31) & 1) << 12) | (((word >> 7) & 1) << 11) \
            | (((word >> 25) & 0x3F) << 5) | (((word >> 8) & 0xF) << 1)
        d.update(kind="branch", imm=sext(imm, 13))
    elif op == OP_LOAD:
        d.update(kind="load", imm=sext(word >> 20, 12))
    elif op == OP_STORE:
        imm = (((word >> 25) & 0x7F) << 5) | ((word >> 7) & 0x1F)
        d.update(kind="store", imm=sext(imm, 12))
    elif op == OP_IMM:
        d.update(kind="imm", imm=sext(word >> 20, 12))
    elif op == OP_REG:
        d.update(kind="reg")
    elif op == OP_SYSTEM:
        d.update(kind="system")
    elif op == OP_MISC:
        d.update(kind="fence")
    else:
        d.update(kind="unknown")
    return d



# =========================================================================== #
# 展开式 RAM（load/store 的实现基础）
# =========================================================================== #
class FlatRAM:
    """可写的连续栈和工作区；每个字对应一个 stage1 单元。"""

    def __init__(self, base_cell: int, nwords: int, indexed: bool = False):
        self.base_cell = base_cell
        self.nwords = nwords
        self.indexed = indexed

    def cell(self, word_index: int) -> int:
        return self.base_cell + word_index

# =========================================================================== #
# stage1 代码发射器
# =========================================================================== #
class Emit:
    """生成 stage1 文本，精确跟踪三条磁带的指针位置。

    stage1 的 `>N`/`<N`（可附带格数）是相对移动，但**指针位置在编译期已知**（循环必须平衡），
    所以这里维护 `pos[3]`，`at(tape, cell)` 生成最少的相对移动。

    所有指令都设计成**结束时指针位置确定**，因此跟踪永远精确。
    """

    def __init__(self):
        self.lines: list[str] = []
        # 与 lines 一一对应的归属标签（代码热力图映射用）：
        # `insn:0x...` / `guard:0x...` / `init` / `dispatch` / `mem:load` ...
        self.owners: list[str] = []
        self.owner = "init"
        self.pos = [0, 0, 0]
        self.n = 0

    def set_owner(self, owner: str) -> None:
        self.owner = owner

    def _append_line(self, s: str) -> None:
        self.lines.append(s)
        self.owners.append(self.owner)

    # ---------- 基础 ----------
    def at(self, tape: int, cell: int) -> None:
        """把磁带 tape 的指针移到 cell。"""
        assert cell >= 0
        d = cell - self.pos[tape]
        t = tape + 1
        if d:
            op = f">{t}" if d > 0 else f"<{t}"
            count = abs(d)
            self._append_line(f"{op}#{count}" if count > 2 else op * count)
        self.pos[tape] = cell

    def raw(self, s: str) -> None:
        self._append_line(s)

    def unique(self, p: str) -> str:
        self.n += 1
        return f"{p}{self.n}"

    def code(self) -> str:
        return "\n".join(x for x in self.lines if x)

    def owner_lines(self) -> list[str]:
        """返回与 :meth:`code` 的每个非空行一一对应的归属标签。"""
        return [o for x, o in zip(self.lines, self.owners) if x]

    # ---------- 寄存器 / 单元 ----------
    REG = 0          # x0..x31
    T0 = 32
    T1 = 36
    T2 = 40
    PC = 44
    NEXT = 48
    RUN = 52
    EXIT = 56
    GUARD = 60
    T3 = 76
    INDEX = 79         # 与条件格相邻，减少展开访存时的磁头移动
    T4 = 80
    T5 = 84
    T6 = 88
    T7 = 92
    T8 = 96
    MEM_INDEX = 97     # The next stage1 cell is the indexed word operand.
    DVAL = 68          # 共享间接跳转服务的目标地址
    MATCHFLAG = 100    # 共享间接跳转服务的比较格（不复用 GUARD）

    # 动态访存服务的状态在整个服务调用期间保持有效。
    MEM_ADDR = 104
    MEM_VALUE = 105
    MEM_COUNT = 106
    MEM_KIND = 107
    MEM_RD = 108
    MEM_RETURN = 109
    MEM_WORD = 110
    MEM_BYTE = 111
    MEM_MASK = 112
    MEM_TMP = 113

    @staticmethod
    def reg(i: int) -> int:
        return Emit.REG + i          # 每个寄存器占一个 stage1 cell（32 位）

    @staticmethod
    def ram(i: int) -> int:
        return i

    # ---------- 常用操作 ----------
    def zero(self, cell: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f"z{tape+1}")

    def setc(self, cell: int, v: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f"k{tape+1}#0x{v & MASK32:08x}")

    def copy(self, dst: int, src: int, tape: int = 0,
             sp: int | None = None) -> None:
        """dst = src（src 保持）。结束时磁头**留在 dst**。"""
        self.at(tape, dst)
        self.raw(f"c{tape+1}@{src}")

    def write(self, dst: int, src: int) -> None:
        """dst = src，stage1 磁头留在 src，省去中间代码里的定位指令。"""
        self.at(0, src)
        self.raw(f"w1@{dst}")

    def add_to(self, dst: int, src: int, tape: int = 0) -> None:
        """dst += src（src 保持）。"""
        self.at(tape, dst)
        self.raw(f"q{tape+1}@{src}")

    def sub_from(self, dst: int, src: int, tape: int = 0) -> None:
        """dst -= src（src 保持）。"""
        self.at(tape, dst)
        self.raw(f"r{tape+1}@{src}")

    def and_to(self, dst: int, src: int, tape: int = 0) -> None:
        self.at(tape, dst)
        self.raw(f"&{tape+1}@{src}")

    def or_to(self, dst: int, src: int, tape: int = 0) -> None:
        self.at(tape, dst)
        self.raw(f"|{tape+1}@{src}")

    def xor_to(self, dst: int, src: int, tape: int = 0) -> None:
        self.at(tape, dst)
        self.raw(f"^{tape+1}@{src}")

    def addi(self, cell: int, v: int, tape: int = 0) -> None:
        """cell += v（常量）。v==0 时也仍然定位磁头，保持后续操作位置正确。"""
        self.at(tape, cell)
        if v:
            self.raw(f"a{tape+1}#0x{v & MASK32:08x}")

    def shl(self, cell: int, n: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f"G{tape+1}#0x{n:08x}")

    def shr(self, cell: int, n: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f"H{tape+1}#0x{n:08x}")

    def sar(self, cell: int, n: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f"I{tape+1}#0x{n:08x}")

    def not_(self, cell: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f"~{tape+1}")

    def out(self, cell: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f".{tape+1}")

    def inp(self, cell: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f",{tape+1}")

    def loop_open(self, cell: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f"[{tape+1}")

    def loop_close(self, cell: int, tape: int = 0) -> None:
        self.at(tape, cell)
        self.raw(f"]{tape+1}")

    def flag_open(self, cell: int) -> None:
        self.at(0, cell)
        self.raw("{1")

    def flag_close(self, cell: int) -> None:
        self.at(0, cell)
        self.raw("}1")


    # ---------- 展开式间接寻址（load/store 的基础） ----------
    # stage1 没有运行时指针，但我们可以**把 RAM 的每个槽位都当成静态单元**，
    # 然后对「运行时下标」逐个槽位做相等比较，命中就条件读写。
    # 代价 O(槽位数)，但槽位数是编译期常量，所以是常数。
    def eq_const(self, src: int, k: int, out: int, scratch: int) -> None:
        """out = (src == k) ? 1 : 0。src 保持。k 是编译期常量。

        实现：out = src ^ k ; out = (out == 0)
        ⚠ 每一步都必须显式 at()：stage1 的 X/L 只作用于**当前磁头**所指单元，
        依赖上一条指令留下的位置会在多次调用后失步。
        """
        self.copy(out, src)
        if k:
            self.at(0, out)
            self.raw(f"X1#0x{k & MASK32:08x}")
        self.at(0, out)
        self.raw("L1#0x00000001")        # out = (out < 1) = (out == 0)

    def if_assign(self, dst: int, src: int, cond: int, scratch: int) -> None:
        """若 cond 非零则 dst = src（cond、src 保持）。

        ## 关键：循环条件格必须用独立格
        `scratch = cond` 然后 `scratch[ scratch- dst=src ]` —— 循环体只碰 dst，
        不碰 scratch，所以 `]` 能正常退出。若把 cond 本身当循环条件、
        又在循环体里改它，就会死循环（本项目实测踩过）。
        """
        self.copy(scratch, cond)
        self.loop_open(scratch)
        self.raw("-1")                   # 清零（只执行一次）
        self.copy(dst, src)
        self.loop_close(scratch)

    def if_assign_const(self, dst: int, k: int, cond: int,
                        scratch: int) -> None:
        """若 cond 非零则 dst = k（常量）。"""
        self.copy(scratch, cond)
        self.loop_open(scratch)
        self.raw("-1")
        self.setc(dst, k)
        self.loop_close(scratch)

    # ---------- 判定助手 ----------
    def is_zero(self, dst: int, src: int, tape: int = 0) -> None:
        """dst = (src == 0) ? 1 : 0。src 保持。"""
        self.copy(dst, src, tape)
        self.at(tape, dst)
        self.raw(f"L{tape+1}#0x00000001")     # C = (C < 1) = iszero

    def is_nonzero(self, dst: int, src: int, tape: int = 0) -> None:
        """dst = (src != 0) ? 1 : 0。src 保持。

        先求 iszero（1/0），再与 1 异或即得 1-iszero —— 对 0/1 值成立。
        """
        self.is_zero(dst, src, tape)
        self.at(tape, dst)
        self.raw(f"X{tape+1}#0x00000001")

    def if_cell(self, cond: int, body, then_label: str | None = None,
                tape: int = 0) -> None:
        """`cond` 非零时执行 body()。

        `cond` 是 stage1 单元（32 位）。因为 `[N` 在 cell 为 0 时跳过，
        直接 `[N`/`]N` 即可 —— 但**循环体必须把 cond 清零**，否则死循环。
        所以先用 is_nonzero 归一化成 0/1，再在循环体开头把它清零。
        """
        f = self.T2                      # 专用标志单元
        self.e.is_nonzero(f, cond, tape)
        self.loop_open(f, tape)
        self.raw(f"-{tape+1}")           # 清零（只跑一次）
        body()
        self.loop_close(f, tape)

    def if_else_cell(self, cond: int, then_body, else_body,
                     tape: int = 0) -> None:
        """cond 非零走 then_body，否则走 else_body。"""
        f, nf = self.T1, self.T2
        self.e.is_nonzero(f, cond, tape)
        self.e.is_zero(nf, cond, tape)
        self.loop_open(f, tape)
        self.raw(f"-{tape+1}")
        then_body()
        self.loop_close(f, tape)
        self.loop_open(nf, tape)
        self.raw(f"-{tape+1}")
        else_body()
        self.loop_close(nf, tape)

# =========================================================================== #
# RV32I → stage1 编译器
# =========================================================================== #
class RV32Compiler(LinuxSyscallsMixin):
    """把 RV32I 镜像编译成 stage1 程序。

    ## 结构
    整个程序是：

        RUN = 1
        RUN[  RUN-                 # 外层分发循环（RUN 被 halt 清零后退出）
              <块 0 守卫>
              <块 1 守卫>
              ...
        ]

    每个块的守卫是：
        flag = (NEXT == 块号)
        flag[ flag-   <块体>   ]

    块体末尾把 NEXT 设成后继块号。因为每个块体结束时 NEXT 已经更新，
    外层循环下一轮就会进入正确的块。

    ## 为什么「守卫」用 == 比较而不是二分树
    块数量对真实程序是几十到几百。逐块比较是 O(块数)，但每个块只做一次
    「相等判定」（代价 O(1) 的窗口比较），实测比二分树的代码量小得多，
    而且避免了平衡树的复杂生成逻辑。对正确性优先的目标，这个选择更稳。
    """

    #: 默认栈和工作区的起始地址；镜像与此区间重叠时自动后移。
    RAM_BASE = 0x10000
    #: 模拟 RAM 的字数（每个字一个 stage1 单元）。栈从顶部向下增长，
    #: gcc 的栈帧常用 `sw ra,60(sp)` 这类正偏移，所以需要足够空间。
    RAM_WORDS = 64
    #: RAM 槽在 stage1 tape1 上的起始 cell（紧跟标量单元区之后）
    RAM_CELL_BASE = 120
    INDIRECT_SERVICE_OFFSET = 4  # Reserved IDs below this belong to memory and Linux services.
    DISPATCH_LIMIT = 64

    def __init__(self, prog_image: bytes, symbols: dict, entry: int,
                 base: int = 0, max_steps_note: str = "",
                 sections: dict | None = None, ram_bytes: int | None = None,
                 linux_syscalls: bool = False):
        self.linux_syscalls = linux_syscalls
        # The syscall message marshaller uses cells 120..143 for its state.
        if linux_syscalls:
            self.RAM_CELL_BASE = 144
        self.image = prog_image
        self.symbols = symbols
        self.base = base
        self.entry = entry
        self.words: dict[int, int] = {}
        # 指令和数据共享 RV32 地址空间，只有可执行节参与指令解码。
        self.memory_values: dict[int, int] = {}
        self.read_masks: dict[int, int] = {}
        self.write_masks: dict[int, int] = {}
        exec_words: set[int] = set()
        if not sections:
            sections = {'.text': {'addr': base, 'size': len(prog_image)}}
        ranges = []
        for name, sec in sections.items():
            start = sec['addr']
            end = start + sec['size']
            flags = sec.get('flags')
            executable = ('x' in flags if flags is not None else
                          name.startswith(('.text', '.init', '.fini')))
            nobits = sec.get('nobits', name.startswith(('.bss', '.sbss')))
            writable = ('w' in flags if flags is not None else
                        name.startswith(('.data', '.sdata', '.bss', '.sbss')))
            if not 0 <= start <= end <= 1 << 32:
                raise LowerError(f"节 {name} 的地址范围无效")
            if start == end:
                continue
            if not nobits and (start < base or end > base + len(prog_image)):
                raise LowerError(f"节 {name} 不在镜像内")
            ranges.append((start, end))
            if executable:
                if start % 4 or end > base + len(prog_image):
                    raise LowerError(f"可执行节 {name} 未对齐或不在镜像内")
                for addr in range(start, end - 3, 4):
                    self.words[addr] = struct.unpack_from('<I', prog_image, addr - base)[0]
                    exec_words.add(addr)
            for addr in range(start, end):
                word, shift = addr & ~3, (addr & 3) * 8
                mask = 0xff << shift
                if self.read_masks.get(word, 0) & mask:
                    raise LowerError(f"节 {name} 与其他节地址重叠")
                self.read_masks[word] = self.read_masks.get(word, 0) | mask
                if writable:
                    self.write_masks[word] = self.write_masks.get(word, 0) | mask
                value = 0 if nobits else prog_image[addr - base]
                self.memory_values[word] = self.memory_values.get(word, 0) | (value << shift)
        if entry not in self.words:
            raise LowerError(f"入口地址 0x{entry:08x} 不在可执行指令中")
        self.e = Emit()
        self.block_ids: dict[int, int] = {}
        self.blocks: list[tuple[int, list[int]]] = []   # (起始地址, 指令地址列表)
        self.warnings: list[str] = []
        # 每个 RAM 字占一个 stage1 单元
        if ram_bytes is None:
            ram_bytes = self.RAM_WORDS * 4
        if ram_bytes < 64 or ram_bytes % 4:
            raise LowerError("RAM 大小必须至少为 64 字节，且是 4 的倍数")
        self.ram_base = self.RAM_BASE
        if any(start < self.ram_base + ram_bytes and end > self.ram_base
               for start, end in ranges):
            self.ram_base = (max(end for _, end in ranges) + 0xfff) & ~0xfff
        if self.ram_base + ram_bytes > 1 << 32:
            raise LowerError("RAM 地址范围超出 RV32 地址空间")
        indexed = ram_bytes // 4 + len(self.write_masks) >= 1024
        self.ram = FlatRAM(256 if indexed else self.RAM_CELL_BASE, ram_bytes // 4, indexed)
        self.memory_cells: dict[int, int] = {}
        for i in range(self.ram.nwords):
            addr = self.ram_base + 4 * i
            self.memory_cells[addr] = self.ram.cell(i)
            self.memory_values[addr] = 0
            self.read_masks[addr] = MASK32
            self.write_masks[addr] = MASK32
        # 可写镜像节使用独立的单元，地址仍是汇编器给出的地址。
        for i, addr in enumerate(sorted(a for a in self.write_masks
                                        if a not in self.memory_cells)):
            self.memory_cells[addr] = self.ram.cell(self.ram.nwords + i)
        self.rom = {a: v for a, v in self.memory_values.items()
                    if a not in self.memory_cells}
        self.read_cells = self.memory_cells.copy()
        if self.ram.indexed:
            next_cell = len(self.memory_cells)
            rom_order = sorted(self.rom, key=lambda addr: (addr in exec_words, addr))
            for i, addr in enumerate(rom_order, next_cell):
                self.read_cells[addr] = self.ram.cell(i)
        # Syscall data buffers live in writable RAM/data or read-only data
        # sections.  Executable code words are excluded from the syscall
        # buffer selection tree so larger programs do not blow up the
        # generated syscall service.
        self.exec_words = exec_words
        self.syscall_read_masks = {w: m for w, m in self.read_masks.items()
                                   if w not in exec_words}
        self.syscall_memory_values = {w: v for w, v in self.memory_values.items()
                                      if w not in exec_words}
        # 栈指针初始值：RAM **顶部**（栈向下增长，但 gcc 的帧内偏移是正的
        # `xx(sp)`，所以 sp 应指向一块"向下留出空间"的顶部位置）。
        # 留出 64 字节给最外层帧
        self.sp_init = (self.ram_base + ram_bytes - 64) & ~15

    # ---------------- 基本块划分 ----------------
    def build_blocks(self, extra_leaders: set[int] | None = None) -> None:
        """按跳转目标切分基本块。"""
        addrs = sorted(self.words)
        self.blocks = []
        self.block_ids = {}
        leaders: set[int] = set(extra_leaders or ())
        if addrs:
            leaders.add(addrs[0])
        leaders.update(a for prev, a in zip(addrs, addrs[1:]) if a != prev + 4)
        for a in addrs:
            d = decode(self.words[a])
            k = d["kind"]
            if k in ("jal", "branch"):
                tgt = a + d["imm"]
                if tgt in self.words:
                    leaders.add(tgt)
                if a + 4 in self.words:
                    leaders.add(a + 4)
            elif k in ("jalr",):
                if a + 4 in self.words:
                    leaders.add(a + 4)
        # entry 也是 leader
        if self.entry in self.words:
            leaders.add(self.entry)
        cur: list[int] = []
        blk_start = None
        for a in addrs:
            if a in leaders:
                if cur:
                    self.blocks.append((blk_start, cur))
                cur = [a]
                blk_start = a
            else:
                cur.append(a)
        if cur:
            self.blocks.append((blk_start, cur))
        for i, (st, _) in enumerate(self.blocks):
            self.block_ids[st] = i

    def block_of(self, addr: int) -> int | None:
        return self.block_ids.get(addr)

    # ---------------- 生成 ----------------
    def gen(self) -> str:
        # 动态访存会调用共享服务。服务返回前不能执行下一条指令，
        # 因此在这些指令后切块；重新传播直到所有动态访问都位于块尾。
        extra_leaders: set[int] = set()
        while True:
            self.build_blocks(extra_leaders)
            self.scan_sp_consts()
            splits = {addrs[i + 1] for _, addrs in self.blocks
                      for i, addr in enumerate(addrs[:-1])
                      if decode(self.words[addr])['kind'] in ('load', 'store')
                      and self._mem_consts.get(addr) is None}
            if self.linux_syscalls:
                splits.update(addrs[i + 1] for _, addrs in self.blocks
                              for i, addr in enumerate(addrs[:-1])
                              if self.words[addr] == 0x00000073)
            if not splits - extra_leaders:
                break
            extra_leaders.update(splits)
        mem_services = {decode(word)['kind'] for addr, word in self.words.items()
                        if self._mem_consts.get(addr) is None
                        and decode(word)['kind'] in ('load', 'store')}
        syscall_numbers = self.linux_syscall_numbers() if self.linux_syscalls else None
        self.has_indirect_jump = False
        e = self.e
        e.set_owner("init")
        # 初始化
        e.setc(e.reg(0), 0)                  # x0 恒为 0（RV32I 规定）
        # x1(ra) = 哨兵地址：main 的 `ret` 会跳到这里 ⇒ 不匹配任何块 ⇒ halt。
        #
        # ## 为什么需要哨兵
        # gcc 对 `return fib(10)` 生成 `tail fib`（`auipc`+`jalr`），不设 ra。
        # 于是 fib 的 `ret`（`jalr x0,0(ra)`）用的是 main 的 ra。若 ra 初值为 0，
        # 而 fib 恰好被链接在地址 0x0，`ret` 就会**跳回 fib 重新执行** ——
        # 实测表现为无限循环（x10 先正确变成 55，随后被下一次调用覆盖）。
        # 用一个不可能等于任何块起始地址的值做哨兵即可。
        e.setc(e.reg(1), 0xFFFFFFFC)
        # 栈指针 x2 指向模拟 RAM 末尾（向下增长）
        e.setc(e.reg(2), self.sp_init)
        if self.ram.indexed:
            run = bytearray()
            start, last = 0, -2
            for addr, cell in sorted(self.read_cells.items(), key=lambda item: item[1]):
                value = self.memory_values[addr]
                if not value:
                    continue
                if cell != last + 1:
                    if run:
                        e.raw(f"Y1@{start}:{run.hex()}")
                    run.clear()
                    start = cell
                run.extend(value.to_bytes(4, "little"))
                last = cell
            if run:
                e.raw(f"Y1@{start}:{run.hex()}")
        else:
            for addr, cell in self.read_cells.items():
                if self.memory_values[addr]:
                    e.setc(cell, self.memory_values[addr])
        e.setc(e.RUN, 1)
        e.setc(e.NEXT, self.block_of(self.entry) or 0)
        # 外层分发循环：RUN 被 halt 清零后自然退出
        e.set_owner("dispatch")
        e.loop_open(e.RUN)
        if len(self.blocks) < self.DISPATCH_LIMIT:
            for i in range(len(self.blocks)):
                self.gen_block_guard(i)
        else:
            self._gen_block_tree(0, len(self.blocks))
        if 'load' in mem_services:
            e.set_owner("mem:load")
            self.gen_mem_service_guard(False)
        if 'store' in mem_services:
            e.set_owner("mem:store")
            self.gen_mem_service_guard(True)
        if self.has_indirect_jump:
            e.set_owner("dispatch")
            self.gen_indirect_service_guard()
        if self.linux_syscalls:
            e.set_owner("linux:service")
            self.gen_linux_service_guard(syscall_numbers)
        e.set_owner("dispatch")
        e.loop_close(e.RUN)
        self.line_owners = e.owner_lines()
        return e.code()

    def _gen_block_tree(self, lo: int, hi: int) -> None:
        if hi - lo == 1:
            self.gen_block_guard(lo)
            return
        mid = (lo + hi) // 2
        self.e.set_owner("dispatch")
        self._partition(self.e.NEXT, mid, self.e.MATCHFLAG,
                        lambda: self._gen_block_tree(lo, mid),
                        lambda: self._gen_block_tree(mid, hi))

    def linux_syscall_numbers(self) -> set[int] | None:
        """Find numbers assigned within each ecall's block, or keep the full table."""
        numbers = {93}  # halt() uses exit even if the original image has no ecall.
        for _, addrs in self.blocks:
            if self.words[addrs[-1]] != 0x73:
                continue
            for addr in reversed(addrs[:-1]):
                d = decode(self.words[addr])
                if d['rd'] != 17 or d['kind'] not in ('imm', 'reg', 'load', 'lui', 'auipc'):
                    continue
                if (d['kind'], d['f3'], d['rs1']) != ('imm', 0, 0):
                    return None
                numbers.add(d['imm'] & MASK32)
                break
            else:
                return None
        return numbers

    def gen_block_guard(self, bid: int) -> None:
        """NEXT == bid 时执行一次块体。"""
        e = self.e
        start = self.blocks[bid][0]
        owner = f"guard:0x{start:08x}"
        e.set_owner(owner)
        e.eq_const(e.NEXT, bid, e.GUARD, e.T5)
        e.flag_open(e.GUARD)
        e.zero(e.GUARD)
        self.gen_block_body(bid)
        e.set_owner(owner)
        e.flag_close(e.GUARD)
        # 每个守卫结束都要把磁头拉回 RUN 的位置：外层 `[1 … ]1` 要求两端
        # 在同一 cell；块体内部移动过，不归位就会让下一轮从错误位置开始。
        e.at(0, e.RUN)

    def gen_block_body(self, bid: int) -> None:
        """生成块体。

        ## 末尾必须设置 NEXT
        如果块的最后一条指令是 `jal`/`jalr`/分支，它已经设好了 NEXT。
        否则（顺序直落）必须显式把 NEXT 设为**顺序块**，否则外层分发循环
        会永远重复执行同一个块 —— 实测就是这样死循环的。

        ## 块落出镜像末尾 = 程序结束
        必须把 `RUN` 清零来退出最外层分发循环。注意 `clear_cell(RUN)` 会
        自己定位磁头，但紧接着的 `at(0, RUN)` 不能撤掉 —— 早期版本在
        `z1` 之后又发射了 8 个 `>1`，把清零作用到了别的格上。
        """
        start, addrs = self.blocks[bid]
        for idx, a in enumerate(addrs):
            self.e.set_owner(f"insn:0x{a:08x}")
            d = decode(self.words[a])
            if self.linux_syscalls and self.words[a] == 0x00000073:
                if idx != len(addrs) - 1:
                    raise LowerError("Linux ecall 必须位于基本块末尾")
                self.gen_linux_call(a + 4)
                return
            if d["kind"] in ("load", "store"):
                ca = self.mem_addr_const(bid, idx)
                if ca is not None:
                    if d["kind"] == "load":
                        self.gen_load(d, const_addr=ca)
                    else:
                        self.gen_store(d, const_addr=ca)
                    continue
                if idx != len(addrs) - 1:
                    raise LowerError("动态访存必须位于基本块末尾")
                self.gen_mem_call(d, a + 4)
                return
            self.gen_ins(a, self.words[a])
        self.e.set_owner(f"insn:0x{addrs[-1]:08x}")
        last = decode(self.words[addrs[-1]])
        if last["kind"] in ("jal", "jalr", "branch"):
            return
        nxt = addrs[-1] + 4
        if nxt in self.words:
            self.set_next(nxt)
        else:
            self.halt()


    # ---------------- 栈偏移常量传播 ----------------
    def scan_sp_consts(self) -> None:
        """沿直接控制流传播 sp/s0。来自不同栈帧的值若有冲突，就退回动态寻址。

        states 中缺失的块尚未到达，None 表示已到达但值未知。调用返回时寄存器
        可能被动态恢复，因此对返回点不假设任何已知值。
        """
        states = {}
        pending = []

        def merge(addr, state):
            bid = self.block_of(addr)
            if bid is None:
                return
            if bid in states:
                old = states[bid]
                state = tuple(a if a == b else None for a, b in zip(old, state))
                if state == old:
                    return
            states[bid] = state
            pending.append(bid)

        merge(self.entry, (self.sp_init, None))
        self._mem_consts = {}
        unknown_indirect = False
        while pending:
            bid = pending.pop()
            addrs = self.blocks[bid][1]
            regs = {2: states[bid][0], 8: states[bid][1]}
            for a in addrs:
                d = decode(self.words[a])
                kind, rd = d['kind'], d['rd']
                base = regs.get(d['rs1'])
                if kind in ('load', 'store'):
                    self._mem_consts[a] = (None if base is None else
                                           (base + d['imm']) & MASK32)
                if rd in regs and kind in ('imm', 'reg', 'load', 'lui', 'auipc', 'jal', 'jalr'):
                    if kind == 'imm' and d['f3'] == 0 and base is not None:
                        regs[rd] = (base + d['imm']) & MASK32
                    else:
                        regs[rd] = None
            state = regs[2], regs[8]
            if kind in ('jal', 'branch'):
                merge(a + d['imm'], state)
            elif kind == 'jalr':
                target = self._static_jalr_target(addrs, len(addrs) - 1)
                if target is not None:
                    merge(target, state)
                elif not (d['rd'] == 0 and d['rs1'] == 1 and d['imm'] == 0):
                    # 函数指针等间接跳转可能进入任意块。不能沿用仅从
                    # 直接边推导出的栈地址；标准 ret 的返回点由调用边处理。
                    if not unknown_indirect:
                        unknown_indirect = True
                        for start, _ in self.blocks:
                            merge(start, (None, None))
            if kind not in ('jal', 'jalr'):
                merge(a + 4, state)
            elif rd:
                merge(a + 4, (None, None))
        self.blk_ent_sp = {i: states.get(i, (None, None))[0] for i in range(len(self.blocks))}

    def _static_jalr_target(self, addrs: list[int], idx: int) -> int | None:
        """若 idx 处的 jalr 目标可由前一条 auipc 静态确定，返回目标地址。"""
        if idx <= 0 or idx >= len(addrs):
            return None
        d = decode(self.words[addrs[idx]])
        if d["kind"] != "jalr" or not d["rs1"]:
            return None
        prev = decode(self.words[addrs[idx - 1]])
        if prev["kind"] == "auipc" and prev["rd"] == d["rs1"]:
            # x[rs1] = addr(auipc) + prev.imm ; target = that + d.imm
            base = addrs[idx - 1] + prev["imm"]
            return (base + d["imm"]) & 0xFFFFFFFE
        return None

    def mem_addr_const(self, bid: int, idx_in_block: int) -> int | None:
        """块 bid 内第 idx_in_block 条指令处的绝对字节地址（若 sp 已知）。"""
        return self._mem_consts.get(self.blocks[bid][1][idx_in_block])

    # ---------------- 单条指令 ----------------
    def set_reg(self, rd: int, value_cell: int) -> None:
        """rd = value_cell（x0 丢弃）。"""
        if rd == 0:
            return
        self.e.copy(self.e.reg(rd), value_cell)
        # copy() 结束时磁头在 reg(rd)；显式归位，保证后续 addi 等作用在同一格
        self.e.at(0, self.e.reg(rd))

    def set_reg_const(self, rd: int, v: int) -> None:
        if rd == 0:
            return
        self.e.setc(self.e.reg(rd), v)

    def gen_ins(self, addr: int, word: int) -> None:
        e = self.e
        d = decode(word)
        k = d["kind"]
        rd, rs1, rs2 = d["rd"], d["rs1"], d["rs2"]
        imm = d.get("imm", 0)
        f3, f7 = d["f3"], d["f7"]

        if k == "lui":
            self.set_reg_const(rd, d["imm"])
        elif k == "auipc":
            self.set_reg_const(rd, (addr + d["imm"]) & MASK32)
        elif k == "imm":
            self.gen_op_imm(d, addr)
        elif k == "reg":
            self.gen_op_reg(d, addr)
        elif k == "load":
            self.gen_load(d)
        elif k == "store":
            self.gen_store(d)
        elif k == "branch":
            self.gen_branch(d, addr)
        elif k == "jal":
            self.set_reg_const(rd, (addr + 4) & MASK32)
            self.set_next(addr + d["imm"])
        elif k == "jalr":
            # A `call`/tail-call pseudo-instruction is an adjacent
            # auipc rs1 + jalr offset(rs1).  When the target is a known
            # code address, dispatch directly instead of emitting the
            # full O(blocks) dynamic matcher.
            target = None
            if not (rd == 0 and rs1 == 1 and imm == 0):
                prev_addr = addr - 4
                if prev_addr in self.words:
                    pd = decode(self.words[prev_addr])
                    if pd["kind"] == "auipc" and pd["rd"] == rs1:
                        target = (prev_addr + pd["imm"] + imm) & MASK32 & ~1
            if target is not None and target in self.words:
                if rd:
                    self.set_reg_const(rd, (addr + 4) & MASK32)
                self.set_next(target)
                return
            # jalr rd, imm(rs1)：target = (x[rs1] + imm) & ~1
            # ⚠ 先算目标（用 rs1 的当前值），再写 rd —— 因为 rd 可能就是 rs1。
            e.copy(e.T0, e.reg(rs1))
            if imm:
                e.addi(e.T0, imm)
            e.at(0, e.T0)
            e.raw("A1#0xfffffffe")       # target &= ~1（RV32I 规定）
            if rd:
                self.set_reg_const(rd, (addr + 4) & MASK32)   # 返回地址
            self.set_next_dynamic(e.T0)
        elif k == "system":
            self.gen_system(d)
        elif k == "fence":
            pass
        else:
            self.warnings.append(f"0x{addr:08x}: 未实现的指令 0x{word:08x}")
            raise LowerError(f"0x{addr:08x}: 未实现的 RV32I 指令 0x{word:08x}"
                             f"（kind={k}）")

    def halt(self) -> None:
        """结束程序；Linux 模式经 exit(a0) 返回状态。"""
        if self.linux_syscalls:
            # Returning from the entry point has the same status as exit(a0).
            self.e.setc(self.e.reg(17), 93)
            self.e.setc(self.e.NEXT, len(self.blocks) + 3)
        else:
            self.e.at(0, self.e.RUN)
            self.e.raw("z1")

    def set_next(self, target_addr: int) -> None:
        """NEXT = 目标地址所属块号。"""
        bid = self.block_of(target_addr)
        if bid is None:
            raise LowerError(f"跳转目标 0x{target_addr:08x} 不在镜像内")
        self.e.setc(self.e.NEXT, bid)

    def set_next_dynamic(self, cell: int) -> None:
        """将已经算好的目标地址交给共享间接跳转服务。"""
        self.has_indirect_jump = True
        self.e.copy(self.e.DVAL, cell)
        self.e.setc(self.e.NEXT, len(self.blocks) + self.INDIRECT_SERVICE_OFFSET)

    def gen_indirect_service_guard(self) -> None:
        """把运行时的代码地址（含地址 0）换算为块号，未匹配则退出。"""
        e = self.e
        service = len(self.blocks) + self.INDIRECT_SERVICE_OFFSET
        e.eq_const(e.NEXT, service, e.GUARD, e.T5)
        e.loop_open(e.GUARD)
        e.zero(e.GUARD)

        def resolve(lo: int, hi: int) -> None:
            if hi - lo == 1:
                e.eq_const(e.DVAL, self.blocks[lo][0], e.MATCHFLAG, e.T5)
                e.flag_open(e.MATCHFLAG)
                e.zero(e.MATCHFLAG)
                e.setc(e.NEXT, lo)
                e.flag_close(e.MATCHFLAG)
                return
            mid = (lo + hi) // 2
            self._partition(e.DVAL, self.blocks[mid][0], e.MATCHFLAG,
                            lambda: resolve(lo, mid), lambda: resolve(mid, hi))

        resolve(0, len(self.blocks))
        e.eq_const(e.NEXT, service, e.MATCHFLAG, e.T5)
        e.loop_open(e.MATCHFLAG)
        e.zero(e.MATCHFLAG)
        self.halt()
        e.loop_close(e.MATCHFLAG)
        e.loop_close(e.GUARD)
        e.at(0, e.RUN)

    def _partition(self, value: int, pivot: int, flag: int,
                   left: Callable[[], None], right: Callable[[], None]) -> None:
        """Emit mutually exclusive branches on an unsigned range boundary."""
        e = self.e
        e.copy(flag, value)
        e.raw(f"L1#0x{pivot:08x}")
        e.flag_open(flag)
        e.zero(flag)
        left()
        e.flag_close(flag)
        e.copy(flag, value)
        e.raw(f"L1#0x{pivot:08x} X1#1")
        e.flag_open(flag)
        e.zero(flag)
        right()
        e.flag_close(flag)

    # ---------------- OP-IMM ----------------
    def gen_op_imm(self, d: dict, addr: int) -> None:
        e = self.e
        rd, rs1, imm, f3, f7 = d["rd"], d["rs1"], d["imm"], d["f3"], d["f7"]
        if f3 == 0:                                   # ADDI
            if rd == 0:
                return
            if rd == rs1:
                e.addi(e.reg(rd), imm)
            else:
                self.set_reg(rd, e.reg(rs1))
                if rd:
                    e.addi(e.reg(rd), imm)
        elif f3 == 2:                                 # SLTI
            self.gen_slti(d, signed=True)
        elif f3 == 3:                                 # SLTIU
            self.gen_slti(d, signed=False)
        elif f3 == 4:                                 # XORI
            self.set_reg(rd, e.reg(rs1))
            if rd:
                e.at(0, e.reg(rd)); e.raw(f"X1#0x{imm & MASK32:08x}")
        elif f3 == 6:                                 # ORI
            self.set_reg(rd, e.reg(rs1))
            if rd:
                e.at(0, e.reg(rd)); e.raw(f"O1#0x{imm & MASK32:08x}")
        elif f3 == 7:                                 # ANDI
            self.set_reg(rd, e.reg(rs1))
            if rd:
                e.at(0, e.reg(rd)); e.raw(f"A1#0x{imm & MASK32:08x}")
        elif f3 == 1:                                 # SLLI
            self.set_reg(rd, e.reg(rs1))
            if rd:
                e.shl(e.reg(rd), imm & 31)
        elif f3 == 5:
            self.set_reg(rd, e.reg(rs1))
            if rd:
                if f7 & 0x20:
                    e.sar(e.reg(rd), imm & 31)
                else:
                    e.shr(e.reg(rd), imm & 31)
        else:
            raise LowerError(f"0x{addr:08x}: 未实现的 OP-IMM f3={f3}")

    def gen_slti(self, d: dict, signed: bool) -> None:
        """SLTI / SLTIU：rd = (rs1 < imm) ? 1 : 0。"""
        e = self.e
        rd, rs1, imm = d["rd"], d["rs1"], d["imm"]
        if rd == 0:
            return
        e.at(0, e.T0)
        e.raw(f"c1@{e.reg(rs1)}")
        if signed:
            e.at(0, e.T0)
            e.raw(f"J1#0x{imm & MASK32:08x}")
        else:
            e.at(0, e.T0)
            e.raw(f"L1#0x{imm & MASK32:08x}")
        e.at(0, e.reg(rd))
        e.raw("c1@%d" % e.T0)

    # ---------------- OP（寄存器-寄存器） ----------------
    def gen_op_reg(self, d: dict, addr: int) -> None:
        """寄存器-寄存器运算。

        ## ⚠ 寄存器别名（本项目踩过的关键 bug）
        `rd` 可能与 `rs2` 是同一个寄存器，例如 `add x6, x10, x6`。
        若先写 `rd = rs1` 再对 `rd` 做 `+= rs2`，此时 `rs2` 已被覆盖，
        结果变成 `rs1 + rs1` —— 实测 MD5 在第一条 `add` 就错成 `x6 = 2`。

        正确做法：**先把 rs2 复制到临时格**，再写 rd，最后用临时格运算。
        """
        e = self.e
        rd, rs1, rs2, f3, f7 = d["rd"], d["rs1"], d["rs2"], d["f3"], d["f7"]
        if rd == 0:
            return
        if f7 == 1:                                   # M 扩展
            self.gen_m_op(rd, rs1, rs2, f3)
        elif f3 == 0 and f7 == 0x20:                  # SUB
            e.copy(e.T7, e.reg(rs2))                  # 先保存 rs2（防别名）
            self.set_reg(rd, e.reg(rs1))
            self.e.sub_from(e.reg(rd), e.T7)
            e.zero(e.T7)
        elif f3 == 0:                                 # ADD
            e.copy(e.T7, e.reg(rs2))
            self.set_reg(rd, e.reg(rs1))
            self.e.add_to(e.reg(rd), e.T7)
            e.zero(e.T7)
        elif f3 == 4:                                 # XOR
            e.copy(e.T7, e.reg(rs2))
            self.set_reg(rd, e.reg(rs1))
            self.e.xor_to(e.reg(rd), e.T7)
            e.zero(e.T7)
        elif f3 == 6:                                 # OR
            e.copy(e.T7, e.reg(rs2))
            self.set_reg(rd, e.reg(rs1))
            self.e.or_to(e.reg(rd), e.T7)
            e.zero(e.T7)
        elif f3 == 7:                                 # AND
            e.copy(e.T7, e.reg(rs2))
            self.set_reg(rd, e.reg(rs1))
            self.e.and_to(e.reg(rd), e.T7)
            e.zero(e.T7)
        elif f3 == 2:                                 # SLT（有符号）
            self.gen_slt_var(d, signed=True)
        elif f3 == 3:                                 # SLTU（无符号）
            self.gen_slt_var(d, signed=False)
        elif f3 == 1:                                 # SLL
            self.gen_shift_var(d, left=True, arith=False)
        elif f3 == 5:
            self.gen_shift_var(d, left=False, arith=bool(f7 & 0x20))
        else:
            raise LowerError(f"0x{addr:08x}: 未实现的 OP f3={f3}")

    def gen_m_op(self, rd: int, rs1: int, rs2: int, f3: int) -> None:
        """RV32M；先保存两个源，再写回 rd，支持所有寄存器别名。"""
        e = self.e
        a, b, result = e.T0, e.T1, e.T2
        sa, sb, flag, nonzero, adjust = e.T3, e.T4, e.T5, e.T6, e.T8
        e.copy(a, e.reg(rs1))
        e.copy(b, e.reg(rs2))

        def negate(cell: int) -> None:
            e.not_(cell)
            e.addi(cell, 1)

        def if_negative(src: int, dst: int) -> None:
            e.copy(flag, src)
            e.at(0, flag)
            e.raw("J1#0")
            e.loop_open(flag)
            e.raw("-1")
            negate(dst)
            e.loop_close(flag)

        if f3 <= 3:
            e.copy(result, a)
            e.at(0, result)
            e.raw(f"{'*' if f3 == 0 else 'u'}1@{b}")
            # Signed high = unsigned high minus the opposite operand for
            # each signed input whose sign bit is set.
            for src, other in ((a, b), (b, a))[:(2 if f3 == 1 else 1 if f3 == 2 else 0)]:
                e.copy(flag, src)
                e.at(0, flag)
                e.raw("J1#0")
                e.loop_open(flag)
                e.raw("-1")
                e.sub_from(result, other)
                e.loop_close(flag)
        elif f3 in (4, 5, 6, 7):
            signed = f3 in (4, 6)
            remainder = f3 in (6, 7)
            if signed:
                for dst, sign in ((a, sa), (b, sb)):
                    e.copy(sign, dst)
                    e.at(0, sign)
                    e.raw("J1#0")
                    if_negative(dst, dst)
            e.copy(result, a)
            e.at(0, result)
            e.raw(f"{'e' if remainder else 'd'}1@{b}")
            if signed:
                if remainder:
                    e.copy(adjust, sa)
                else:
                    # Division by zero returns all ones regardless of signs.
                    e.copy(flag, sa)
                    e.xor_to(flag, sb)
                    e.is_nonzero(nonzero, b)
                    e.zero(adjust)
                    e.loop_open(nonzero)
                    e.raw("-1")
                    e.copy(adjust, flag)
                    e.loop_close(nonzero)
                e.loop_open(adjust)
                e.raw("-1")
                negate(result)
                e.loop_close(adjust)
        else:
            raise LowerError(f"非法 M 指令 f3={f3}")
        self.set_reg(rd, result)

    # ---------------- LOAD / STORE ----------------
    _LOAD_WIDTH = {0: 1, 1: 2, 2: 4, 4: 1, 5: 2}
    _STORE_WIDTH = {0: 1, 1: 2, 2: 4}

    def _check_static_access(self, addr: int, width: int, store: bool) -> None:
        """静态地址的每个字节都必须属于相应的映射。"""
        masks = self.write_masks if store else self.read_masks
        for i in range(width):
            a = (addr + i) & MASK32
            if not masks.get(a & ~3, 0) & (0xff << (8 * (a & 3))):
                op = "写" if store else "读"
                raise LowerError(f"{op}地址 0x{a:08x} 不在可访问的映射中")

    def _static_word(self, dst: int, addr: int) -> None:
        """读取已知地址处的对齐字。"""
        if addr in self.memory_cells:
            self.e.copy(dst, self.memory_cells[addr])
        else:
            self.e.setc(dst, self.rom.get(addr, 0))

    def gen_load(self, d: dict, const_addr: int | None = None) -> None:
        """已知地址的快速路径；运行时地址由共享访存服务处理。"""
        if const_addr is None:
            raise LowerError("动态读取必须通过访存服务")
        f3, rd = d["f3"], d["rd"]
        if f3 not in self._LOAD_WIDTH:
            raise LowerError(f"非法 load f3={f3}")
        width = self._LOAD_WIDTH[f3]
        self._check_static_access(const_addr, width, False)
        e = self.e
        res, part = e.T7, e.T8
        if (const_addr & 3) + width <= 4:
            self._static_word(res, const_addr & ~3)
            if const_addr & 3:
                e.shr(res, (const_addr & 3) * 8)
            if width < 4:
                e.at(0, res)
                e.raw(f"A1#0x{(1 << (width * 8)) - 1:08x}")
            if f3 == 0:
                self._sign_extend(res, 0x80, 0xffffff00)
            elif f3 == 1:
                self._sign_extend(res, 0x8000, 0xffff0000)
            self.set_reg(rd, res)
            e.zero(res)
            return
        e.zero(res)
        done = 0
        while done < width:
            addr = (const_addr + done) & MASK32
            lane = addr & 3
            count = min(4 - lane, width - done)
            self._static_word(part, addr & ~3)
            if lane:
                e.shr(part, lane * 8)
            if count < 4:
                e.at(0, part)
                e.raw(f"A1#0x{(1 << (count * 8)) - 1:08x}")
            if done:
                e.shl(part, done * 8)
            e.add_to(res, part)  # 两部分占据不同字节
            done += count
        if f3 == 0:
            self._sign_extend(res, 0x80, 0xffffff00)
        elif f3 == 1:
            self._sign_extend(res, 0x8000, 0xffff0000)
        self.set_reg(rd, res)
        e.zero(res)

    def _sign_extend(self, cell: int, sign_bit: int, mask: int) -> None:
        """若符号位为 1，则填充高位。"""
        e = self.e
        c = e.T4
        e.copy(c, cell)
        e.at(0, c)
        e.raw(f"L1#0x{sign_bit:08x}")
        e.at(0, c)
        e.raw("X1#0x00000001")
        e.loop_open(c)
        e.raw("-1")
        e.at(0, cell)
        e.raw(f"a1#0x{mask:08x}")  # 高位原本为零
        e.loop_close(c)
        e.zero(c)

    def gen_store(self, d: dict, const_addr: int | None = None) -> None:
        """已知地址的写入；支持跨字的字节、半字和字。"""
        if const_addr is None:
            raise LowerError("动态写入必须通过访存服务")
        f3 = d["f3"]
        if f3 not in self._STORE_WIDTH:
            raise LowerError(f"非法 store f3={f3}")
        width = self._STORE_WIDTH[f3]
        self._check_static_access(const_addr, width, True)
        e = self.e
        value, part, old = e.T7, e.T8, e.T0
        e.copy(value, e.reg(d["rs2"]))
        done = 0
        while done < width:
            addr = (const_addr + done) & MASK32
            lane = addr & 3
            count = min(4 - lane, width - done)
            cell = self.memory_cells[addr & ~3]
            if count == 4:
                e.write(cell, value)
            else:
                mask = ((1 << (count * 8)) - 1) << (lane * 8)
                e.copy(part, value)
                if done:
                    e.shr(part, done * 8)
                e.at(0, part)
                e.raw(f"A1#0x{(1 << (count * 8)) - 1:08x}")
                if lane:
                    e.shl(part, lane * 8)
                e.copy(old, cell)
                e.at(0, old)
                e.raw(f"A1#0x{(~mask) & MASK32:08x}")
                e.add_to(part, old)  # 掩码保证两部分不重叠
                e.write(cell, part)
            done += count
        e.zero(value)

    def gen_mem_call(self, d: dict, fallthrough: int) -> None:
        """保存访存参数并转到共享服务，完成后恢复到下一块。"""
        e = self.e
        store = d["kind"] == "store"
        widths = self._STORE_WIDTH if store else self._LOAD_WIDTH
        f3 = d["f3"]
        if f3 not in widths:
            raise LowerError(f"非法访存 f3={f3}")
        e.copy(e.MEM_ADDR, e.reg(d["rs1"]))
        e.addi(e.MEM_ADDR, d["imm"])
        if store:
            e.copy(e.MEM_VALUE, e.reg(d["rs2"]))
        else:
            e.zero(e.MEM_VALUE)
            e.setc(e.MEM_RD, d["rd"])
            e.setc(e.MEM_KIND, f3)
        e.setc(e.MEM_COUNT, widths[f3])
        resume = self.block_of(fallthrough)
        e.setc(e.MEM_RETURN, resume if resume is not None else len(self.blocks) + 2)
        e.setc(e.NEXT, len(self.blocks) + int(store))

    def _select_mapped_word(self, store: bool, writable_only: bool = False,
                            check: str | None = None,
                            syscall_data: bool = False) -> None:
        """按 MEM_ADDR 的字地址选择映射；未映射读取为零，写入无效。

        选择树在运行时按地址分支，代码只生成一次。每个叶子仍检查
        完整字地址，避免地址空洞与其他映射发生别名。
        """
        e = self.e
        e.copy(e.INDEX, e.MEM_ADDR)
        e.shr(e.INDEX, 2)
        if not store:
            e.zero(e.MEM_WORD)
        if check == "write":
            masks = self.write_masks
        elif syscall_data:
            masks = self.syscall_read_masks
        else:
            masks = self.read_masks
        if check:
            addresses = sorted(masks)
        elif store or writable_only:
            addresses = sorted(self.memory_cells)
        elif syscall_data:
            addresses = sorted(self.syscall_memory_values)
        else:
            addresses = sorted(self.memory_values)

        def emit_leaf(addr: int, index: int, word: int, flag: int, valid: int) -> None:
            e.eq_const(index, addr >> 2, flag, e.T5)
            e.loop_open(flag)
            e.zero(flag)
            if check:
                mask = masks[addr]
                if mask == MASK32:
                    e.setc(valid, 1)
                else:
                    for lane in range(4):
                        if mask & (0xff << (8 * lane)):
                            e.copy(e.T6, e.MEM_ADDR)
                            e.at(0, e.T6)
                            e.raw(f"A1#3 X1#{lane} L1#1")
                            e.loop_open(e.T6)
                            e.zero(e.T6)
                            e.setc(valid, 1)
                            e.loop_close(e.T6)
            if store:
                cell = self.memory_cells[addr]
                mask = self.write_masks[addr]
                if mask == MASK32:
                    e.write(cell, word)
                else:
                    e.copy(e.MEM_TMP, word)
                    e.at(0, e.MEM_TMP)
                    e.raw(f"A1#0x{mask:08x}")
                    e.at(0, cell)
                    e.raw(f"A1#0x{(~mask) & MASK32:08x}")
                    e.add_to(cell, e.MEM_TMP)
            elif addr in self.read_cells:
                e.copy(word, self.read_cells[addr])
            else:
                e.setc(word, self.rom[addr])
            e.loop_close(flag)

        def emit_tree(lo: int, hi: int, index: int, word: int, flag: int, valid: int) -> None:
            if lo == hi:
                return
            if hi - lo == 1:
                emit_leaf(addresses[lo], index, word, flag, valid)
                return
            mid = (lo + hi) // 2
            pivot = addresses[mid] >> 2
            self._partition(index, pivot, flag,
                            lambda: emit_tree(lo, mid, index, word, flag, valid),
                            lambda: emit_tree(mid, hi, index, word, flag, valid))

        if not self.ram.indexed:
            emit_tree(0, len(addresses), e.INDEX, e.MEM_WORD, e.T4, self.SC_VALID)
            return

        # A single indirect BF fragment handles each contiguous interval.
        ranges = []
        cells = self.memory_cells if store else self.read_cells
        for i, addr in enumerate(addresses):
            cell = cells.get(addr)
            if check or store:
                mask = masks[addr]
                if mask != MASK32:
                    cell = None
            if ranges and cell is not None:
                start, end, base = ranges[-1]
                if (base is not None and i - start < 65536 and cell == base + i - start
                        and addr == addresses[start] + (i - start) * 4):
                    ranges[-1] = (start, i + 1, base)
                    continue
            ranges.append((i, i + 1, cell))

        def emit_ranges(lo: int, hi: int) -> None:
            if lo == hi:
                return
            if hi - lo == 1:
                start, end, base = ranges[lo]
                if end - start == 1:
                    emit_leaf(addresses[start], e.INDEX, e.MEM_WORD, e.T4, self.SC_VALID)
                    return
                e.copy(e.MEM_INDEX, e.INDEX)
                e.addi(e.MEM_INDEX, -(addresses[start] >> 2))
                e.copy(e.T4, e.MEM_INDEX)
                e.raw(f"L1#{end - start}")
                e.loop_open(e.T4)
                e.zero(e.T4)
                if store:
                    e.copy(e.MEM_INDEX + 1, e.MEM_WORD)
                e.at(0, e.MEM_INDEX)
                e.raw(f"{'F' if store else 'f'}1@{base}")
                if not store:
                    e.copy(e.MEM_WORD, e.MEM_INDEX + 1)
                if check:
                    e.setc(self.SC_VALID, 1)
                e.loop_close(e.T4)
                return
            mid = (lo + hi) // 2
            self._partition(e.INDEX, addresses[ranges[mid][0]] >> 2, e.T4,
                            lambda: emit_ranges(lo, mid), lambda: emit_ranges(mid, hi))

        emit_ranges(0, len(ranges))

    def _shift_mem_lanes(self, cells: tuple[int, ...], left: bool) -> None:
        """按地址低两位选择固定的字节移位。"""
        e = self.e
        e.copy(e.T8, e.MEM_ADDR)
        e.at(0, e.T8)
        e.raw("A1#0x00000003")
        for lane in range(1, 4):
            e.eq_const(e.T8, lane, e.T4, e.T5)
            e.loop_open(e.T4)
            e.zero(e.T4)
            for cell in cells:
                (e.shl if left else e.shr)(cell, lane * 8)
            e.loop_close(e.T4)

    def gen_mem_service_guard(self, store: bool) -> None:
        e = self.e
        service = len(self.blocks) + int(store)
        e.eq_const(e.NEXT, service, e.GUARD, e.T5)
        e.loop_open(e.GUARD)
        e.zero(e.GUARD)
        if store:
            self._gen_mem_write_service()
        else:
            self._gen_mem_read_service()
        e.copy(e.NEXT, e.MEM_RETURN)
        e.eq_const(e.MEM_RETURN, len(self.blocks) + 2, e.T4, e.T5)
        e.loop_open(e.T4)
        e.zero(e.T4)
        self.halt()
        e.loop_close(e.T4)
        e.loop_close(e.GUARD)
        e.at(0, e.RUN)

    def _gen_mem_read_service(self) -> None:
        """从高地址向低地址逐字节组装，跨字访问也使用同一条路径。"""
        e = self.e
        e.zero(e.MEM_VALUE)
        if self.ram.indexed:
            e.zero(e.MEM_MASK)
            e.eq_const(e.MEM_COUNT, 4, e.T7, e.T5)
            e.loop_open(e.T7)
            e.zero(e.T7)
            e.copy(e.T4, e.MEM_ADDR)
            e.raw("A1#3 L1#1")
            e.loop_open(e.T4)
            e.zero(e.T4)
            e.setc(e.MEM_MASK, 1)
            e.loop_close(e.T4)
            e.loop_close(e.T7)
            e.eq_const(e.MEM_MASK, 0, e.T7, e.T5)
            e.loop_open(e.T7)
            e.zero(e.T7)
        e.copy(e.T8, e.MEM_COUNT)
        e.addi(e.T8, -1)
        e.add_to(e.MEM_ADDR, e.T8)
        if self.ram.indexed:
            e.loop_close(e.T7)
        e.loop_open(e.MEM_COUNT)
        self._select_mapped_word(False)
        if self.ram.indexed:
            e.loop_open(e.MEM_MASK)
            e.zero(e.MEM_MASK)
            e.copy(e.MEM_VALUE, e.MEM_WORD)
            e.setc(e.MEM_COUNT, 1)
            e.setc(e.T7, 1)
            e.loop_close(e.MEM_MASK)
            e.at(0, e.T7)
            e.raw("X1#1")
            e.loop_open(e.T7)
            e.zero(e.T7)
        self._shift_mem_lanes((e.MEM_WORD,), False)
        e.at(0, e.MEM_WORD)
        e.raw("A1#0x000000ff")
        e.shl(e.MEM_VALUE, 8)
        e.add_to(e.MEM_VALUE, e.MEM_WORD)
        e.addi(e.MEM_ADDR, -1)
        if self.ram.indexed:
            e.loop_close(e.T7)
        e.addi(e.MEM_COUNT, -1)
        e.loop_close(e.MEM_COUNT)
        for kind, bit, mask in ((0, 0x80, 0xffffff00), (1, 0x8000, 0xffff0000)):
            e.eq_const(e.MEM_KIND, kind, e.T4, e.T5)
            e.loop_open(e.T4)
            e.zero(e.T4)
            self._sign_extend(e.MEM_VALUE, bit, mask)
            e.loop_close(e.T4)
        # x0 不写入；目的寄存器由调用点提供。
        for rd in range(1, 32):
            e.eq_const(e.MEM_RD, rd, e.T4, e.T5)
            e.loop_open(e.T4)
            e.zero(e.T4)
            e.copy(e.reg(rd), e.MEM_VALUE)
            e.loop_close(e.T4)

    def _gen_mem_write_service(self) -> None:
        """从低地址向高地址写入低字节，保留每个字的其余位。"""
        e = self.e
        e.loop_open(e.MEM_COUNT)
        self._select_mapped_word(False, writable_only=True)
        e.copy(e.MEM_BYTE, e.MEM_VALUE)
        e.at(0, e.MEM_BYTE)
        e.raw("A1#0x000000ff")
        e.setc(e.MEM_MASK, 0xff)
        self._shift_mem_lanes((e.MEM_BYTE, e.MEM_MASK), True)
        e.not_(e.MEM_MASK)
        e.and_to(e.MEM_WORD, e.MEM_MASK)
        e.add_to(e.MEM_WORD, e.MEM_BYTE)
        self._select_mapped_word(True)
        e.shr(e.MEM_VALUE, 8)
        e.addi(e.MEM_ADDR, 1)
        e.addi(e.MEM_COUNT, -1)
        e.loop_close(e.MEM_COUNT)

    # ---------------- 分支 ----------------
    def gen_branch(self, d: dict, addr: int) -> None:
        """条件分支：满足则 NEXT = 目标块，否则 NEXT = 顺序块。

        ## 关键：比较结果必须写到「已定位好磁头」的单元
        stage1 的 `s`/`t` 和 `L`/`X` 都是**对当前磁头所指单元**操作，
        所以每次使用前必须显式 `at()` 定位，不能依赖上一条指令留下的位置。
        """
        e = self.e
        f3, rs1, rs2, imm = d["f3"], d["rs1"], d["rs2"], d["imm"]
        taken = addr + imm
        fall = addr + 4
        self.set_next(fall)                     # 默认直落
        cond = e.T1
        if f3 in (0, 1):                        # BEQ / BNE
            # T0 = x[rs1] - x[rs2]（注意 copy 之后磁头在 T0，但要显式确认）
            e.copy(e.T0, e.reg(rs1))
            e.at(0, e.T0)                       # ⚠ 必须显式定位
            e.raw(f"r1@{e.reg(rs2)}")
            # cond = (T0 == 0)
            e.at(0, cond)                       # ⚠ 必须显式定位到 cond
            e.raw(f"c1@{e.T0}")
            e.at(0, cond)                       # ⚠ 再次定位到 cond 再判
            e.raw("L1#0x00000001")
            if f3 == 1:                         # BNE：取反
                e.at(0, cond)
                e.raw("X1#0x00000001")
        elif f3 in (4, 5, 6, 7):                # BLT / BGE / BLTU / BGEU
            signed = f3 in (4, 5)
            self.cmp_reg_into(cond, rs1, rs2, signed=signed)
            if f3 in (5, 7):                    # BGE / BGEU：取反
                self.invert_flag(cond)
        else:
            raise LowerError(f"0x{addr:08x}: 条件分支 f3={f3} 尚未实现")
        e.loop_open(cond)
        e.raw("-1")
        self.set_next(taken)
        e.loop_close(cond)

    def cmp_reg_into(self, dst: int, rs1: int, rs2: int, signed: bool) -> None:
        """dst = (x[rs1] < x[rs2]) ? 1 : 0（运行时 32 位）。

        stage1 的 `s` / `t` 指令语义是 `C = (C < O) ? 1 : 0`，其中 O 由
        `@k` 绝对下标给出，且 **O 保持**。所以：
            把 rs1 复制到 dst，再把磁头定位到 dst，执行 `s@rs2`
        ⚠ 必须显式 `at(dst)`：`copy()` 内部会移动磁头，不重新定位就会
        在错误的 cell 上执行比较（实测比较结果写到了 cell 0）。
        """
        e = self.e
        e.copy(dst, e.reg(rs1))
        e.at(0, dst)
        e.raw(("s" if signed else "t") + f"1@{e.reg(rs2)}")

    def invert_flag(self, cell: int) -> None:
        """cell = 1 - cell（仅用于 0/1 值）。"""
        self.e.at(0, cell)
        self.e.raw("X1#0x00000001")

    # ---------------- SYSTEM ----------------
    def gen_system(self, d: dict) -> None:
        """ecall：a7 选择服务（1=exit，2=输出字节 a0，3=输入字节到 a0）。"""
        e = self.e
        word = d["word"]
        if word & 0x7F == OP_SYSTEM and (word >> 20) & 0xFFF == 0:
            # ecall：按 a7 分派
            for svc, body in ((1, self.svc_exit), (2, self.svc_putc),
                              (3, self.svc_getc)):
                e.copy(e.T0, e.reg(17))
                e.at(0, e.T0); e.raw(f"X1#0x{svc:08x}")
                e.is_zero(e.T1, e.T0)
                e.loop_open(e.T1)
                e.raw("-1")
                body()
                e.loop_close(e.T1)
        elif (word >> 20) & 0xFFF == 0x001:       # ebreak
            self.svc_exit()
        else:
            raise LowerError(f"未实现的 SYSTEM 指令 0x{word:08x}")

    def svc_exit(self) -> None:
        e = self.e
        e.copy(e.EXIT, e.reg(10))
        e.at(0, e.RUN); e.raw("z1")     # RUN = 0 → 外层循环退出

    def svc_putc(self) -> None:
        e = self.e
        self.e.at(0, self.e.reg(10))
        self.e.raw(".1")

    def svc_getc(self) -> None:
        e = self.e
        e.at(0, e.reg(10))
        e.raw(",1")

    def gen_slt_var(self, d: dict, signed: bool) -> None:
        self.cmp_reg_into(self.e.T0, d['rs1'], d['rs2'], signed)
        self.set_reg(d['rd'], self.e.T0)

    def gen_shift_var(self, d: dict, left: bool, arith: bool) -> None:
        # Save the count before writing rd, which may also be rs2.
        e = self.e
        n = e.T6
        e.copy(n, e.reg(d['rs2']))
        e.raw('A1#0x0000001f')
        self.set_reg(d['rd'], e.reg(d['rs1']))
        e.loop_open(n)
        e.raw('-1')
        shift = e.shl if left else e.sar if arith else e.shr
        shift(e.reg(d['rd']), 1)
        e.loop_close(n)


class LowerError(Exception):
    pass
