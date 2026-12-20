#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage1/bytebf.py —— 「4 × 8bit 字节通道」表示的 BF 宏库（**最终方案**）。

详见 `REPRESENTATION.md`。核心结论：BF 的 cell 本身就是 8 位，把它当字节用，
而不是拆成 32 个 0/1 位。

## 实测对比（同一台机器、同一个 bf_run）

| 操作 | 位切片 | 字节通道 |
| --- | --- | --- |
| 32 位加常量 | 257 KB / 207 061 步 | 约 1 KB / 约 1 000 步 |
| 32 位与 | 150 KB / 106 984 步 | 待测 |

这也正是用户最初提出的「把整数分成 4 个 8bit 来操作」。

## 布局

stage1 磁带下标 i 对应 BF 槽 i：

    槽内偏移        内容
    0..3           tape1 第 i 格的 4 个字节（小端）
    4..7           tape2 第 i 格
    8..11          tape3 第 i 格
    12..47         算术和逻辑运算暂存区
    48..63         间接访存暂存区

    绝对地址(i, tape t, byte j) = i*64 + t*4 + j
    暂存地址(i, s)             = i*64 + 12 + s      (s < 36)

## 暂存格分配
- 字节级位运算：两个字节各分解成 8 个 0/1 位（16 格）+ 结果 8 格 + 临时 ≈ 26 格
- 32 位运行时比较：内层 `lt_var` 要 4 格 + 外层 eq/lt/g/ltf/sp 5 格，且
  结果需要 4 个独立格（不能落在临时表里）≈ 13 格
早期只留 20 格，实现位运算时越界；后来加到 32 仍不够比较用。

槽宽 64 = 12（三条磁带的 4 字节）+ 36（算术和逻辑）+ 16（间接访存）。
"""

from __future__ import annotations

from bfcore import BF, BFError

SLOT = 64
NBYTES = 4
TAPE_OFF = (0, 4, 8)
SCRATCH = 12
SCRATCH_N = 36
WALK = 48  # Dedicated cells for bounded indirect word access.


def addr(i: int, tape: int, byte: int = 0) -> int:
    return i * SLOT + TAPE_OFF[tape] + byte


def bytes_of(i: int, tape: int) -> list[int]:
    base = i * SLOT + TAPE_OFF[tape]
    return [base + b for b in range(NBYTES)]


def scratch(i: int, s: int) -> int:
    assert 0 <= s < SCRATCH_N, f"scratch 越界 {s}"
    return i * SLOT + SCRATCH + s


class ByteBF(BF):
    """字节通道 32 位运算宏库。w 参数一律是 [b0,b1,b2,b3]（小端）。"""

    # ==================== 基础 ====================
    def iszero(self, x: int, f: int, t: int) -> "BF":
        """f = (x == 0) ? 1 : 0；x 保持；t 归零。O(x)。"""
        assert len({x, f, t}) == 3
        # 先复制再判断，让搬运循环只做加减和移动，便于 BF 解释器折叠。
        self.clear(t).clear(f)
        self.ncopy(x, t, f)
        self.setv(f, 1)
        self.loop(t).clear(t).clear(f).endloop(t)
        return self

    def iszero_word(self, w: list[int], f: int, t: int, u: int) -> "BF":
        """f = 1 当且仅当 w 的 4 个字节全为 0。w 保持。"""
        self.setv(f, 1)
        for j in range(NBYTES):
            self.iszero(w[j], u, t)      # u = (w[j]==0)
            # f = f & u
            self.clear(t)
            self.move_val(f, t)          # t = f
            self.at(t).raw("[")
            self.dec(t)
            self.clear(f)
            self.ncopy(u, f, t)
            self.at(t).raw("]")
        return self

    def nonzero_flag(self, w: list[int], f: int, t: int, u: int) -> "BF":
        """f = 1 当且仅当 w 非 0。w 保持。"""
        self.iszero_word(w, f, t, u)
        self.clear(t)
        self.move_val(f, t)              # t = 原 f
        self.setv(f, 1)
        self.at(t).raw("[")
        self.dec(t)
        self.clear(f)
        self.at(t).raw("]")
        return self

    # ==================== 字节级 ====================
    def b_add(self, a: int, b: int) -> "BF":
        """a = (a + b) mod 256；b 被消耗。"""
        self.at(b).raw("[")
        self.dec(b)
        self.at(a).raw("+")
        self.at(b).raw("]")
        return self

    def b_sub(self, a: int, b: int) -> "BF":
        """a = (a - b) mod 256；b 被消耗。"""
        self.at(b).raw("[")
        self.dec(b)
        self.at(a).raw("-")
        self.at(b).raw("]")
        return self

    # ==================== 常量 ====================
    def w_set_const(self, w: list[int], val: int) -> "BF":
        val &= 0xFFFFFFFF
        for j in range(NBYTES):
            self.setv(w[j], (val >> (8 * j)) & 0xFF)
        return self

    def w_copy(self, dst: list[int], src: list[int], t: int) -> "BF":
        """dst = src（src 保持）。

        ## 临时格约束
        `t` 会被 `ncopy` 清零，且**不能等于 dst 或 src 的任何一个字节单元**。
        早期版本在 `@k` 形态里把 `SP` 传成了某个源/目标字节，导致
        `ncopy 需要三个不同地址` 断言失败。
        """
        allc = set(dst) | set(src)
        if t in allc:
            raise BFError(f"w_copy 的临时格 {t} 与 dst/src 冲突")
        for j in range(NBYTES):
            self.clear(dst[j])
        for j in range(NBYTES):
            self.ncopy(src[j], dst[j], t)
        return self

    # ==================== 自增 / 自减 ====================
    def w_inc(self, w: list[int], T: list[int]) -> "BF":
        """w += 1（模 2^32）。字节进位链。

        ## 关键陷阱（实测踩过）
        不能把同一个格既作进位标志又作循环条件 —— 内层赋值会覆盖外层判据，
        导致进位在 1~2 字节后丢失。必须**串行展开**（字节数固定为 4）：

            b0 += 1 ; c = iszero(b0)
            if c { b1 += 1 ; c = iszero(b1) } else c = 0
            if c { b2 += 1 ; c = iszero(b2) } else c = 0
            if c { b3 += 1 }
        """
        c, t, u = T[0], T[1], T[2]
        self.clear(c)
        self.inc(w[0])
        self.iszero(w[0], c, t)
        for j in range(1, NBYTES):
            self.clear(u)
            self.ncopy(c, u, t)          # u = c（c 保持）
            self.at(u).raw("[")
            self.dec(u)
            self.inc(w[j])
            self.iszero(w[j], c, t)
            self.at(u).raw("]")
        self.clear(c)
        self.clear(t)
        self.clear(u)
        return self

    def w_dec(self, w: list[int], T: list[int]) -> "BF":
        """w -= 1（模 2^32）。字节借位链（与 w_inc 同构）。"""

        def borrow_of(byte_addr: int) -> None:
            self.clear(t)
            self.ncopy(byte_addr, t, u)
            self.inc(t)
            self.iszero(t, c, u)
            self.clear(t)

        c, t, u = T[0], T[1], T[2]
        self.clear(c)
        self.dec(w[0])
        borrow_of(w[0])
        for j in range(1, NBYTES):
            self.clear(u)
            self.ncopy(c, u, t)
            self.at(u).raw("[")
            self.dec(u)
            self.dec(w[j])
            borrow_of(w[j])
            self.at(u).raw("]")
        self.clear(c)
        self.clear(t)
        self.clear(u)
        return self

    def lt_const(self, a: int, d: int, out: int, T: list[int]) -> "BF":
        """out = (a < d) ? 1 : 0，d 为编译期常量（0..255）。a 保持。O(256)。

        ## 临时格约束
        本宏会清空 T[0]、T[1]、T[2]，并且清空 out。
        因此 `out` 绝不能出现在 `T` 里，`a` 也不能。
        """
        assert out not in T, "lt_const 的 out 不能出现在临时格表里（会被清空）"
        assert a not in T, "lt_const 的 a 不能出现在临时格表里"
        assert len(T) >= 4 and len({T[0], T[1], T[2], T[3]}) == 4
        u, v, wf, h = T[0], T[1], T[2], T[3]
        self.clear(out)
        self.clear(u)
        self.ncopy(a, u, h)               # u = a
        self.clear(v)
        self.add(v, d & 0xFF)             # v = d
        self.at(v).raw("[")
        self.dec(v)
        self.iszero(u, wf, h)             # wf = (u == 0)
        self.at(wf).raw("[")
        self.dec(wf)
        self.setv(out, 1)
        self.at(wf).raw("]")
        self.dec(u)
        self.at(v).raw("]")
        self.clear(u)
        self.clear(v)
        self.clear(wf)
        self.clear(h)
        return self

    # ==================== 与常量比较 ====================
    def ge_const(self, a: int, k: int, out: int, T: list[int]) -> "BF":
        """out = (a >= k) ? 1 : 0，k 为编译期常量（0..255）。a 保持。O(256)。

        等价于 `NOT (a < k)`。本宏清空 out 与 T[0..3]。
        """
        assert out not in T and a not in T and len(T) >= 4
        if T[1:3] == [T[0] + 1, T[0] + 2]:
            u, flag, join, count = T[:4]
            self.setv(out, 1).clear(u).clear(flag)
            self.ncopy(a, u, flag).setv(count, k)
            self.decrement_pair(u, flag, join, count, out, 0)
            self.clear(u)
            return self
        u, v, wf, h = T[0], T[1], T[2], T[3]
        self.clear(out)
        self.clear(u)
        self.ncopy(a, u, h)               # u = a
        self.clear(v)
        self.add(v, k & 0xFF)             # v = k
        self.at(v).raw("[")
        self.dec(v)
        self.iszero(u, wf, h)             # wf = (u == 0)
        self.at(wf).raw("[")
        self.dec(wf)
        self.setv(out, 1)                 # u 先到 0 ⇒ a < k
        self.at(wf).raw("]")
        self.dec(u)
        self.at(v).raw("]")
        # 取反：out = 1 - out
        self.clear(h)
        self.move_val(out, h)
        self.setv(out, 1)
        self.at(h).raw("[")
        self.dec(h)
        self.clear(out)
        self.at(h).raw("]")
        self.clear(u)
        self.clear(v)
        self.clear(wf)
        self.clear(h)
        return self

    # ==================== 32 位常量加 ====================
    def w_add_const(self, w: list[int], val: int, T: list[int]) -> "BF":
        """w = (w + val) mod 2^32（编译期常量）。

        ## 实现：按「字节常量 + 进位」逐字节处理，进位用已验证的 ge_const

        单字节：`new = (old + cb + cin) mod 256`，溢出 ⟺ `old + cb + cin >= 256`。
        令 `k = 256 - cb`：
            cin == 0  ⇒  溢出 ⟺ old >= k        （cb != 0）
            cin == 1  ⇒  溢出 ⟺ old >= k - 1
        cb == 0 时：溢出 ⟺ (old == 255 且 cin == 1)。

        ## 为什么不用「新值 < 旧值」判溢出
        实测踩过：`old=0xFF, cb=0xFF, cin=1` 时 `new = 0xFF = old`，
        `new < old` 为假但**确实溢出**，于是进位丢失：
        `0xFFFFFFFF + 0xFFFFFFFF` 得到 `0xFFFEFFFE` 而非 `0xFFFFFFFE`。

        ## 临时格（T 需 10 个）
        T[0..3]=ge_const 用；T[4]=cin 副本；T[5]=进位；T[6]=g0；T[7]=g1；
        T[8]=ovf；T[9]=mux 临时
        """
        val &= 0xFFFFFFFF
        cin, ctmp, g0, g1, ovf, mx = T[5], T[4], T[6], T[7], T[8], T[9]
        self.clear(cin)
        for j in range(NBYTES):
            cb = (val >> (8 * j)) & 0xFF
            self.clear(ctmp)
            self.ncopy(cin, ctmp, T[0])          # ctmp = cin（保持 cin）
            if cb == 0:
                self.ge_const(w[j], 255, g1, [T[0], T[1], T[2], T[3]])
                self.clear(g0)
            else:
                k = 256 - cb
                self.ge_const(w[j], k, g0, [T[0], T[1], T[2], T[3]])
                self.ge_const(w[j], k - 1, g1, [T[0], T[1], T[2], T[3]])
            # 执行加法：w[j] += cb + cin
            self.add(w[j], cb)
            self.b_add(w[j], cin)
            # ovf = ctmp ? g1 : g0
            self.clear(ovf)
            self.clear(mx)
            self.ncopy(ctmp, mx, T[0])
            self.at(mx).raw("[")
            self.dec(mx)
            self.ncopy(g1, ovf, T[0])
            self.at(mx).raw("]")
            self.clear(mx)
            self.ncopy(ctmp, mx, T[0])
            self.clear(T[0])
            self.move_val(mx, T[0])              # T[0] = ctmp
            self.setv(mx, 1)
            self.at(T[0]).raw("[")
            self.dec(T[0])
            self.clear(mx)                       # ctmp==1 ⇒ mx=0
            self.at(T[0]).raw("]")
            self.at(mx).raw("[")
            self.dec(mx)
            self.ncopy(g0, ovf, T[0])
            self.at(mx).raw("]")
            self.clear(cin)
            self.move_val(ovf, cin)
        self.clear(cin)                          # 最高字节进位丢弃
        for t in T:
            self.clear(t)
        return self

