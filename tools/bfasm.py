#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools/bfasm.py —— 位切片（bit-sliced）32 位字运算宏库。

## 位切片表示

stage1 的 cell 是 32 位。本模块把它存成 **32 个 BF cell，每格只装 0 或 1**：

    第 b 格 = 该 32 位值的第 b 位（b = 0 为最低位）

代价（**全部与运行时数值无关**，即 O(1)）：

| 运算 | 代价 | 说明 |
| --- | --- | --- |
| `&` `|` `^` `~` | O(32) | 每 bit 一个 0/1 逻辑门 |
| `+` `-` | O(32) | 32 级波纹进位 |
| 常量移位 | O(1) | 只重映射 bit 地址，运行期零成本 |
| `*` `/` `%` | O(32²) | 固定 1024 步，与数值无关 |
| 字节 I/O | O(255) | 常数，见 bfasm_bytes.py |

若改用「4 个 8 位字节」表示，`&`/`|` 要在 0..255 上做位运算，BF 里必须反复
折半提取，代价 O(数值) —— **与运行时数据相关**，违反 O(1) 要求。
因此内层表示选位切片；用户要求的「4×8bit」以 `pN=j`/`PN=j` 的**语义**提供
（表示与语义分离，两者不冲突）。

## 内存布局

BF 磁带按「槽（slot）」组织，stage1 磁带下标 i 对应一个槽：

    槽内偏移            内容
    0   .. 31         tape1 第 i 格的 32 个 bit
    32  .. 63         tape2 第 i 格的 32 个 bit
    64  .. 95         tape3 第 i 格的 32 个 bit
    96  .. 127        该槽的私有暂存区（32 格）

    绝对地址(i, tape t, bit b) = i*128 + t*32 + b
    暂存区地址(i, s)          = i*128 + 96 + s

**为什么 scratch 放在槽内**：BF 没有间接寻址，磁头跳到远处要 O(距离) 步。
若 scratch 放在磁带另一端，每条指令都要付 O(磁带长度) 的代价 —— 那正是原
`transpiler.py` 失败（O(position²)）的原因。放在当前槽内，所有宏的磁头移动
都是 O(1)，与 i 无关。实测 `and_word` 在槽 1/5/20/100 生成的代码**长度完全相同**。
"""

from __future__ import annotations

from bfasm_bytes import ByteMixin
from bfcore import BF, BFError

# --------------------------------------------------------------------------- #
# 布局常量
# --------------------------------------------------------------------------- #
SLOT = 128                       # 每个 stage1 磁带下标的槽宽（BF cell 数）
BITS = 32                        # 每个 32 位值的 bit 数
TAPE_OFF = (0, 32, 64)           # 槽内：三条磁带各自 bit0 的偏移
SCRATCH = 96                     # 槽内：暂存区起始偏移
SCRATCH_N = 32                   # 槽内：暂存格数


def addr(i: int, tape: int, bit: int = 0) -> int:
    """stage1 磁带 tape 的下标 i 的第 bit 位的绝对地址。"""
    return i * SLOT + TAPE_OFF[tape] + bit


def bits_of(i: int, tape: int) -> list[int]:
    """下标 i 在磁带 tape 上的 32 个 bit 的绝对地址表（LSB 在前）。"""
    base = i * SLOT + TAPE_OFF[tape]
    return [base + b for b in range(BITS)]


def scratch(i: int, s: int) -> int:
    """第 i 槽的第 s 个暂存格绝对地址。"""
    assert 0 <= s < SCRATCH_N, f"scratch 下标越界 {s}"
    return i * SLOT + SCRATCH + s


class WordBF(ByteMixin, BF):
    """带位切片字运算的 BF 生成器。"""

    # ==================== 0/1 位逻辑 ====================
    # 约定：输入格只含 0/1，且**一律保持不变**。
    # ⚠ ncopy 会清零它的 tmp 参数，因此 out 绝不能兼任 tmp。
    def bit_not(self, a: int, out: int, t1: int) -> "BF":
        """out = 1 - a；a 保持。"""
        self.clear(out)
        self.clear(t1)
        self.ncopy(a, t1, out)          # t1 = a（out 当 tmp 后归零）
        self.setv(out, 1)
        self.at(t1).raw("[")
        self.dec(t1)
        self.clear(out)
        self.at(t1).raw("]")
        return self

    def bit_and(self, a: int, b: int, out: int, t1: int, t2: int) -> "BF":
        """out = a & b；a、b 保持。"""
        self.clear(out)
        self.clear(t1)
        self.ncopy(a, t1, t2)           # t1 = a
        self.at(t1).raw("[")
        self.dec(t1)
        self.ncopy(b, out, t2)          # out += b
        self.at(t1).raw("]")
        return self

    def bit_or(self, a: int, b: int, out: int, t1: int, t2: int) -> "BF":
        """out = a | b；a、b 保持。"""
        self.clear(out)
        self.clear(t1)
        self.ncopy(a, t1, t2)           # t1 = a
        self.at(t1).raw("[")
        self.dec(t1)
        self.setv(out, 1)
        self.at(t1).raw("]")
        self.clear(t1)
        self.ncopy(b, t1, t2)           # t1 = b
        self.at(t1).raw("[")
        self.dec(t1)
        self.setv(out, 1)
        self.at(t1).raw("]")
        return self

    def bit_xor(self, a: int, b: int, out: int,
                t1: int, t2: int, t3: int) -> "BF":
        """out = a ^ b；a、b 保持。恒等式 a^b = (a+b) - 2(a&b)。"""
        self.bit_and(a, b, t3, t1, t2)  # t3 = a & b
        self.clear(out)
        self.clear(t1)
        self.ncopy(a, out, t1)          # out += a
        self.ncopy(b, out, t1)          # out += b
        self.at(t3).raw("[")
        self.dec(t3)
        self.at(out).raw("-")
        self.at(out).raw("-")
        self.at(t3).raw("]")
        return self

    # ==================== 32 位字运算 ====================
    def copy_word(self, dst: list[int], src: list[int], t1: int) -> "BF":
        """dst = src（src 保持）。"""
        for i in range(BITS):
            self.clear(dst[i])
        for i in range(BITS):
            self.ncopy(src[i], dst[i], t1)
        return self

    def clear_word(self, w: list[int]) -> "BF":
        for i in range(BITS):
            self.clear(w[i])
        return self

    def set_word(self, w: list[int], val: int) -> "BF":
        """w = 编译期常量。"""
        val &= 0xFFFFFFFF
        for i in range(BITS):
            self.clear(w[i])
            if (val >> i) & 1:
                self.inc(w[i])
        return self

    def and_word(self, dst: list[int], src: list[int],
                 t1: int, t2: int, t3: int) -> "BF":
        for i in range(BITS):
            self.bit_and(dst[i], src[i], t3, t1, t2)
            self.clear(dst[i])
            self.move_val(t3, dst[i])
        return self

    def or_word(self, dst: list[int], src: list[int],
                t1: int, t2: int, t3: int) -> "BF":
        for i in range(BITS):
            self.bit_or(dst[i], src[i], t3, t1, t2)
            self.clear(dst[i])
            self.move_val(t3, dst[i])
        return self

    def xor_word(self, dst: list[int], src: list[int],
                 t1: int, t2: int, t3: int, t4: int) -> "BF":
        for i in range(BITS):
            self.bit_xor(dst[i], src[i], t4, t1, t2, t3)
            self.clear(dst[i])
            self.move_val(t4, dst[i])
        return self

    def not_word(self, w: list[int], t1: int, t2: int) -> "BF":
        for i in range(BITS):
            self.bit_not(w[i], t1, t2)
            self.clear(w[i])
            self.move_val(t1, w[i])
        return self

    # ---------------- 加法：位切片波纹进位 ----------------
    def add_words(self, dst: list[int], src: list[int], T: list[int],
                  carry: int, keep_src: bool = True) -> "BF":
        """dst = dst + src（模 2^32），位切片波纹进位。

        每位一个全加器（a = dst[i], b = src[i], c = 进位输入）：
            axb = a ^ b
            s   = axb ^ c              ← 本位和
            nc  = (a & b) | (c & axb)  ← 进位输出

        ## 两个必须遵守的约束（本项目实测踩过）

        1. **必须先把 nc 算完，才能覆盖 carry**。早期版本先清 carry 再算 nc，
           结果 0xFFFFFFFF+1 得 0xFFFFFFFE。
        2. **每个宏调用的临时格必须互不重叠，也不能与「还要继续用」的中间值
           重叠**。`bit_and(a,b,ab,spare,axb)` 会清掉 `axb`，而 `axb` 后面还要
           用 —— 所以不能把 `axb` 当临时格。

        临时格预算（T 需要 10 个）：
            T[0]=axb T[1]=s T[2]=ab T[3]=ca T[4]=nc
            T[5..9]=bit_and/bit_or 内部临时（每个宏要 2 个，且不能复用别人的）
        """
        assert len(T) >= 10 and len(set(T)) == len(T)
        assert not (set(T) & set(dst)) and not (set(T) & set(src))
        assert carry not in T and carry not in dst and carry not in src
        axb, s, ab, ca, nc = T[0], T[1], T[2], T[3], T[4]
        # 每个内层宏调用用独立的两个临时格，避免互相踩
        p1, p2 = T[5], T[6]
        q1, q2 = T[7], T[8]
        r1, r2 = T[9], T[5]

        self.clear(carry)
        for i in range(BITS):
            a = dst[i]
            b = src[i]
            # axb = a ^ b        （bit_xor 需要 3 个临时格：p1,p2 + 内部）
            self.bit_xor(a, b, axb, p1, p2, q1)
            # s = axb ^ c
            self.bit_xor(axb, carry, s, p1, p2, q1)
            # ab = a & b
            self.bit_and(a, b, ab, p1, p2)
            # ca = c & axb
            self.bit_and(carry, axb, ca, p1, p2)
            # nc = ab | ca
            self.bit_or(ab, ca, nc, p1, p2)
            # 现在才覆盖：本位和 & 新进位
            self.clear(a)
            self.move_val(s, a)
            self.clear(carry)
            self.move_val(nc, carry)
            if not keep_src:
                self.clear(b)
        self.clear(carry)                               # 丢弃最高进位
        for t in T:
            self.clear(t)
        return self

    def sub_words(self, dst: list[int], src: list[int], T: list[int],
                  carry: int, keep_src: bool = True) -> "BF":
        """dst = dst - src = dst + (~src) + 1。

        `keep_src=True` 时用一份 src 的副本取反，src 保持。
        """
        if keep_src:
            # 副本放哪？需要 32 个额外格 —— 调用方通过 T2 提供
            raise NotImplementedError
        # 原地取反 src，加 1，再加到 dst
        self.not_word(src, T[0], T[5])
        self.add_words(dst, src, T, carry, keep_src=True)
        self.add_const(dst, 1, T, carry)
        for i in range(BITS):
            self.clear(src[i])
        return self

    def add_const(self, dst: list[int], val: int, T: list[int],
                  carry: int) -> "BF":
        """dst += 编译期常量（位切片波纹进位；常量位省掉一次读）。

        T 需要至少 6 个空闲格。全加器 a 为 dst[i]，b 为常量位：
            b=0: s = a ^ c      nc = a & c
            b=1: s = ~(a ^ c)   nc = a | c
        """
        assert len(T) >= 6
        t1, s, ab, nc, spare = T[0], T[1], T[2], T[3], T[4]
        self.clear(carry)
        for i in range(BITS):
            a = dst[i]
            if ((val >> i) & 1) == 0:
                self.bit_xor(a, carry, t1, spare, ab, s)   # t1 = a^c
                self.clear(s)
                self.move_val(t1, s)                       # s = a^c
                self.bit_and(a, carry, nc, spare, ab)      # nc = a&c
            else:
                self.bit_xor(a, carry, t1, spare, ab, s)   # t1 = a^c
                self.bit_not(t1, s, spare)                 # s = ~(a^c)
                self.bit_or(a, carry, nc, spare, ab)       # nc = a|c
            self.clear(a)
            self.move_val(s, a)
            self.clear(carry)
            self.move_val(nc, carry)
        self.clear(carry)
        return self

    # ---------------- 移位 ----------------
    def shl1(self, w: list[int]) -> "BF":
        """w <<= 1（原地，高位丢弃）。"""
        for i in range(BITS - 1, 0, -1):
            self.clear(w[i])
            self.move_val(w[i - 1], w[i])
        self.clear(w[0])
        return self

    def shr1(self, w: list[int]) -> "BF":
        """w >>= 1（逻辑右移，原地）。"""
        for i in range(BITS - 1):
            self.clear(w[i])
            self.move_val(w[i + 1], w[i])
        self.clear(w[BITS - 1])
        return self

    def sar1(self, w: list[int], t1: int, t2: int) -> "BF":
        """算术右移 1 位（保留符号）。

        1. t1 = w[31]（非破坏复制）
        2. 逻辑右移（最高位被清 0）
        3. w[31] = t1
        """
        self.clear(t1)
        self.ncopy(w[BITS - 1], t1, t2)    # t1 = 符号位，w 不变
        self.shr1(w)
        self.clear(w[BITS - 1])
        self.move_val(t1, w[BITS - 1])
        self.clear(t2)
        return self

    # ---------------- 判定 ----------------
    def nonzero_flag(self, w: list[int], flag: int, t: int) -> "BF":
        """flag = popcount(w)（0 与非 0 语义等价）。w 保持，flag 先清零。"""
        self.clear(flag)
        for i in range(BITS):
            self.ncopy(w[i], flag, t)
        self.clear(t)
        return self

    def is_zero_flag(self, w: list[int], flag: int, t: int) -> "BF":
        """flag = 1 若 w 全 0，否则 0。"""
        self.nonzero_flag(w, flag, t)
        self.bit_not(flag, flag, t) if False else None
        # 把「非零」取反：flag 可能 >1（popcount），先归一化
        self.if_bit_else(flag, lambda: self.normalize_false(flag),
                         lambda: self.setv(flag, 1), t, w[0] if False else t + 1)
        return self

    def normalize_false(self, flag: int) -> None:
        self.clear(flag)

    def cmp_ult(self, a: list[int], b: list[int], out: list[int],
                T: list[int]) -> "BF":
        """out = (a < b) ? 1 : 0（无符号比较）。

        从高位向低位扫描：维护 eq（前缀全相等）、lt（已判定小于）。
            for i from MSB downto 0:
                if eq:
                    lt |= (~a[i]) & b[i]
                    eq  = (a[i] == b[i])

        ## 关键陷阱（本项目实测踩过）
        **不能用 `eq` 自己当循环条件**：若写成 `eq[ eq- ... eq=新值 ]`，
        当新值仍是 1 时 `]` 会跳回去**再处理同一个位**，形成死循环
        （实测 3000 万步不终止）。必须用独立的 `f` 做「一次性执行」标志：

            f = eq ; f[ f- body ]      # f 一开始就减到 0，循环体只跑一次

        T 需要 8 个互不相同、且不同于 a/b/out 的空闲格：
            T[0]=eq T[1]=lt T[2]=f(一次性标志) T[3..7]=临时
        """
        assert len(T) >= 8 and len(set(T)) == len(T)
        assert not (set(T) & set(a)) and not (set(T) & set(b))
        assert not (set(T) & set(out))
        eq, lt, f = T[0], T[1], T[2]
        u1, u2, u3, u4, u5 = T[3], T[4], T[5], T[6], T[7]

        self.clear(eq)
        self.inc(eq)                       # eq = 1（空前缀相等）
        self.clear(lt)
        for i in range(BITS - 1, -1, -1):
            # f = eq（一次性标志），eq 保持
            self.clear(f)
            self.clear(u5)
            self.ncopy(eq, f, u5)
            self.at(f).raw("[")
            self.dec(f)                    # f 归零 ⇒ 循环体只执行一次
            # u1 = ~a[i] & b[i]
            self.bit_not(a[i], u1, u2)
            self.bit_and(u1, b[i], u2, u3, u4)
            # u3 = lt | u2
            self.bit_or(lt, u2, u3, u1, u4)
            self.clear(lt)
            self.move_val(u3, lt)
            # eq = (a[i] == b[i])
            self.bit_xor(a[i], b[i], u1, u2, u3, u4)
            self.bit_not(u1, eq, u2)
            self.at(f).raw("]")
        self.clear_word(out)
        self.move_val(lt, out[0])
        for t in T:
            self.clear(t)
        return self

