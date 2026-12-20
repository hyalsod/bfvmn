#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage1/runtimeops.py —— 运行时位运算 / 移位 / 比较（两个运行时操作数）。

## 为什么需要「逐位分解」

BF 的 cell 只有 8 位，没有位运算指令。要算 `a & b`，唯一可靠的办法是
**把 a、b 都分解成 8 个 0/1 位，逐位算，再重组**。

单次「取第 i 位」的代价是 O(256)（常数，与运行时值和磁带位置无关）。
所以一个字节的位运算 ≈ 2×8×O(256) ≈ 数千步，32 位 ≈ 数万步。
这是 BF 表达力的物理下界。

## 位分解的核心技巧：互补交换

用两格 p、q 恒保持「恰好一个是 1」（初始 (1,0)）。
每读一个值就递减 n，同时交换 p、q。交换在 BF 里只需三格、**无分支**：

    p[ q+ p- t+ ]  q[ p+ q- ]  t[ q+ t- ]

递减 n 次后：n 偶 ⇒ p=1；n 奇 ⇒ q=1。于是第 0 位 = q。


"""

from __future__ import annotations

from bfcore import BF

NBYTES = 4


class RuntimeOpsMixin:
    """混入 bytebf.ByteBF（或组合类）使用。"""

    # ==================== 位分解 / 重组 ====================
    def byte_to_bits(self, src: int, bits: list[int], T: list[int]) -> "BF":
        """把 src 的低 8 位分解到 bits[0..7]（0/1，LSB 在前）；src 保持。

        T 需要至少 6 个空闲格：[0]=n [1]=p [2]=q [3]=half [4]=tmp [5]=spare
        """
        assert len(T) >= 6 and len(set(T)) >= 6
        n, p, q, half, tmp, sp = T[0], T[1], T[2], T[3], T[4], T[5]
        if (p, q) == (n + 1, n + 2):
            self.clear(n).clear(sp).ncopy(src, n, sp)
            for bit in bits:
                self.halve_byte(n, p, q, half, bit)
                self.move_val(half, n)
            return self
        for i in range(8):
            self.clear(bits[i])
        self.clear(n)
        self.ncopy(src, n, sp)
        for i in range(8):
            self.clear(p)
            self.clear(q)
            self.setv(p, 1)                  # (p,q) = (1,0)
            self.clear(half)
            self.at(n).raw("[")
            self.dec(n)
            # ---- swap(p, q) ----
            self.clear(tmp)
            self.move_val(p, tmp)
            self.move_val(q, p)
            self.move_val(tmp, q)
            # p==1 ⟺ 已减偶数次 ⟺ 完成了一对 ⇒ half += 1
            self.clear(tmp)
            self.ncopy(p, tmp, sp)
            self.at(tmp).raw("[")
            self.dec(tmp)
            self.inc(half)
            self.at(tmp).raw("]")
            self.at(n).raw("]")
            # 最低位 = q（n 奇时 q=1）
            self.clear(bits[i])
            self.move_val(q, bits[i])
            self.clear(p)
            self.clear(n)
            self.move_val(half, n)
        self.clear(n)
        self.clear(p)
        self.clear(q)
        self.clear(half)
        self.clear(tmp)
        self.clear(sp)
        return self

    def bits_to_byte(self, bits: list[int], out: int, T: list[int]) -> "BF":
        """out = Σ bits[i]·2^i（bits 保持）。"""
        assert len(T) >= 2
        h1, h2 = T[0], T[1]
        self.clear(out)
        for i in range(8):
            self.clear(h1)
            self.ncopy(bits[i], h1, h2)
            self.at(h1).raw("[")
            self.dec(h1)
            self.b_add_val(out, 1 << i)
            self.at(h1).raw("]")
        self.clear(h1)
        self.clear(h2)
        return self

    def b_add_val(self, a: int, v: int) -> "BF":
        """a += v（编译期常量，模 256）。"""
        if v:
            self.at(a)
            self.raw("+" * (v & 0xFF))
        return self

    # ==================== 字节位运算（运行时） ====================
    def byte_bitop(self, a: int, b: int, out: int, kind: str,
                   T: list[int]) -> "BF":
        """out = a OP b（OP ∈ and/or/xor），a、b 保持。

        ## 做法
        1. 把 a、b 各分解成 8 个 0/1 位（byte_to_bits，已验证）
        2. 逐位算结果位 y_i = bitop(ba_i, bb_i)，写进 res
        3. 用 bits_to_byte（已验证）把 res 重组回一个字节

        复用已验证的两个宏，避免在循环里手写累加 —— 那正是先前
        「差 2 / 级联错」bug 的来源。

        T 需要 26 格：ba(8) + bb(8) + res(8) + 2 个临时。
        """
        assert len(T) >= 26, f"byte_bitop 需要 26 个临时格，得到 {len(T)}"
        ba = T[0:8]
        bb_ = T[8:16]
        res = T[16:24]
        tmp = T[24:26]
        self.byte_to_bits(a, ba, T[16:22])
        self.byte_to_bits(b, bb_, T[16:22])
        for i in range(8):
            self.clear(res[i])
            if kind == "and":
                self._bit_and2(ba[i], bb_[i], res[i], tmp[0], tmp[1])
            elif kind == "or":
                self._bit_or2(ba[i], bb_[i], res[i], tmp[0], tmp[1])
            else:
                self._bit_xor2(ba[i], bb_[i], res[i], tmp[0], tmp[1])
        self.bits_to_byte(res, out, tmp)
        for t in T:
            self.clear(t)
        return self

    def _bit_and2(self, x: int, y: int, out: int, sp: int, sp2: int) -> "BF":
        """out = x & y（x、y ∈ {0,1}），x、y 保持。

        `x & y = (y == 1) ? x : 0`。用一个「y 的一次性副本」驱动：
            out = 0 ；sp = y
            sp[ sp-  out += x ]
        sp 为 0 时循环体不执行（out 保持 0）；为 1 时执行一次。
        """
        assert len({x, y, out, sp, sp2}) == 5
        self.clear(out)
        self.clear(sp)
        self.ncopy(y, sp, out)          # sp = y（out 作 tmp 后已清）
        self.clear(out)
        self.at(sp).raw("[")
        self.dec(sp)
        self.clear(sp2)
        self.ncopy(x, out, sp2)         # out += x
        self.at(sp).raw("]")
        self.clear(sp)
        self.clear(sp2)
        return self

    def _bit_or2(self, x: int, y: int, out: int, sp: int, sp2: int) -> "BF":
        """out = x | y（0/1），x、y 保持。"""
        assert len({x, y, out, sp, sp2}) == 5
        self.clear(out)
        # 1) 把 y 复制到一个独立格 sp（用 sp2 作 tmp）
        self.clear(sp)
        self.ncopy(y, sp, sp2)          # sp = y
        # 2) 把 x 复制到 out（用 sp2 作 tmp；sp2 已被 ncopy 清空）
        self.clear(out)
        self.ncopy(x, out, sp2)         # out = x
        # 3) 若 sp(即 y) 为 1 则 out = 1
        self.at(sp).raw("[")
        self.dec(sp)
        self.setv(out, 1)
        self.at(sp).raw("]")
        self.clear(sp)
        self.clear(sp2)
        return self

    def _bit_xor2(self, x: int, y: int, out: int, sp: int, sp2: int) -> "BF":
        """out = x ^ y（0/1），x、y 保持。恒等式 (x+y) - 2*(x&y)。"""
        assert len({x, y, out, sp, sp2}) == 5
        self._bit_and2(x, y, sp, out, sp2)   # sp = x & y（out 作 temp）
        self.clear(out)
        self.clear(sp2)
        self.ncopy(x, out, sp2)              # out = x
        self.clear(sp2)
        self.ncopy(y, out, sp2)              # out = x + y  ∈ 0..2
        self.at(sp).raw("[")
        self.dec(sp)
        self.at(out).raw("-")
        self.at(out).raw("-")
        self.at(sp).raw("]")
        self.clear(sp)
        self.clear(sp2)
        return self

    # ==================== 32 位位运算 ====================
    def w_bitop(self, dst: list[int], src: list[int], kind: str,
                T: list[int], out: int) -> "BF":
        """dst = dst OP src（32 位，运行时）。src 保持。

        ⚠ `out` **绝不能出现在 `T` 里**：`byte_bitop` 结束时会把 `T` 的每个格
        清零；早期版本用 `T[26]` 当 out，于是结果刚算完就被清成 0
        （实测 `0xDEADBEEF & 0x0F0F0F0F` 得到 `0x0`）。
        """
        assert len(T) >= 26, f"byte_bitop 需要 26 个临时格，得到 {len(T)}"
        assert out not in T, "w_bitop 的 out 不能出现在临时格表里"
        for j in range(NBYTES):
            self.byte_bitop(dst[j], src[j], out, kind, T)
            self.clear(dst[j])
            self.move_val(out, dst[j])
        self.clear(out)
        return self

# ==================== 32 位比较（运行时） ====================
    def w_lt_var(self, a: list[int], b: list[int], out: list[int],
                 T: list[int]) -> "BF":
        """out = (a < b) ? 1 : 0（32 位无符号）。a、b 保持。

        从**最高字节**向最低字节扫描，维护：
            eq = 此前所有高位字节都相等
            lt = 已经确定 a < b

        对每个字节 j：若 eq，则
            lt |= (a[j] < b[j])
            eq  = (a[j] == b[j])

        字节比较用 `lt_var`（O(256) 常数），没有运行时比较指令可用。
        结果写进 out 的低字节，out 其余字节清 0。

        T 需 10 格：eq/lt/g/ltf/sp + 5 个给内层 lt_var。
        """
        assert len(T) >= 10 and len(set(T)) == len(T)
        assert out[0] not in T, "w_lt_var 的 out 不能出现在临时格表里"
        eq, lt, g, ltf, sp = T[0], T[1], T[2], T[3], T[4]
        inner = T[5:10]
        self.setv(eq, 1)
        self.clear(lt)
        for j in range(3, -1, -1):
            # g = eq 的一次性副本
            self.clear(g)
            self.ncopy(eq, g, sp)
            self.at(g).raw("[")
            self.dec(g)
            # lt |= (a[j] < b[j])
            self.lt_var(a[j], b[j], ltf, inner)
            self.at(ltf).raw("[")
            self.dec(ltf)
            self.setv(lt, 1)
            self.at(ltf).raw("]")
            if j:
                # Equality of two bytes is equality of their modular difference to zero.
                self.clear(inner[0]).clear(inner[1])
                self.ncopy(a[j], inner[0], sp)
                self.ncopy(b[j], inner[1], sp)
                self.b_sub(inner[0], inner[1])
                self.iszero(inner[0], eq, sp)
                self.clear(inner[0])
            self.at(g).raw("]")
            self.clear(g)
        for j in range(4):
            self.clear(out[j])
        self.at(lt).raw("[")
        self.dec(lt)
        self.inc(out[0])
        self.at(lt).raw("]")
        self.clear(eq)
        self.clear(lt)
        self.clear(sp)
        return self
    # ==================== 32 位乘 / 除 / 取余（运行时） ====================
    def w_mul_var(self, a: list[int], b: list[int], out: list[int],
                  T: list[int]) -> "BF":
        """out = (a * b) mod 2^32（无符号）。a、b 保持。

        ## 做法：移位加法（shift-add）
            acc = 0 ; sh = a
            for i in 0..31:
                if bit_i(b): acc += sh      # 用 w_add_var（4 字节波纹进位）
                sh <<= 1
        代价 O(32 × 一次 32 位加) ≈ 常数。低 32 位乘法不需要处理高位，
        因为模 2^32 下 `a<<i` 超出 32 位的部分自然丢弃。

        T 需 32 格：
            T[0:4]   = sh（a 的移位副本）
            T[4:8]   = acc
            T[8:30]  = w_add_var 的临时（22 格）
            T[30]    = bit 标志
            T[31]    = 取位用的临时
        """
        assert len(T) >= 32, f"w_mul_var 需要 32 个临时格，得到 {len(T)}"
        assert out[0] not in T, "w_mul_var 的 out 不能出现在临时格表里"
        sh = T[0:4]
        acc = T[4:8]
        wt = T[8:30]
        bitf, sp = T[30], T[31]
        self.w_copy(sh, a, sp)              # sh = a
        for j in range(4):
            self.clear(acc[j])              # acc = 0
        count, pending = wt[20], wt[21]
        work = wt[:20]
        for byte in b:
            self.clear(pending).ncopy(byte, pending, sp)
            self.setv(count, 8)
            self.loop(count).dec(count)
            self._div2(pending, work, remainder=bitf)
            self.loop(bitf).dec(bitf)
            self.w_add_var(acc, sh, work, keep_src=True)
            self.endloop(bitf)
            self.w_shl_const(sh, 1, work)
            self.endloop(count)
        self.w_copy(out, acc, sp)
        for j in range(4):
            self.clear(acc[j])
            self.clear(sh[j])
        for t in T:
            self.clear(t)
        return self

    def _get_bit32(self, w: list[int], i: int, out: int, T: list[int]) -> "BF":
        """out = w 的第 i 位（0/1）。w 保持。

        字节下标 j = i//8，位 b = i%8。把该字节复制到临时，右移 b 次，
        再取最低位。
        """
        j, b = i // 8, i % 8
        assert len(T) >= 10, f"_get_bit32 需要 10 个临时格，得到 {len(T)}"
        t, sp = T[0], T[1]
        self.clear(t)
        self.ncopy(w[j], t, sp)
        for _ in range(b):
            self._div2(t, T)
        # 取最低位
        self.clear(out)
        odd, q = T[2], T[3]
        self.clear(odd)
        self.clear(q)
        self.setv(odd, 1)                   # (odd,q) = (1,0)
        self.at(t).raw("[")
        self.dec(t)
        self.clear(T[4])
        self.move_val(odd, T[4])
        self.move_val(q, odd)
        self.move_val(T[4], q)
        self.at(t).raw("]")
        self.move_val(q, out)
        self.clear(t)
        self.clear(odd)
        self.clear(T[4])
        return self
