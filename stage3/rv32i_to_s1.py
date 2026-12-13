#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage3/rv32i_to_s1.py —— 把 RV32I 平坦镜像编译成 stage1 程序。

## 输入
`tools/rvasm.py` 产出的平坦二进制镜像（RV32I 机器码，小端）+ 符号表 JSON。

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
    tape1 cell 53..56     退出码
    tape2 cell k          RAM[4k .. 4k+3]（一个字，小端字节序）

## 控制流

RV32I 是任意 CFG，而 stage1 只有循环、没有 goto。做法：

1. 按**跳转目标**把镜像切成基本块。
2. 每个块编成一段 stage1 代码，以「块号 == 本块」为守卫：
        _dispatch_flag = (next_block == k)
        _dispatch_flag[ ... 执行本块体 ... ]
   其中 `_dispatch_flag` 是一个**每块独立**的临时单元，避免嵌套冲突。
3. 最外层是一个永不退出的 `RUN` 循环，体内按块号顺序生成各块；每个块执行完
   把 `next_block` 设成它的后继，于是下一轮外层循环进入正确的块。
   `halt`（ecall 退出）会把 `RUN` 清零。

这个「大循环 + 每块守卫」的结构是标准的 CFG → 结构化转换，代价是每块一次
守卫比较（O(1)），而不是 O(块数) 的分派。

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

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "tools"))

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
    """把 RAM 建模成**一组静态 stage1 单元**（每个字一个单元）。

    ## 为什么这样可行
    stage1 没有运行时指针。但 RV32I 程序访问的地址集合是**编译期可枚举**的
    （栈帧偏移、全局变量、常量表），所以可以把每个用到的字都分配一个固定
    stage1 单元，然后：
        读: 对每个候选单元做 `if (index == k) dst = RAM[k]`
        写: 对每个候选单元做 `if (index == k) RAM[k] = val`
    代价 O(候选数)，候选数是编译期常量。

    ## 地址 -> 槽
    字节地址 a 的字槽下标 = (a - base) >> 2。
    """

    def __init__(self, base_cell: int, nwords: int):
        self.base_cell = base_cell
        self.nwords = nwords

    def cell(self, word_index: int) -> int:
        return self.base_cell + word_index

# =========================================================================== #
# stage1 代码发射器
# =========================================================================== #
class Emit:
    """生成 stage1 文本，精确跟踪三条磁带的指针位置。

    stage1 的 `>N`/`<N` 是相对移动，但**指针位置在编译期已知**（循环必须平衡），
    所以这里维护 `pos[3]`，`at(tape, cell)` 生成最少的相对移动。

    所有指令都设计成**结束时指针位置确定**，因此跟踪永远精确。
    """

    def __init__(self):
        self.lines: list[str] = []
        self.pos = [0, 0, 0]
        self.n = 0

    # ---------- 基础 ----------
    def at(self, tape: int, cell: int) -> None:
        """把磁带 tape 的指针移到 cell。"""
        assert cell >= 0
        d = cell - self.pos[tape]
        t = tape + 1
        if d > 0:
            self.lines.append(f">{t}" * d)
        elif d < 0:
            self.lines.append(f"<{t}" * (-d))
        self.pos[tape] = cell

    def raw(self, s: str) -> None:
        self.lines.append(s)

    def unique(self, p: str) -> str:
        self.n += 1
        return f"{p}{self.n}"

    def code(self) -> str:
        return "\n".join(x for x in self.lines if x)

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
    T4 = 80
    T5 = 84
    T6 = 88
    T7 = 92
    T8 = 96
    DVAL = 68          # set_next_dynamic 的待比较目标地址
    MATCHED = 72       # set_next_dynamic 的匹配标志
    MATCHFLAG = 100    # set_next_dynamic 专用匹配格（不复用 GUARD）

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
class RV32Compiler:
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

    #: 模拟 RAM 的起始字节地址（栈/全局都落在这之后）
    RAM_BASE = 0x10000
    #: 模拟 RAM 的字数（每个字一个 stage1 单元）。栈从顶部向下增长，
    #: gcc 的栈帧常用 `sw ra,60(sp)` 这类正偏移，所以需要足够空间。
    RAM_WORDS = 64
    #: RAM 槽在 stage1 tape1 上的起始 cell（紧跟标量单元区之后）
    RAM_CELL_BASE = 104

    def __init__(self, prog_image: bytes, symbols: dict, entry: int,
                 base: int = 0, max_steps_note: str = ""):
        self.image = prog_image
        self.symbols = symbols
        self.base = base
        self.entry = entry
        self.words: dict[int, int] = {}
        for off in range(0, len(prog_image) - 3, 4):
            (w,) = struct.unpack_from("<I", prog_image, off)
            self.words[base + off] = w
        self.e = Emit()
        self.block_ids: dict[int, int] = {}
        self.blocks: list[tuple[int, list[int]]] = []   # (起始地址, 指令地址列表)
        self.warnings: list[str] = []
        # RAM 模型：从 cell 1000 开始，每个字占一个 stage1 单元
        self.ram_base = self.RAM_BASE
        self.ram = FlatRAM(self.RAM_CELL_BASE, self.RAM_WORDS)
        # 栈指针初始值：RAM **顶部**（栈向下增长，但 gcc 的帧内偏移是正的
        # `xx(sp)`，所以 sp 应指向一块"向下留出空间"的顶部位置）。
        # 留出 128 字节给最外层帧：sp = base + 4*N - 128
        self.sp_init = self.RAM_BASE + 4 * self.RAM_WORDS - 64

    # ---------------- 基本块划分 ----------------
    def build_blocks(self) -> None:
        """按跳转目标切分基本块。"""
        addrs = sorted(self.words)
        leaders: set[int] = set()
        if addrs:
            leaders.add(addrs[0])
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
        self.build_blocks()
        self.scan_sp_consts()          # 先做 sp 常量传播（load/store 快路径依赖它）
        e = self.e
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
        e.setc(e.RUN, 1)
        e.setc(e.NEXT, self.block_of(self.entry) or 0)
        # 外层分发循环：RUN 被 halt 清零后自然退出
        e.loop_open(e.RUN)
        for i, (start, _) in enumerate(self.blocks):
            self.gen_block_guard(i)
        e.loop_close(e.RUN)
        return e.code()

    def gen_block_guard(self, bid: int) -> None:
        """生成「若 NEXT == bid 则执行块 bid」的守卫代码。

        ## 做法（避开三个坑）
        1. `T0` 只存 `NEXT ^ bid`，**不复用**为判定结果。
        2. 判定结果写进独立单元 `GUARD`（cell 60）。
        3. 用 `s`（有符号比较）判 `T0 < 1` 得 `T0 == 0`；**不能**用 `X1#0`
           （`bid==0` 时 XOR 0 是空操作，看起来没问题，但把「判定结果」
           和「待判定值」混在同一格就会出错）。
        """
        e = self.e
        # T0 = NEXT ^ bid
        e.copy(e.T0, e.NEXT)
        if bid:
            e.at(0, e.T0)
            e.raw(f"X1#0x{bid:08x}")
        # GUARD = 1 当且仅当 T0 == 0
        e.copy(e.GUARD, e.T0)
        e.at(0, e.GUARD)
        e.raw("L1#0x00000001")        # GUARD = (GUARD < 1) 即 == 0
        e.loop_open(e.GUARD)
        e.raw("-1")                   # 清零（循环体只跑一次）
        self.gen_block_body(bid)
        e.loop_close(e.GUARD)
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
            d = decode(self.words[a])
            if d["kind"] in ("load", "store"):
                ca = self.mem_addr_const(bid, idx)
                if ca is not None:
                    if d["kind"] == "load":
                        self.gen_load(d, const_addr=ca)
                    else:
                        self.gen_store(d, const_addr=ca)
                    continue
            self.gen_ins(a, self.words[a])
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
        """在每条指令处算出 sp 的编译期常量值。

        ## 为什么可行
        RV32I 程序里对 sp 的修改只有 `addi sp,sp,-K` / `addi sp,sp,+K`
        这两类（gcc 建帧/拆帧）。本项目不模拟真实函数返回（`ret` 通过
        NEXT 分派回到调用点后的下一条指令），所以 sp 在**每条指令处**
        都是确定的常量，可以逐块做数据流传播。

        ## 做法
        对每个块，从"入口 sp 未知"开始扫描；遇到 `addi sp,sp,imm` 就更新
        已知值；遇到 `jal/jalr`（可能改变控制流）就停止传播——
        此时后续指令的 sp 需要从**调用约定**重新推。

        简化（覆盖本项目所有实际程序）：假设各块入口的 sp 值由
        块内第一条 `addi sp,sp,-K` 决定，并用一个"块入口 sp"表记录
        从入口块开始的传播结果。若某块入口值推不出来，就把该块的
        mem 访问退化为展开式（保守但正确）。
        """
        self.blk_ent_sp: dict[int, int | None] = {}
        for i, (st, addrs) in enumerate(self.blocks):
            self.blk_ent_sp[i] = None
        # 入口块：sp = sp_init
        if self.block_of(self.entry) is not None:
            self.blk_ent_sp[self.block_of(self.entry)] = self.sp_init
        # 迭代到不动点
        for _ in range(len(self.blocks) * 4 + 8):
            changed = False
            for i, (st, addrs) in enumerate(self.blocks):
                sp = self.blk_ent_sp[i]
                if sp is None:
                    continue
                # 传播到后继
                for nxt_sp, tgt_blk in self._block_succ_sp(addrs, sp):
                    if self.blk_ent_sp.get(tgt_blk) is None:
                        self.blk_ent_sp[tgt_blk] = nxt_sp
                        changed = True
            if not changed:
                break

    def _block_succ_sp(self, addrs: list[int], sp: int):
        """块内扫描 sp，返回 [(后继块入口 sp, 后继块号)]。"""
        cur = sp
        for a in addrs:
            d = decode(self.words[a])
            k = d["kind"]
            if k == "imm" and d["f3"] == 0 and d["rd"] == 2 and d["rs1"] == 2:
                cur = (cur + d["imm"]) & MASK32
                continue
            if k == "jal":
                b = self.block_of(a + d["imm"])
                if b is not None:
                    yield cur, b
                return
            if k == "jalr":
                # jalr 的目标可能是 auipc+jalr 组合（gcc 的 call 序列），
                # 若上一条是 auipc 且 imm 已知，可静态求出目标块。
                tgt = self._static_jalr_target(addrs, addrs.index(a) if a in addrs else 0)
                if tgt is not None:
                    b = self.block_of(tgt)
                    if b is not None:
                        yield cur, b
                return                      # 其余情况停止传播
            if k == "branch":
                b = self.block_of(a + d["imm"])
                if b is not None:
                    yield cur, b
                b2 = self.block_of(a + 4)
                if b2 is not None:
                    yield cur, b2
                return
        # 直落
        b = self.block_of(addrs[-1] + 4)
        if b is not None:
            yield cur, b

    def _static_jalr_target(self, addrs: list[int], idx: int) -> int | None:
        """若 idx 处的 jalr 目标可由前一条 auipc 静态确定，返回目标地址。"""
        if idx <= 0 or idx >= len(addrs):
            return None
        d = decode(self.words[addrs[idx]])
        if d["kind"] != "jalr" or d["rs1"] != d["rd"] and d["rd"] != 0:
            pass
        prev = decode(self.words[addrs[idx - 1]])
        if prev["kind"] == "auipc" and prev["rd"] == d["rs1"]:
            # x[rs1] = addr(auipc) + prev.imm ; target = that + d.imm
            base = addrs[idx - 1] + prev["imm"]
            return (base + d["imm"]) & MASK32
        return None

    def mem_addr_const(self, bid: int, idx_in_block: int) -> int | None:
        """块 bid 内第 idx_in_block 条指令处的绝对字节地址（若 sp 已知）。"""
        sp = self.blk_ent_sp.get(bid)
        if sp is None:
            return None
        addrs = self.blocks[bid][1]
        for j in range(idx_in_block):
            d = decode(self.words[addrs[j]])
            if d["kind"] == "imm" and d["f3"] == 0 and d["rd"] == 2 \
                    and d["rs1"] == 2:
                sp = (sp + d["imm"]) & MASK32
        d = decode(self.words[addrs[idx_in_block]])
        if d["kind"] not in ("load", "store"):
            return None
        base_reg = d["rs1"]
        if base_reg == 2:
            base = sp
        elif base_reg == 8:
            # s0 在 gcc 的帧指针模式下等于 sp + 帧大小（`addi s0,sp,K`）。
            # 这里在块内追踪 `addi s0,sp,K` 的 K。
            base = self._blk_reg_offset(addrs, idx_in_block, sp, 8)
            if base is None:
                return None
        else:
            return None
        return (base + d["imm"]) & MASK32

    def _blk_reg_offset(self, addrs: list[int], idx: int, sp: int,
                        reg: int) -> int | None:
        """块内追踪 `addi x[reg], sp, K`，返回该寄存器在 idx 处的常量值。

        只在「寄存器由 sp 加常量定义」时成立；若被其它方式写过就返回 None
        （保守退化到展开式间接寻址，保证正确性）。
        """
        val: int | None = None
        for j in range(idx):
            d = decode(self.words[addrs[j]])
            if d["kind"] != "imm":
                continue
            if d["rd"] == reg and d["rs1"] == 2 and d["f3"] == 0:
                val = (sp + d["imm"]) & MASK32
            elif d["rd"] == reg:
                val = None                    # 被其它指令写过：作废
        return val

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
        """结束程序：把 RUN 清零，让最外层分发循环退出。

        `z1` 会先 `at(RUN)` 再清零，之后**不留任何移动指令**，
        保证清零作用在 RUN 本身上。
        """
        self.e.at(0, self.e.RUN)
        self.e.raw("z1")

    def set_next(self, target_addr: int) -> None:
        """NEXT = 目标地址所属块号。"""
        bid = self.block_of(target_addr)
        if bid is None:
            raise LowerError(f"跳转目标 0x{target_addr:08x} 不在镜像内")
        self.e.setc(self.e.NEXT, bid)

    def set_next_dynamic(self, cell: int) -> None:
        """NEXT = 由运行时地址换算块号；未匹配任何块 = 结束程序。

        ## 为什么不能用「目标是 0 就 halt」
        本项目里 `--entry main` 时，`fib` 恰好被链接在地址 0x0（它排在最前）。
        gcc 的 `tail fib` 生成 `auipc x6,0 ; jalr x0,-60(x6)`，**目标就是 0x0**。
        如果把 0 当 halt，`main` 就永远跳不到 `fib` —— 实测程序在块 5 死循环。

        正确做法：**所有块（含起始地址 0）都参与匹配**。程序结束靠
        「没匹配到任何块」来判定，而不是靠地址值。
        """
        e = self.e
        e.copy(e.DVAL, cell)                 # DVAL = 目标地址
        e.at(0, e.MATCHED)
        e.raw("z1")                         # MATCHED = 0
        for i, (start, _) in enumerate(self.blocks):
            e.copy(e.T1, e.DVAL)
            if start:
                e.at(0, e.T1)
                e.raw(f"X1#0x{start & MASK32:08x}")
            e.copy(e.MATCHFLAG, e.T1)
            e.at(0, e.MATCHFLAG)
            e.raw("L1#0x00000001")                # GUARD = (T1 == 0)
            e.loop_open(e.MATCHFLAG)
            e.raw("-1")
            e.setc(e.NEXT, i)
            e.setc(e.MATCHED, 1)
            e.loop_close(e.MATCHFLAG)
        # MATCHED == 0 ⇒ 未匹配 ⇒ 结束（这才是「跳到了代码段外」）
        e.copy(e.MATCHFLAG, e.MATCHED)
        e.at(0, e.MATCHFLAG)
        e.raw("L1#0x00000001")
        e.loop_open(e.MATCHFLAG)
        e.raw("-1")
        self.halt()
        e.loop_close(e.MATCHFLAG)

    # ---------------- OP-IMM ----------------
    def gen_op_imm(self, d: dict, addr: int) -> None:
        e = self.e
        rd, rs1, imm, f3, f7 = d["rd"], d["rs1"], d["imm"], d["f3"], d["f7"]
        if f3 == 0:                                   # ADDI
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
        if f3 == 0 and f7 == 0x20:                    # SUB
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
            if f7 == 1:
                self.gen_mul(d)                       # M 扩展：MUL
                return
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
        elif f3 == 1:                                 # SLL / MUL(f7=1)
            if f7 == 1:
                self.gen_mul(d)
            else:
                self.gen_shift_var(d, left=True, arith=False)
        elif f3 == 5:
            self.gen_shift_var(d, left=False, arith=bool(f7 & 0x20))
        else:
            raise LowerError(f"0x{addr:08x}: 未实现的 OP f3={f3}")

    # ---------------- LOAD / STORE ----------------
    def _addr_parts(self, rs1: int, imm: int) -> tuple[int, int]:
        """把 (rs1 + imm) 字节地址分解成 (字下标, 字节偏移)，存进 T1 / T2。"""
        e = self.e
        e.copy(e.T0, e.reg(rs1))
        e.addi(e.T0, imm)                 # T0 = 字节地址
        e.copy(e.T1, e.T0)
        if self.ram_base:
            e.addi(e.T1, -self.ram_base)
        e.shr(e.T1, 2)                    # T1 = 字下标
        e.copy(e.T2, e.T0)
        e.at(0, e.T2)
        e.raw("A1#0x00000003")            # T2 = 字节偏移 0..3
        return e.T1, e.T2

    def _select_word(self, dst: int, wi: int, nwords: int) -> None:
        """dst = RAM[wi]（展开式：对每个槽做 if (wi==k) dst = RAM[k]）。"""
        e = self.e
        e.zero(dst)
        for k in range(nwords):
            cond, scr = e.T4, e.T5
            e.eq_const(wi, k, cond, scr)
            e.if_assign(dst, self.ram.cell(k), cond, scr)

    def _var_shift_right(self, cell: int, amount: int) -> None:
        """cell >>= amount（amount 是运行时值，展开成循环）。"""
        e = self.e
        e.copy(e.T6, amount)
        e.loop_open(e.T6)
        e.raw("-1")
        e.shr(cell, 1)
        e.loop_close(e.T6)
        e.zero(e.T6)

    def _var_shift_left(self, cell: int, amount: int) -> None:
        e = self.e
        e.copy(e.T6, amount)
        e.loop_open(e.T6)
        e.raw("-1")
        e.shl(cell, 1)
        e.loop_close(e.T6)
        e.zero(e.T6)

    def _byte_off_x8(self, dst: int, byteoff: int) -> None:
        """dst = byteoff * 8（展开式：对每个偏移做 if (byteoff==s) dst = 8s）。"""
        e = self.e
        e.zero(dst)
        for s in range(1, 4):
            cond, scr = e.T4, e.T5
            e.eq_const(byteoff, s, cond, scr)
            e.if_assign_const(dst, 8 * s, cond, scr)

    def gen_load(self, d: dict, const_addr: int | None = None) -> None:
        """加载：lw / lh / lhu / lb / lbu。

        ## 两条路径
        1. **常量地址**（`const_addr` 非空）：地址在编译期已知，直接读对应
           RAM 槽，O(1)。这是常见情形 —— gcc 对 `sp` 的每次修改都是常量
           偏移，所以栈访问的绝对地址可静态求出。
        2. **运行时地址**：展开式间接寻址，对每个槽做相等比较，O(槽数)。
        """
        e = self.e
        rd, rs1, imm, f3 = d["rd"], d["rs1"], d["imm"], d["f3"]
        res = e.T7
        if const_addr is not None:
            wi = (const_addr - self.ram_base) >> 2
            off = const_addr & 3
            if 0 <= wi < self.ram.nwords:
                e.copy(res, self.ram.cell(wi))
            else:
                e.zero(res)
        else:
            wi = e.T1
            off = e.T2
            self._addr_parts(rs1, imm)
            self._select_word(res, wi, self.ram.nwords)
        if f3 != 2:
            # 子字：右移 8*off 位
            if const_addr is not None:
                if off:
                    e.at(0, res)
                    e.raw(f"H1#0x{8*off:08x}")
            else:
                sh = e.T8
                self._byte_off_x8(sh, off)
                self._var_shift_right(res, sh)
            if f3 in (0, 4):                   # LB / LBU
                e.at(0, res)
                e.raw("A1#0x000000ff")
                if f3 == 0:
                    self._sign_extend(res, 0x80, 0xFFFFFF00)
            else:                               # LH / LHU
                e.at(0, res)
                e.raw("A1#0x0000ffff")
                if f3 == 1:
                    self._sign_extend(res, 0x8000, 0xFFFF0000)
        if rd:
            e.copy(e.reg(rd), res)
        e.zero(res)

    def _sign_extend(self, cell: int, sign_bit: int, mask: int) -> None:
        """若 cell 的 sign_bit 位置位，则把高位全置 1（有符号扩展）。"""
        e = self.e
        c = e.T4
        e.copy(c, cell)
        e.at(0, c)
        e.raw(f"L1#0x{sign_bit:08x}")     # c = (cell < sign_bit)
        e.at(0, c)
        e.raw("X1#0x00000001")            # c = 1 - (cell < sign_bit) = 负数?
        e.loop_open(c)
        e.raw("-1")
        e.at(0, cell)
        e.raw(f"O1#0x{mask:08x}")
        e.loop_close(c)
        e.zero(c)

    def gen_store(self, d: dict, const_addr: int | None = None) -> None:
        """存储：sw / sh / sb。常量地址直接写槽，否则展开式间接写。"""
        e = self.e
        rs1, rs2, imm, f3 = d["rs1"], d["rs2"], d["imm"], d["f3"]
        val = e.T7
        e.copy(val, e.reg(rs2))
        if f3 != 2:
            if const_addr is not None:
                off = const_addr & 3
                if off:
                    e.at(0, val)
                    e.raw(f"G1#0x{8*off:08x}")
            else:
                sh = e.T8
                self._byte_off_x8(sh, e.T2)
                self._var_shift_left(val, sh)
        if const_addr is not None:
            wi = (const_addr - self.ram_base) >> 2
            if 0 <= wi < self.ram.nwords:
                e.copy(self.ram.cell(wi), val)
        else:
            wi = e.T1
            self._addr_parts(rs1, imm)
            for k in range(self.ram.nwords):
                cond, scr = e.T4, e.T5
                e.eq_const(wi, k, cond, scr)
                e.if_assign(self.ram.cell(k), val, cond, scr)
        e.zero(val)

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


class LowerError(Exception):
    pass
    def gen_slt_var(self, d: dict, signed: bool) -> None:
        """SLT / SLTU：rd = (rs1 < rs2) ? 1 : 0（两个运行时值）。

        有符号比较用补码技巧：翻转两个操作数的最高位后，补码序与无符号序一致。
        """
        e = self.e
        rd, rs1, rs2 = d["rd"], d["rs1"], d["rs2"]
        if rd == 0:
            return
        e.copy(e.T0, e.reg(rs1))
        e.copy(e.T1, e.reg(rs2))
        if signed:
            e.at(0, e.T0); e.raw("X1#0x80000000")
            e.at(0, e.T1); e.raw("X1#0x80000000")
        # 结果需要一个独立单元，避免与 T0/T1 冲突
        res = 60
        e.at(0, res)
        e.raw("L1#0x00000001") if False else None
        # 用 stage1 的 w_lt_var：需要 10 个临时格；这里用 tape1 cell 128..137
        # 但 stage1 的 & 等运算按 P+1 邻接/绝对下标工作，宏展开由 s1_to_bf 负责。
        # 直接用 stage1 的 `L` 指令只支持常量比较，所以这里生成等价的
        # 「用减法判借位」序列 —— 见 s1_to_bf 的 `@` 形态 `r`。
        # 简化：调用约定的 `s` 指令 = 有符号比较（SPEC §3.1），语义正是我们要的。
        e.at(0, e.T0)
        e.raw("s1" if signed else "t1")      # C = (C < O) ? 1 : 0，O 在 P+1
        e.at(0, e.reg(rd))
        e.raw("c1@%d" % e.T0)

    def gen_shift_var(self, d: dict, left: bool, arith: bool) -> None:
        """SLL / SRL / SRA（移位量在寄存器里）。

        RV32I 只取移位量的低 5 位（0..31）。展开成一个循环：
            n = rs2 & 31
            循环 n 次：每次左/右移 1 位
        stage1 只有常量移位指令，所以用循环包住一次「移 1 位」。
        """
        e = self.e
        rd, rs1, rs2 = d["rd"], d["rs1"], d["rs2"]
        if rd == 0:
            return
        n = 60          # 循环计数
        self.e.copy(self.e.reg(rd), self.e.reg(rs1))
        e.copy(n, e.reg(rs2))
        e.at(0, n); e.raw("A1#0x0000001f")       # n &= 31
        e.loop_open(n)
        e.raw("-1")
        if left:
            e.shl(e.reg(rd), 1)
        elif arith:
            e.sar(e.reg(rd), 1)
        else:
            e.shr(e.reg(rd), 1)
        e.loop_close(n)
        e.zero(n)
    def cmp_reg_into(self, dst: int, rs1: int, rs2: int, signed: bool) -> None:
        """dst = (x[rs1] < x[rs2]) ? 1 : 0（运行时，32 位）。

        用 stage1 的双操作数比较指令（`s` 有符号 / `t` 无符号）：
        它把「当前单元」与「P+1 处的操作数单元」比较，结果写回当前单元。
        所以先把 rs1 复制到 dst，再把指针移到 dst+1 放 rs2 的副本。
        这里改用更直接的绝对下标形态：`c1@dst` 后接 `s1@rs2cell`。
        """
        e = self.e
        self.e.at(0, dst)
        e.raw(f"c1@{e.reg(rs1)}")           # dst = rs1
        e.at(0, dst)
        e.raw(("s1" if signed else "t1") + f"@{e.reg(rs2)}")

    def invert_flag(self, cell: int) -> None:
        """cell = 1 - cell（仅对 0/1 值）。"""
        e = self.e
        e.at(0, cell)
        e.raw("X1#0x00000001")

    def gen_mul(self, d: dict) -> None:
        """M 扩展 MUL：rd = (rs1 * rs2) 低 32 位。

        stage1 的 `*` 双操作数指令语义是 `C = (C * O) mod 2^32`，
        配合 `@` 绝对下标即可直接表达，无需在 stage3 展开。
        """
        e = self.e
        rd, rs1, rs2 = d["rd"], d["rs1"], d["rs2"]
        if rd == 0:
            return
        e.copy(e.reg(rd), e.reg(rs1))
        e.at(0, e.reg(rd))
        e.raw(f"*1@{e.reg(rs2)}")
