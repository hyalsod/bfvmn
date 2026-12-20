#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage1/s1_to_bf.py —— 把 stage1（三磁带 32 位 BF）翻译成标准 Brainfuck（stage0）。

## 核心洞察：stage1 的指针是**编译期常量**

stage1 可用 `>N`/`<N` 移一格，或 `>N#k`/`<N#k` 移 k 格；`[N`/`]N` 必须配对、循环进出时指针相同。
因此**每条 stage1 指令执行时，三条磁带的指针 P1/P2/P3 都是编译期可算出的常量**。
于是整份翻译是**纯静态**的：每条指令作用在哪个单元的哪个字节，编译期完全已知。
`>N` / `<N` 只是编译期记账，**不生成任何 BF 代码**。

## 表示：4 × 8bit 字节通道

每个 32 位 cell 存成 4 个 BF cell（小端），每格一个字节。理由见
`../REPRESENTATION.md`：BF 的 cell 本身就是 8 位，当字节用才省。

## 已实现 / 未实现的指令

已实现（都有差分测试）：
    `+N -N >N <N [N ]N .N ,N zN`        基础
    `kN#v aN#v qN#v bN#v rN#v`          置常量 / 加常量 / 减常量
    `AN#v ON#v XN#v`                    与/或/异或常量
    `~N`                                取反
    `LN#v JN#v GN#v HN#v IN#v`          与常量比较、移位
    `q r & | ^ * u d e s t c w`         邻接或绝对下标，另有邻接交换 x
    `uN#v dN#v eN#v DN#v EN#v`          无符号高位乘法、除法和取余

未实现（显式报错，不会静默生成错码）：
    `M`（立即数乘法）、
    `pN=j PN=j`（字节通道指令）、`g h i n`（一元操作）

未实现的原因是**工作量**而非不可能：这些都需要在字节通道下逐位展开，
本实现优先保证「已实现部分绝对正确 + 与位置无关」。
"""

from __future__ import annotations

import sys
from collections import OrderedDict
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from bytebf import ByteBF, bytes_of, scratch, NBYTES, SCRATCH_N, SLOT, WALK  # noqa: E402
from wordops import WordOpsMixin                       # noqa: E402
from runtimeops import RuntimeOpsMixin                 # noqa: E402
from ref_s1 import Ins, S1Error, parse, MASK32        # noqa: E402


class LowerError(Exception):
    pass


class Gen(WordOpsMixin, RuntimeOpsMixin, ByteBF):
    """带通用 32 位运算（运行时操作数）的 BF 生成器。"""


# 槽内 scratch 分配（bytebf 提供 36 格：S[0..35]）
#
# ⚠ 约束：`w_add_const` 需要连续 10 格（T[0..9]）；`byte_bitop` 需要 26 格；
# `w_*` 系列宏内部会清空传给它的每个格。所以：
#   - 立即数加法用 S[0..9]
#   - 通用运算用 S[2..27]（26 格）
#   - 循环标志固定在 S[29]，每次使用前重新计算
#   - 乘法/比较用 S[0..31] 作临时区，S[32..35] 存放结果
T_ADD = list(range(10))          # S[0..9]  → w_add_const（需连续 10 格）
T_GEN = list(range(2, 28))       # S[2..27] → byte_bitop / w_bitop（26 格）
T_OUT = 28                       # 通用位运算的输出格（必须在 T_GEN 之外）
T_FLAG = 29                      # 循环标志（固定地址，嵌套循环互不干扰）
T_SPARE = [30, 31]               # 零散备用


class Translator:
    def __init__(self, sink=None, line_owners=None, explain=False):
        self.b = Gen(sink=sink)         # sink 非空时流式输出 BF 字节块
        self.P = [0, 0, 0]            # 三条磁带的当前指针（编译期常量）
        self.n_ins = 0
        self.stats: dict[str, int] = {}
        self._loop_depth = 0
        # 代码热力映射（可选）：line_owners[stage1 行号-1] 是归属标签。
        # 记录每条 stage1 指令生成的 BF 字节区间 [start, end)，相邻同归属合并。
        self.line_owners = line_owners
        self._record = line_owners is not None
        self._walk_max = 0
        self.segments: list[tuple[int, int, str]] = []
        # 编译解释（可选）：与 segments 一一对应的明细（stage1 操作构成、
        # 源码行范围和 BF 片段预览）。只有 explain=True 时才采集。
        self.explain = bool(explain)
        self.details: list[dict] = []

    PREVIEW_CHARS = 160
    CACHE_BYTES = 8 << 20
    CACHE_ENTRIES = 4096


    # ---------------- 地址 ----------------
    def W(self, tape: int) -> list[int]:
        return bytes_of(self.P[tape], tape)

    def S(self, tape: int) -> list[int]:
        start = scratch(self.P[tape], 0)
        return list(range(start, start + SCRATCH_N))

    def _tick(self, name: str) -> None:
        self.stats[name] = self.stats.get(name, 0) + 1

    # ---------------- 位提取 / 位操作 ----------------
    def _extract_bit(self, src: int, i: int, S: list[int]) -> int:
        """返回一个格地址，其值为 src 的第 i 位（0/1）。src 保持。

        ## 原理
        `bit_i = 1  ⟺  (src mod 2^(i+1)) >= 2^i`

        `mod 2^(i+1)` 用「反复减 2^(i+1)」实现（2 的幂，最多 256/2^(i+1) 次，
        是常数）。再 `ge_const` 与 `2^i` 比较。

        代价 O(256)，与运行时值和磁带位置都无关。
        """
        per = 1 << (i + 1)
        half = 1 << i
        u = S[10]
        ge = S[11]
        # u = src
        self.b.clear(u)
        self.b.ncopy(src, u, S[12])
        if per < 256:
            self.b.ge_const(u, per, ge, [S[12], S[13], S[14], S[16]])
            self.b.at(ge).raw("[")
            self.b.add(u, (-per) & 0xFF)
            self.b.ge_const(u, per, ge, [S[12], S[13], S[14], S[16]])
            self.b.at(ge).raw("]")
        # bit = (u >= half)
        out = S[17]
        self.b.ge_const(u, half, out, [S[12], S[13], S[14], S[16]])
        self.b.clear(u)
        self.b.clear(S[12])
        self.b.clear(S[13])
        self.b.clear(S[14])
        self.b.clear(S[16])
        return out

    def _set_bit(self, a: int, i: int, S: list[int]) -> None:
        """把 a 的第 i 位置 1（不变则不动）。"""
        w = 1 << i
        f = self._extract_bit(a, i, S)
        # 若 f == 0 则 a += w
        inv = S[18]
        self.b.clear(inv)
        self.b.ncopy(f, inv, S[13])
        self.b.setv(S[13], 1)
        self.b.at(inv).raw("[")
        self.b.dec(inv)
        self.b.clear(S[13])
        self.b.at(inv).raw("]")
        self.b.at(S[13]).raw("[")
        self.b.dec(S[13])
        self.b.add(a, w)
        self.b.at(S[13]).raw("]")
        self.b.clear(inv)
        self.b.clear(f)

    def _flip_bit(self, a: int, i: int, S: list[int]) -> None:
        """翻转 a 的第 i 位。"""
        w = 1 << i
        f = self._extract_bit(a, i, S)
        # f==1 → a -= w ; f==0 → a += w
        inv = S[18]
        self.b.clear(inv)
        self.b.ncopy(f, inv, S[13])
        self.b.setv(S[13], 1)
        self.b.at(inv).raw("[")
        self.b.dec(inv)
        self.b.clear(S[13])              # f==1 → 归零分支标志
        self.b.at(inv).raw("]")
        # f==1 分支：a -= w
        self.b.at(f).raw("[")
        self.b.dec(f)
        self.b.add(a, (-w) & 0xFF)
        self.b.at(f).raw("]")
        # f==0 分支：a += w
        self.b.at(S[13]).raw("[")
        self.b.dec(S[13])
        self.b.add(a, w)
        self.b.at(S[13]).raw("]")
        self.b.clear(f)
        self.b.clear(inv)

    # ---------------- 判定 ----------------
    def _emit_flag(self, w: list[int], S: list[int]) -> int:
        """在**固定地址** S[T_FLAG] 上算出「w 非零」标志并返回该地址。

        BF 的 `[` 与 `]` 必须作用在**同一个 cell** 上，因此这里用固定的
        S[T_FLAG]；`[` 和 `]` 两端各自重新计算同一个位置即可。

        ⚠ 关键：`]` 端的标志必须在**循环体执行完之后**重新计算，
        它反映的是 `w` 的当前值 —— 这正是 BF `]` 的语义（非零则跳回）。
        """
        flag = S[T_FLAG]
        self.b.nonzero_flag(w, flag, S[16], S[18])
        return flag

    def _emit_loop_entry(self, w: list[int], S: list[int]) -> None:
        """生成 `w[` —— 用 w 的「非零」标志驱动。"""
        flag = self._emit_flag(w, S)
        self.b.loop(flag)

    def _emit_loop_exit(self, w: list[int], S: list[int]) -> None:
        """生成 `]` —— 与 `[` 使用**同一固定地址**的标志。"""
        flag = self._emit_flag(w, S)
        self.b.endloop(flag)

    # ---------------- 立即数族 ----------------
    def _emit_imm(self, op: str, it: Ins, W: list[int],
                  S: list[int]) -> None:
        v = int(it.arg) & MASK32
        if op in ("k",):
            self.b.w_set_const(W, v)
            self._tick("set")
        elif op in "dDeEu":
            # 立即数放在下一个槽的私有暂存区，与运算工作区分开。
            operand = [scratch(self.P[it.tape] + 1, i) for i in range(8, 12)]
            self.b.w_set_const(operand, v)
            self._mul_div(op.lower(), W, operand, S, it.tape)
            for cell in operand:
                self.b.clear(cell)
            self._tick(op.lower() + "-imm")
        elif op in "aqbr":
            subtract = op in "br"
            delta = (-v if subtract else v) & MASK32
            if delta == 1:
                self.b.w_inc(W, S[:10])
            elif delta == MASK32:
                self.b.w_dec(W, S[:10])
            else:
                self.b.w_add_const(W, delta, S[:10])
            self._tick("sub-imm" if subtract else "add-imm")
        elif op in ("A", "&"):
            for j in range(4):
                vb = (v >> (8 * j)) & 0xFF
                if vb == 0:
                    self.b.clear(W[j])
                elif vb != 255:
                    bits = S[0:8]
                    self.b.byte_to_bits(W[j], bits, S[8:14])
                    self.b.clear(W[j])
                    for i, bit in enumerate(bits):
                        self.b.loop(bit).dec(bit)
                        if vb & (1 << i):
                            self.b.add(W[j], 1 << i)
                        self.b.endloop(bit)
            self._tick("and-imm")
        elif op in ("O", "|"):
            for j in range(4):
                vb = (v >> (8 * j)) & 0xFF
                if vb == 255:
                    self.b.setv(W[j], 255)
                    continue
                for i in range(8):
                    if (vb >> i) & 1:
                        self._set_bit(W[j], i, S)
            self._tick("or-imm")
        elif op in ("X", "^"):
            for j in range(4):
                vb = (v >> (8 * j)) & 0xFF
                if vb == 255:
                    self._byte_not(W[j], S)
                    continue
                for i in range(8):
                    if (vb >> i) & 1:
                        self._flip_bit(W[j], i, S)
            self._tick("xor-imm")
        elif op == "~":
            for j in range(4):
                self._byte_not(W[j], S)
            self._tick("not")
        elif op in ("L", "t"):
            self._cmp_const(W, v, S, signed=False)
            self._tick("ltu-imm")
        elif op in ("J", "s"):
            if v == 0:
                self.b.ge_const(W[3], 128, S[17], S[10:14])
                self.b.w_set_const(W, 0)
                self.b.move_val(S[17], W[0])
            else:
                self._cmp_const(W, v, S, signed=True)
            self._tick("lt-imm")
        elif op in ("G", "H"):
            if v >= 32:
                self.b.w_set_const(W, 0)
            elif op == "G":
                self.b.w_shl_const(W, v, self._word_temps(S))
            else:
                self.b.w_shr_const(W, v, self._word_temps(S))
            self._tick("shl-imm" if op == "G" else "shr-imm")
        elif op == "I":
            self.b.w_sar_const(W, min(v, 31), self._word_temps(S))
            self._tick("sar-imm")
        else:
            raise LowerError(
                f"第 {it.pos} 行：立即数指令 {op}{it.tape+1} 尚未实现")

    def _emit_abs(self, op: str, it: Ins, W: list[int],
                  S: list[int]) -> None:
        """`@k` 绝对下标形态（SPEC §2）。

        `opN@k`：操作数 O 取磁带 N 的第 k 个单元（编译期常量下标）。
        与邻接形态的区别：**O 不被清零**，因此可以反复使用同一个源单元 ——
        这正是上层「寄存器机器」需要的（`add x1, x1, x2` 里 x2 必须保持）。

        支持的双操作数：`q r & | ^ c w * s t`
        """
        k = it.arg
        if op in "fF":
            self._indexed_word(it, store=op == "F")
            return
        O = bytes_of(k, it.tape)
        GT = [S[i] for i in T_GEN]
        if op == "c":                       # C = O（整格复制）
            # W[0] 是当前磁头的**字节地址**，反算成 cell 号
            self._cell_copy(self.P[it.tape], k, S, it.tape)
            self._tick("copy@")
        elif op == "w":                     # O = C（整格复制）
            self._cell_copy(k, self.P[it.tape], S, it.tape)
            self._tick("write@")
        elif op == "q":                     # C += O（O 保持）
            self.b.w_add_var(W, O, GT, keep_src=True); self._tick("add@")
        elif op == "r":                     # C -= O（O 保持）
            TMP = S[32:36]
            self.b.w_copy(TMP, O, S[31])
            for j in range(4):
                self._byte_not(TMP[j], S)
            self.b.w_add_var(W, TMP, GT, keep_src=False)
            self.b.w_inc(W, [S[i] for i in T_ADD])
            self._tick("sub@")
        elif op in "&|^":
            kind = {"&": "and", "|": "or", "^": "xor"}[op]
            # w_bitop 保留源字。直接读 O，避免源副本与字节输出 S[T_OUT] 重叠。
            self.b.w_bitop(W, O, kind, GT, S[T_OUT])
            self._tick(kind + "@")
        elif op in "due":
            self._mul_div(op, W, O, S, it.tape)
            self._tick(op + "@")
        elif op in "*st":
            self._mul_or_cmp(op, W, O, S)
            self._tick("mul@" if op == "*" else "cmp@")
        else:
            raise LowerError(f"第 {it.pos} 行：@ 形态的 {op} 尚未实现")

    def _indexed_word(self, it: Ins, *, store: bool) -> None:
        """Walk first in groups of 256 slots, then in individual slots."""
        if it.arg < 256:
            raise LowerError(f"第 {it.pos} 行：间接访存基址至少为 256")
        b = self.b
        home = it.arg * SLOT
        self._walk_max = max(self._walk_max, home + 65535 * SLOT + WALK + 8)
        high, high_mark, low, low_mark, temp = (home + WALK + i for i in range(5))
        carry = list(range(temp + 1, temp + 5))
        index = self.W(it.tape)
        operand = bytes_of(self.P[it.tape] + 1, it.tape)
        data = bytes_of(it.arg, it.tape)
        b.ncopy(index[0], low, temp)
        b.ncopy(index[1], high, temp)
        if store:
            for src, dst in zip(operand, carry):
                b.ncopy(src, dst, temp)

        def walk(count, mark, stride, values):
            b.loop(count).dec(count).inc(mark)
            for cell in (*values, count):
                b.move_val(cell, cell + stride)
            b.endloop(count + stride)
            b.pos = count  # following offsets are relative to the selected slot

        staged = carry if store else []
        walk(high, high_mark, 256 * SLOT, [low, *staged])
        walk(low, low_mark, SLOT, staged)
        if store:
            for src, dst in zip(carry, data):
                b.clear(dst).move_val(src, dst)
        else:
            for src, dst in zip(data, carry):
                b.ncopy(src, dst, temp)

        def rewind(mark, stride):
            previous = mark - stride
            b.loop(previous).dec(previous)
            if not store:
                for cell in carry:
                    b.move_val(cell, cell - stride)
            b.at(previous).raw("<" * stride + "]")
            b.pos = previous

        rewind(low_mark, SLOT)
        rewind(high_mark, 256 * SLOT)
        if not store:
            for src, dst in zip(carry, operand):
                b.clear(dst).move_val(src, dst)
        self._tick("store-indexed" if store else "load-indexed")

    def _init_words(self, it: Ins) -> None:
        start, data = it.arg
        for i in range(0, len(data), 4):
            for cell, value in zip(bytes_of(start + i // 4, it.tape), data[i:i + 4]):
                self.b.setv(cell, value)
        self._tick("init-words")

    def _mul_div(self, op: str, W: list[int], O: list[int], S: list[int],
                 tape: int) -> None:
        # 两个槽的私有暂存格；不占用任何 stage1 数据单元。
        temps = S + [scratch(self.P[tape] + 1, i) for i in range(6)]
        if op == "u":
            self.b.w_mul_hi_var(W, O, W, temps)
        else:
            self.b.w_divmod_var(W, O, W, temps, remainder=(op == "e"))

    def _mul_or_cmp(self, op: str, W: list[int], O: list[int], S: list[int]) -> None:
        """乘法与比较都保留输入，独立计算结果后再写回，允许 W 与 O 同址。"""
        # 乘法用满前 32 格。循环回边会重新计算标志，因此可以借用 S[T_FLAG]。
        temps, result = S[:32], S[32:36]
        if op == "*":
            # ncopy 要求临时格初值为零，循环条件等宏可能留下非零标志。
            for cell in temps:
                self.b.clear(cell)
            self.b.w_mul_var(W, O, result, temps)
        elif W == O:
            self.b.w_set_const(result, 0)
        else:
            # 最高字节加 128（模 256）即翻转符号位，将有符号序映射为无符号序。
            if op == "s":
                self.b.add(W[3], 128)
                self.b.add(O[3], 128)
            self.b.w_lt_var(W, O, result, temps)
            if op == "s":
                self.b.add(O[3], 128)
        for src, dst in zip(result, W):
            self.b.clear(dst)
            self.b.move_val(src, dst)

    def _cell_copy(self, dst: int, src: int, S: list[int],
                   tape: int = 0) -> None:
        """dst = src（整格 4 字节复制，src 保持）。

        ## 参数是 **cell 号**（不是字节地址）
        `bytes_of(cell, tape)` 会把它换算成 BF 磁带的 4 个字节地址。

        ## 为什么必须逐字节
        stage1 的一个单元在 BF 里占 4 个字节。`ByteBF.ncopy` 是**字节级**
        原语，直接传 cell 号只会复制最低字节 —— 实测 `w1@11` 把
        `0xf7537e82` 写成 `0x82`，高 3 字节全丢。

        ## 为什么每字节「先清零再复制」而不是先清全部
        两种写法的移动次数相同；但"逐字节清+复制"的访存局部性更好
        （清 0 和复制落在同一格附近），实测生成的 BF 更小。
        """
        if dst == src:
            return
        db = bytes_of(dst, tape)
        sb = bytes_of(src, tape)
        # 把恢复源数据的临时格放在源旁边，避免第二次跨磁带往返。
        t = scratch(src, 31)
        self.b.clear(t)
        for j in range(NBYTES):
            self.b.clear(db[j])
            self.b.ncopy(sb[j], db[j], t)
        self.b.clear(t)

    def _word_temps(self, S: list[int]) -> list[int]:
        """给 w_* 系列宏用的临时格表（S[2..19] 共 18 个）。

        为什么跳过 S[0]、S[1]：`w_add_const` 等宏内部会用 T[0..9]，
        而 `_emit_flag` 用 S[15]；这里取 S[2..17] 避开两者。
        """
        return S[2:20]

    def _byte_not(self, a: int, S: list[int]) -> None:
        """a = 255 - a。"""
        tmp = S[12]
        self.b.clear(tmp)
        self.b.ncopy(a, tmp, S[13])      # tmp = a
        self.b.setv(a, 255)
        self.b.b_sub(a, tmp)             # a = 255 - a（tmp 被消耗）
        self.b.clear(S[13])

    def _cmp_const(self, W: list[int], v: int, S: list[int],
                   signed: bool) -> None:
        """w = (w < v) ? 1 : 0（与常量比较）。结果写进 w 的低字节，其余清 0。

        有符号比较用补码性质转化为无符号：翻转两个数的最高位后，
        补码大小关系与无符号大小关系一致。
        """
        if signed:
            self.b.add(W[3], 128)
            v = (v ^ 0x80000000) & MASK32
        self._cmp_u_const(W, v, S)

    def _cmp_u_const(self, W: list[int], v: int, S: list[int]) -> None:
        """w = (w < v) ? 1 : 0，无符号。

        从最高字节向最低字节扫描，维护：
            lt = 已确定 w < v
            eq = 此前所有高位字节都相等

        对每个字节 j：
            if eq:
                lt |= (w[j] < vb)
                eq  = (w[j] == vb)

        用 `ge_const` 判定大小，按字节减去常量并判零来检验相等。
        """
        eq, lt = S[15], S[16]
        g, lt_w, ge_w = S[17], S[18], S[19]
        self.b.setv(eq, 1)
        self.b.clear(lt)
        for j in range(3, -1, -1):
            vb = (v >> (8 * j)) & 0xFF
            # g = eq 的一次性副本（eq 保持）
            self.b.clear(g)
            self.b.ncopy(eq, g, S[13])
            self.b.at(g).raw("[")
            self.b.dec(g)
            # ---- lt |= (w[j] < vb) ----
            if vb:
                self._lt_c(W[j], vb, lt_w, S)
                self.b.loop(lt_w).dec(lt_w).setv(lt, 1).endloop(lt_w)
            if j:
                self.b.clear(ge_w)
                self.b.ncopy(W[j], ge_w, S[13])
                self.b.add(ge_w, -vb)
                self.b.iszero(ge_w, eq, S[13])
                self.b.clear(ge_w)
            self.b.at(g).raw("]")
            self.b.clear(g)
        # 结果写进 W
        for j in range(4):
            self.b.clear(W[j])
        self.b.at(lt).raw("[")
        self.b.dec(lt)
        self.b.inc(W[0])
        self.b.at(lt).raw("]")
        self.b.clear(eq)
        self.b.clear(lt)

    def _lt_c(self, a: int, k: int, out: int, S: list[int]) -> None:
        """out = (a < k) ? 1 : 0，k 常量。a 保持。O(256)。"""
        self.b.ge_const(a, k, out, [S[10], S[11], S[12], S[13]])
        inv = S[14]
        self.b.clear(inv)
        self.b.move_val(out, inv)
        self.b.setv(out, 1)
        self.b.at(inv).raw("[")
        self.b.dec(inv)
        self.b.clear(out)
        self.b.at(inv).raw("]")

    # ---------------- 主翻译 ----------------
    def translate_ins(self, it: Ins) -> None:
        op, t = it.op, it.tape
        self.n_ins += 1

        if op == ">":
            self.P[t] += 1 if it.arg is None else it.arg
            return
        if op == "<":
            self.P[t] -= 1 if it.arg is None else it.arg
            if self.P[t] < 0:
                raise LowerError(
                    f"第 {it.pos} 行：磁带{t+1} 向左移动越界")
            return
        if op == "Y":
            self._init_words(it)
            return

        W = self.W(t)
        S = self.S(t)

        if it.form == "imm":
            self._emit_imm(op, it, W, S)
            return
        if it.form == "abs":
            self._emit_abs(op, it, W, S)
            return

        if op == "+":
            self.b.w_inc(W, [S[i] for i in T_ADD]); self._tick("inc")
        elif op == "-":
            self.b.w_dec(W, [S[i] for i in T_ADD]); self._tick("dec")
        elif op == "z":
            for j in range(4):
                self.b.clear(W[j])
            self._tick("clear")
        elif op == "~":
            for j in range(4):
                self._byte_not(W[j], S)
            self._tick("not")
        elif op == ".":
            self.b.output(W[0]); self._tick("out")
        elif op == ",":
            for j in range(4):
                self.b.clear(W[j])
            self.b.input(W[0]); self._tick("in")
        elif op == "[":
            ok = self._emit_flag(W, S)
            self.b.loop(ok); self._loop_depth += 1
            self._tick("loop")
        elif op == "]":
            self._loop_depth -= 1
            ok = self._emit_flag(W, S)
            self.b.endloop(ok); self._tick("endloop")
        elif op == "{":
            self.b.loop(W[0]); self._loop_depth += 1
            self._tick("loop-byte")
        elif op == "}":
            self.b.endloop(W[0]); self._loop_depth -= 1
            self._tick("endloop-byte")
        elif op in "qr&|^*duestcwx":
            # 双操作数指令：操作数 O 在 P+1
            O = bytes_of(self.P[t] + 1, t)
            self._emit_binop(op, it, W, O, S)
        else:
            raise LowerError(
                f"第 {it.pos} 行：指令 {op}{t+1} 尚未实现")

    # ---------------- 双操作数（运行时） ----------------
    def _emit_binop(self, op: str, it: Ins, W: list[int], O: list[int],
                    S: list[int]) -> None:
        """`C = C op O`（O 在 P+1）。

        语义严格按 `stage1/SPEC.md`：
            q +=   r -=   & and   | or   ^ xor
            * mul  u mulhu  d divu e remu  s slt  t sltu
            c copy（C=O，O 保持）   w write（O=C，C 保持）   x swap
        除 `c`/`w`/`x` 外，`O` 在运算后**被清零**。
        """
        GT = [S[i] for i in T_GEN]
        if op == "c":
            self.b.w_copy(W, O, S[0]); self._tick("copy")
            return
        if op == "w":
            self.b.w_copy(O, W, S[0]); self._tick("write")
            return
        if op == "x":
            tmp = [S[29], S[30], S[31], S[28]]
            self.b.w_copy(tmp, W, S[0])
            self.b.w_copy(W, O, S[0])
            self.b.w_copy(O, tmp, S[0])
            self._tick("swap")
            return
        if op == "q":
            self.b.w_add_var(W, O, GT, keep_src=False); self._tick("add")
        elif op == "r":
            # C - O = C + (~O) + 1
            self.b.not_word(O, S[0], S[1]) if hasattr(self.b, "not_word") else None
            for j in range(4):
                self._byte_not(O[j], S)
            self.b.w_add_var(W, O, GT, keep_src=False)
            self.b.w_inc(W, [S[i] for i in T_ADD])
            self._tick("sub")
        elif op in "&|^":
            kind = {"&": "and", "|": "or", "^": "xor"}[op]
            self.b.w_bitop(W, O, kind, GT, S[T_OUT])
            for j in range(4):
                self.b.clear(O[j])
            self._tick(kind)
        elif op in "due":
            self._mul_div(op, W, O, S, it.tape)
            for cell in O:
                self.b.clear(cell)
            self._tick(op)
        elif op in "*st":
            self._mul_or_cmp(op, W, O, S)
            for cell in O:
                self.b.clear(cell)
            self._tick("mul" if op == "*" else "cmp")
        else:
            raise LowerError(
                f"第 {it.pos} 行：双操作数指令 {op}{it.tape+1} 尚未实现")

    def _equal_const(self, tape: int, value: int) -> None:
        word, flag = self.W(tape), self.S(tape)[0]
        self.b.setv(flag, 1)
        for i, byte in enumerate(word):
            self.b.add(byte, -(value >> (8*i)))
            self.b.loop(byte).clear(flag).clear(byte).endloop(byte)
        self.b.move_val(flag, word[0])
        self._tick('eq-imm')

    def _record_segment(self, start: int, end: int, owner: str) -> None:
        if end <= start:
            return
        segs = self.segments
        if segs and segs[-1][1] == start and segs[-1][2] == owner:
            segs[-1] = (segs[-1][0], end, owner)
        else:
            segs.append((start, end, owner))

    @staticmethod
    def _s1_op_key(it: Ins) -> str:
        mark = "#" if it.form == "imm" else ("@" if it.form == "abs" else "")
        return f"{it.op}{it.tape + 1}{mark}"

    def _record_detail(self, start: int, end: int, owner: str,
                       items: list[Ins], head: str) -> None:
        """记录与 BF 片段对应的单个 stage1 翻译项明细（相邻同归属合并）。"""
        if end <= start:
            return
        ops: dict[str, int] = {}
        lo = hi = items[0].pos
        for it in items:
            key = self._s1_op_key(it)
            ops[key] = ops.get(key, 0) + 1
            if it.pos < lo:
                lo = it.pos
            if it.pos > hi:
                hi = it.pos
        ds = self.details
        if ds and ds[-1]["end"] == start and ds[-1]["owner"] == owner:
            prev = ds[-1]
            prev["end"] = end
            prev["line_lo"] = min(prev["line_lo"], lo)
            prev["line_hi"] = max(prev["line_hi"], hi)
            prev_ops = prev["ops"]
            for k, v in ops.items():
                prev_ops[k] = prev_ops.get(k, 0) + v
            prev["n_ops"] += len(items)
            if len(prev["head"]) < self.PREVIEW_CHARS:
                prev["head"] = (prev["head"] + head)[:self.PREVIEW_CHARS]
        else:
            ds.append({
                "start": start, "end": end, "owner": owner,
                "line_lo": lo, "line_hi": hi,
                "ops": ops, "n_ops": len(items), "head": head,
            })

    def _finish_item(self, start: int, owner: str, items: list[Ins]) -> None:
        end = len(self.b)
        head = self.b.end_preview() if self.explain else ""
        self._record_segment(start, end, owner)
        if self.explain:
            self._record_detail(start, end, owner, items, head)

    def _emit_item(self, it: Ins, eq_value: int | None, count: int) -> None:
        if eq_value is None:
            self.translate_ins(it)
        else:
            self._equal_const(it.tape, eq_value)
            self.n_ins += count

    def _translate(self, src: str, *, cache_fragments: bool = False) -> None:
        prog = parse(src)
        if self._record:
            owners = self.line_owners
            nlines = len(src.splitlines())
            if len(owners) != nlines:
                raise LowerError(
                    f"行归属映射长度 {len(owners)} 与 stage1 行数 {nlines} 不一致")
        fragments = OrderedDict()
        cache_bytes = 0
        skip = False
        for i, it in enumerate(prog):
            if skip:
                skip = False
                continue
            owner = None
            start = 0
            if self._record:
                owner = self.line_owners[it.pos - 1]
                start = len(self.b)
                if self.explain:
                    self.b.begin_preview(self.PREVIEW_CHARS)
            # (word XOR k) <u 1 is equality. Test bytes destructively since
            # both instructions overwrite the original word with a boolean.
            nxt = prog[i+1] if i+1 < len(prog) else None
            eq_value = None
            count = 1
            if (it.op == 'X' and it.form == 'imm' and nxt is not None
                    and nxt.tape == it.tape and nxt.op == 'L'
                    and nxt.form == 'imm' and nxt.arg == 1):
                eq_value = it.arg
                count = 2
                skip = True
            elif it.op == 'L' and it.form == 'imm' and it.arg == 1:
                eq_value = 0

            if cache_fragments and it.op not in "><Y":
                # BF 位移取决于指令使用的槽位和当前磁头。命中时重放
                # 完全相同的字节，宏内部访问过的最高地址已经计入 max_addr。
                key = (it.op, it.form, it.arg, it.tape, self.P[it.tape],
                       self.b.pos, eq_value)
                cached = fragments.get(key)
                if cached is None:
                    mark = self.b.stream_mark()
                    depth = self._loop_depth
                    stats = self.stats.copy()
                    self._emit_item(it, eq_value, count)
                    text = self.b.stream_fragment(mark)
                    if text:
                        ticks = tuple((name, n - stats.get(name, 0))
                                      for name, n in self.stats.items()
                                      if n != stats.get(name, 0))
                        fragments[key] = (text, self.b.pos, self._loop_depth - depth, ticks)
                        cache_bytes += len(text)
                        while (cache_bytes > self.CACHE_BYTES
                               or len(fragments) > self.CACHE_ENTRIES):
                            _, oldest = fragments.popitem(last=False)
                            cache_bytes -= len(oldest[0])
                else:
                    text, end_pos, depth, ticks = cached
                    self.b.raw(text)
                    self.b.pos = end_pos
                    self.n_ins += count
                    self._loop_depth += depth
                    for name, n in ticks:
                        self.stats[name] = self.stats.get(name, 0) + n
                    fragments.move_to_end(key)
            else:
                self._emit_item(it, eq_value, count)
            if self._record:
                self._finish_item(start, owner, [it, nxt] if count == 2 else [it])
        if self._loop_depth != 0:
            raise LowerError("内部错误：循环深度不平衡")
        self.b.max_addr = max(self.b.max_addr, self._walk_max)

    def run(self, src: str) -> str:
        """返回完整 BF 文本（一次性路径，测试与 --no-compress 使用）。"""
        self._translate(src)
        return self.b.code()

    def stream(self, src: str) -> int:
        """流式翻译：BF 字节块直接交给构造时的 sink，返回总字节数。"""
        self._translate(src, cache_fragments=self.b._stream)
        self.b.flush()
        return self.b.n_cmds


def translate(src: str) -> str:
    return Translator().run(src)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 1
    src_path = argv[1]
    out_path = None
    stats = False
    i = 2
    while i < len(argv):
        if argv[i] == "-o":
            out_path = argv[i + 1]; i += 2
        elif argv[i] == "--stats":
            stats = True; i += 1
        else:
            print(f"未知参数 {argv[i]}", file=sys.stderr); return 1
    src = Path(src_path).read_text(encoding="utf-8", errors="replace")
    try:
        tr = Translator()
        code = tr.run(src)
    except (LowerError, S1Error) as e:
        print(f"[s1_to_bf] 错误：{e}", file=sys.stderr)
        return 2
    if out_path:
        Path(out_path).write_text(code, encoding="utf-8")
    else:
        sys.stdout.write(code)
    if stats:
        print(f"[s1_to_bf] stage1 指令 {tr.n_ins} 条 → BF {len(code)} 字符"
              f"（{len(code)/1024:.1f} KB），磁带上界 {tr.b.max_addr}",
              file=sys.stderr)
        print(f"[s1_to_bf] 指令计数: {tr.stats}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))


