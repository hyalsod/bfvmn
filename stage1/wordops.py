#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage1/wordops.py —— 通用 32 位运算（两个**运行时**操作数）。

`bytebf.py` 只提供了「与编译期常量运算」的宏。编译 RV32I 时大量指令需要
`dst = dst OP src`（两个操作数都是寄存器，即运行时值），所以需要这一层。

## 为什么通用运算比常量运算贵，但仍然可接受

BF 的 cell 是 8 位（0..255）。任何「搬动一个值 v」的操作代价都是 O(v)，
所以单字节运算的代价下界约 1000~5000 步。32 位 = 4 字节，一次通用加法
约 40 000 步。这是 BF 表达力的物理下界，不是实现缺陷。

## 精确的字节进位（本项目踩过坑）

`a + b >= 256` 的判定**不能**简单用「结果 < 原值」：
反例 `a = 0xFF, b = 0xFF, cin = 1` 时结果 `0xFF`，`0xFF < 0xFF` 为假，
但确实溢出。正确做法是**拆成两步各自判进位**再相或：

    carry1 = (a + b) < a          # 与「结果 < 原值」等价，对 b 单向成立
    carry2 = (mid + cin) < mid
    cout   = carry1 | carry2

这个恒等式对任意 a、b ∈ 0..255 都成立（证明见下方注释）。
"""

from __future__ import annotations

from bfcore import BF

NBYTES = 4


class WordOpsMixin:
    """混入 bytebf.ByteBF 使用。w 参数为 [b0,b1,b2,b3]（小端）。"""

    # ==================== 运行时字节比较 ====================
    def lt_var(self, a: int, b: int, out: int, T: list[int]) -> "BF":
        """out = (a < b) ? 1 : 0，a、b 都是运行时字节值。O(256)。两者都保持。

        做法：把 a、b 复制到 ua、ub，然后
            ub[ ub- ; 若 ua==0 则 out=1 ; ua- ]
        当 a < b 时，第 a+1 轮 ub 仍非 0，此时 ua 已到 0 → 置 1 ✓
        当 a == b 时，最后一轮 ub 减到 0，检查 ua：此时 ua = a-(b-1) = 1 ≠ 0 → 不置位 ✓
        当 a > b 时，ua 始终 > 0 → 不置位 ✓
        """
        assert out not in T and len(T) >= 4
        ua, ub, wf, h = T[0], T[1], T[2], T[3]
        self.clear(out)
        self.clear(ua)
        self.ncopy(a, ua, h)
        self.clear(ub)
        self.ncopy(b, ub, h)
        self.at(ub).raw("[")
        self.dec(ub)
        self.iszero(ua, wf, h)
        self.at(wf).raw("[")
        self.dec(wf)
        self.setv(out, 1)
        self.at(wf).raw("]")
        self.dec(ua)
        self.at(ub).raw("]")
        self.clear(ua)
        self.clear(ub)
        self.clear(wf)
        self.clear(h)
        return self

    # ==================== 32 位通用加 / 减 ====================
    def w_add_var(self, dst: list[int], src: list[int], T: list[int],
                  keep_src: bool = True) -> "BF":
        """dst = (dst + src) mod 2^32。src 按 keep_src 决定是否保持。

        ## 进位证明
        对 a、b ∈ 0..255，令 t = (a+b) mod 256。
          - 若 a+b < 256：t = a+b > a（因 b ≥ 1）⇒ t < a 为假 ✓ 无进位
          - 若 a+b ≥ 256：t = a+b-256。因 b ≤ 255 ⇒ t = a+b-256 ≤ a-1 < a
            （b=0 时 a+b=a 不走此分支）⇒ t < a 为真 ✓ 有进位
        所以 `carry = (t < a)` 在「加 b」这一步是精确的。
        再单独对 cin 做一次同样的判定，两者相或即得总进位。
        """
        cin = T[0]          # 进位输入/输出
        old = T[1]          # 加之前的字节值
        mid = T[2]          # 加完 src 之后、加 cin 之前的字节值
        c1 = T[3]           # 第一步进位
        c2 = T[4]           # 第二步进位
        c3 = T[5]           # 进位合并结果
        sp = T[6]           # 通用临时（ncopy 的 tmp，绝不与上面重叠）
        # lt_var 用 T[7..10]
        LT = T[7:11]

        self.clear(cin)
        for j in range(NBYTES):
            a = dst[j]
            b = src[j]
            # ---- 第一步：a += b，判 carry1 = (新 a < 旧 a) ----
            self.clear(old)
            self.ncopy(a, old, sp)
            if keep_src:
                self.clear(sp)
                self.ncopy(b, sp, c1)        # sp = b 的副本
                self.b_add(a, sp)            # a += b（sp 被消耗）
            else:
                self.b_add(a, b)
            self.lt_var(a, old, c1, LT)      # c1 = (a_new < a_old)
            # ---- 第二步：a += cin，判 carry2 ----
            self.clear(mid)
            self.ncopy(a, mid, sp)
            self.b_add(a, cin)               # a += cin（cin 被消耗）
            self.lt_var(a, mid, c2, LT)      # c2 = (a_new < a_mid)
            # ---- cout = c1 | c2 ----
            self.clear(c3)
            self.ncopy(c1, c3, sp)
            self.at(c2).raw("[")
            self.dec(c2)
            self.setv(c3, 1)
            self.at(c2).raw("]")
            self.clear(cin)
            self.move_val(c3, cin)
            self.clear(old)
            self.clear(mid)
            self.clear(c1)
            self.clear(c2)
            self.clear(sp)
        self.clear(cin)                     # 最高字节进位丢弃（模 2^32）
        for t in T:
            self.clear(t)
        return self

    def w_copy_keep(self, dst: list[int], src: list[int], T: list[int]) -> "BF":
        """dst = src（src 保持）。"""
        for j in range(NBYTES):
            self.clear(dst[j])
            self.ncopy(src[j], dst[j], T[0])
        return self

    # ==================== 常量移位 ====================
    def w_shl_const(self, w: list[int], n: int, T: list[int]) -> "BF":
        """w <<= n（n = 0..31），高位丢弃。字节通道下 = 字节内移位 + 跨字节搬位。

        做法：重复 n 次「左移 1 位」。
        """
        for _ in range(n & 31):
            self._shl1(w, T)
        return self

    def w_shr_const(self, w: list[int], n: int, T: list[int]) -> "BF":
        """w >>= n（逻辑右移）。"""
        for _ in range(n & 31):
            self._shr1(w, T, arith=False)
        return self

    def w_sar_const(self, w: list[int], n: int, T: list[int]) -> "BF":
        """w >>= n（算术右移，保留符号）。"""
        for _ in range(n & 31):
            self._shr1(w, T, arith=True)
        return self

    def _shl1(self, w: list[int], T: list[int]) -> "BF":
        """左移 1 位：每个字节 = (byte * 2) & 0xFF，并加上低字节的最高位。

        ## 关键 bug（实测踩过）
        `b_add(w[j], w[j])` 想表达「自己加自己」，但 `b_add` 会**消耗源**，
        而源与目标同格时生成的代码是 `[-+]` —— 净效果为 0，
        于是 `]` 永远看到非零，**死循环**（实测 shl 跑到 20 亿步不终止）。

        正确做法：先复制到临时格，再把副本加回自身。
        """
        carry = T[0]        # 从低字节移出的最高位（0/1）
        msb = T[1]
        dbl = T[2]          # 本字节的副本（用于 *2）
        self.clear(carry)
        for j in range(NBYTES):
            self._byte_msb(w[j], msb, T)      # msb = w[j] 的最高位（0/1）
            # ---- w[j] = (w[j] * 2 + carry) mod 256 ----
            self.clear(dbl)
            self.ncopy(w[j], dbl, T[3])       # dbl = w[j]
            self.b_add(w[j], dbl)             # w[j] = w[j] + dbl = 2*w[j]
            self.b_add(w[j], carry)           # 加上进位的 0/1（carry 被消耗）
            self.clear(carry)
            self.move_val(msb, carry)         # 本位最高位成为下一字节的进位
        self.clear(carry)
        self.clear(msb)
        self.clear(dbl)
        return self

    def _shr1(self, w: list[int], T: list[int], arith: bool) -> "BF":
        """右移 1 位。arith 时最高位由符号位填充。

        ## 处理顺序（关键）
        低字节要接收高字节移出的**最低位**，所以从高字节向低字节处理：
            for j from 3 downto 0:
                lsb_j = w[j] & 1                 # 先取（此时 w[j] 还没变）
                w[j] = w[j] / 2 + carry_in * 128 # carry_in 来自 j+1
                carry_out = lsb_j

        ## 符号位必须**一开始就备份**
        `w[3]` 在处理过程中会被修改，而 `sar` 最后要用原始的符号位填最高位。
        所以先算 `sign`，并且用一个**不与 `_byte_msb` 内部临时格冲突**的格保存。
        """
        cs = T[0]
        lsb = T[1]
        sign = T[2]
        save = T[10]     # 专门保存符号位，避开 _byte_msb/_byte_lsb 用的 T[5..9]
        self.clear(cs)
        self.clear(save)
        if arith:
            self._byte_msb(w[NBYTES - 1], sign, T)
            self.move_val(sign, save)               # save = 符号位
        for j in range(NBYTES - 1, -1, -1):
            self._byte_lsb(w[j], lsb, T)            # 先取最低位
            self._div2(w[j], T)                     # w[j] //= 2
            self.clear(T[3])
            self.ncopy(cs, T[3], T[4])
            self.at(T[3]).raw("[")
            self.dec(T[3])
            self.add(w[j], 128)
            self.at(T[3]).raw("]")
            self.clear(T[3])
            self.clear(cs)
            self.move_val(lsb, cs)
        self.clear(cs)
        if arith:
            self.clear(T[3])
            self.ncopy(save, T[3], T[4])
            self.at(T[3]).raw("[")
            self.dec(T[3])
            self.add(w[NBYTES - 1], 128)
            self.at(T[3]).raw("]")
            self.clear(T[3])
        self.clear(save)
        self.clear(sign)
        self.clear(lsb)
        return self

    def _byte_msb(self, a: int, out: int, T: list[int]) -> "BF":
        """out = a 的最高位（0/1）；a 保持。

        用 ge_const(a, 128) 判定 —— 代价 O(256) 常数。
        """
        self.ge_const(a, 128, out, [T[5], T[6], T[7], T[8]])
        return self

    def _byte_lsb(self, a: int, out: int, T: list[int]) -> "BF":
        """out = a 的最低位（0/1）；a 保持。

        用「互补交换」：n 递减，同时交换 (p,q)（恰好一个为 1）。
        递减 n 次后 p=1 ⟺ n 偶，故最低位 = q。
        """
        n, p, q, tmp = T[5], T[6], T[7], T[8]
        self.clear(n)
        self.ncopy(a, n, T[9])
        self.clear(p)
        self.clear(q)
        self.setv(p, 1)
        self.at(n).raw("[")
        self.dec(n)
        self.clear(tmp)
        self.move_val(p, tmp)
        self.move_val(q, p)
        self.move_val(tmp, q)
        self.at(n).raw("]")
        self.clear(out)
        self.move_val(q, out)
        self.clear(n)
        self.clear(p)
        self.clear(tmp)
        return self

    def _div2(self, a: int, T: list[int]) -> "BF":
        """a //= 2（就地）。O(a)，无分支。

        ## 为什么不用 `a[ a- a[ a- cnt+ ] ]`
        那种写法看起来对，但内层 `a[ a- cnt+ ]` 会**把 a 一直减到 0**，
        而不是只减一次 —— 实测 `div2(3)` 得到 2（应为 1）、`div2(200)` 得到 199。

        ## 正确做法：奇偶交换
        用两格 p、q 恒保持「恰好一个为 1」（初始 p=1,q=0）。每减 1 交换一次，
        于是 **p==1 ⟺ 已减次数为偶数**。在「减完第 2k 次」时 p 恰好回到 1，
        此时 cnt += 1，就把计数器变成了 floor(a/2)。

            while a: a -= 1 ; swap(p,q) ; if p: cnt += 1
        """
        n = a
        p, q, cnt, tmp = T[5], T[6], T[7], T[8]
        self.clear(p)
        self.clear(q)
        self.clear(cnt)
        self.setv(p, 1)                  # (p,q) = (1,0)
        self.at(n).raw("[")
        self.dec(n)
        # swap(p, q)
        self.clear(tmp)
        self.move_val(p, tmp)
        self.move_val(q, p)
        self.move_val(tmp, q)
        # if p: cnt += 1   （p 为 1 表示已减偶数次）
        self.clear(tmp)
        self.ncopy(p, tmp, T[9])
        self.at(tmp).raw("[")
        self.dec(tmp)
        self.inc(cnt)
        self.at(tmp).raw("]")
        self.clear(tmp)
        self.at(n).raw("]")
        self.clear(p)
        self.clear(q)
        self.clear(tmp)
        self.move_val(cnt, a)
        return self

    def w_mul_hi_var(self, a: list[int], b: list[int], out: list[int],
                     T: list[int]) -> "BF":
        """out = high32(a * b), unsigned. T needs 38 private byte cells.

        A:Q holds the 64-bit product under construction. Each round adds b
        to A when Q's low bit is set, then shifts the 65-bit carry:A:Q right.
        Inputs remain intact until the final copy, including when out aliases one.
        """
        assert len(T) >= 38
        q, acc, old, work = T[:4], T[4:8], T[8:12], T[12:34]
        carry, bit, count, low = T[34:38]
        self.w_copy(q, a, work[0])
        self.w_set_const(acc, 0)
        self.setv(count, 32)
        self.at(count).raw("[")
        self.dec(count)
        self.clear(carry)
        self._byte_lsb(q[0], bit, work[:10])
        self.at(bit).raw("[")
        self.dec(bit)
        self.w_copy(old, acc, work[0])
        self.w_add_var(acc, b, work, keep_src=True)
        self.w_lt_var(acc, old, old, work)
        self.move_val(old[0], carry)
        self.at(bit).raw("]")
        self._byte_lsb(acc[0], low, work[:10])
        self.w_shr_const(acc, 1, work)
        self.at(carry).raw("[")
        self.dec(carry)
        self.add(acc[3], 128)
        self.at(carry).raw("]")
        self.w_shr_const(q, 1, work)
        self.at(low).raw("[")
        self.dec(low)
        self.add(q[3], 128)
        self.at(low).raw("]")
        self.at(count).raw("]")
        self.w_copy(out, acc, work[0])
        for cell in T:
            self.clear(cell)
        return self

    def w_divmod_var(self, a: list[int], b: list[int], out: list[int],
                     T: list[int], remainder: bool = False) -> "BF":
        """Unsigned restoring division; T needs 42 private byte cells.

        The extra carry keeps the shifted remainder at 33 bits. For b == 0
        every quotient bit is set and the remainder is the original dividend.
        """
        assert len(T) >= 42
        q, rem, flag, work = T[:4], T[4:8], T[8:12], T[12:34]
        carry, bit, count, cond, neg_b = T[34], T[35], T[36], T[37], T[38:42]
        self.w_copy(q, a, work[0])
        self.w_set_const(rem, 0)
        self.w_copy(neg_b, b, work[0])
        for byte in neg_b:
            self.setv(work[0], 255)
            self.b_sub(work[0], byte)
            self.move_val(work[0], byte)
        self.w_inc(neg_b, work)
        self.setv(count, 32)
        self.at(count).raw("[")
        self.dec(count)
        self._byte_msb(q[3], bit, work[:10])
        self._byte_msb(rem[3], carry, work[:10])
        self.w_shl_const(q, 1, work)
        self.w_shl_const(rem, 1, work)
        self.at(bit).raw("[")
        self.dec(bit)
        self.inc(rem[0])
        self.at(bit).raw("]")
        self.w_lt_var(rem, b, flag, work)
        self.at(carry).raw("[")
        self.dec(carry)
        self.clear(flag[0])
        self.at(carry).raw("]")
        self.iszero(flag[0], cond, work[0])
        self.at(cond).raw("[")
        self.dec(cond)
        self.w_add_var(rem, neg_b, work, keep_src=True)
        self.inc(q[0])
        self.at(cond).raw("]")
        self.at(count).raw("]")
        self.w_copy(out, rem if remainder else q, work[0])
        for cell in T:
            self.clear(cell)
        return self
