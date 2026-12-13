#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools/bfasm_bytes.py —— 「0/1 位组」与「8 位字节值」互转（I/O 用）。

从 `bfasm.py` 拆出，因为这一组宏最容易写错，必须独立验证。

## 核心想法：奇偶 = 交换

要把一个 0..255 的数 `x` 反复 `divmod(x,2)` 分解成 8 个 bit，BF 里的难点是
**判断奇偶**。

技巧：用两格 `p`、`q`，恒保持 **恰好一个是 1**（初始 `p=1,q=0`）。
每 `x -= 1` 一次，就把 `p`、`q` **交换**一次。交换在 BF 里只要三格、
**不需要任何条件分支**：

    p[ q+ p- t+ ]   q[ p+ q- ]   t[ q+ t- ]

因为「恰好一个是 1」，交换 `(1,0)↔(0,1)` 就等于**取反**。

约定 `p=1` 表示「目前减了偶数次」。于是：

- 循环结束后 `p=1` ⟺ `x` 是偶数 ⟹ `bit0 = 1 - p`
- 每完成一对（即 `p` 变为 1 时）`half += 1`，循环结束 `half = x >> 1`

一次遍历同时得到 `x & 1` 和 `x >> 1`，无分支，代价 O(x)（x ≤ 255，是常数）。

## 代价说明

输入一个字节需要 O(255) 次内层迭代 —— 是**常数**（与磁带位置无关），
在 RV32I 后端里每个字符 I/O 只用一次，完全可接受。
"""

from __future__ import annotations


class ByteMixin:
    """混入 `BF`（见 bfasm.py）使用。"""

    # ---------------- 条件执行（无分支） ----------------
    def if_bit(self, f: int, body, h1: int, h2: int) -> "BF":
        """f ∈ {0,1}：f==1 时执行 body()。**f 保持**，h1、h2 归零。

        复制 f 到 h1，再以 h1 为循环条件执行一次 body。
        """
        self.clear(h1)
        self.clear(h2)
        self.ncopy(f, h1, h2)          # h1 = f，f 保持
        self.at(h1).raw("[")
        self.dec(h1)                   # 让循环体只跑一次
        body()
        self.at(h1).raw("]")
        self.clear(h2)
        return self

    def if_bit_else(self, f: int, then_body, else_body,
                    h1: int, h2: int) -> "BF":
        """f ∈ {0,1}：f==1 执行 then_body，否则 else_body。f 保持。"""
        self.clear(h1)
        self.clear(h2)
        self.ncopy(f, h1, h2)          # h1 = f
        self.setv(h2, 1)               # h2 = 1
        self.at(h1).raw("[")
        self.dec(h1)
        self.clear(h2)                 # f==1 → h2=0
        then_body()
        self.at(h1).raw("]")
        self.at(h2).raw("[")
        self.dec(h2)
        else_body()
        self.at(h2).raw("]")
        return self

    # ---------------- 组装：位 → 字节 ----------------
    def bits_to_byte(self, w: list[int], out: int, h1: int, h2: int) -> "BF":
        """out = Σ w[i]·2^i（w 保持，取 8 位）。"""
        self.clear(out)
        for i in range(8):
            self.if_bit(w[i], lambda i=i: self.add(out, 1 << i), h1, h2)
        return self

    # ---------------- 分解：字节 → 位 ----------------
    def byte_to_bits(self, src: int, w: list[int],
                     n: int, p: int, q: int, half: int,
                     h1: int, h2: int) -> "BF":
        """把 src 的低 8 位分解到 w[0..7]（LSB 在 w[0]）；src 保持。

        n / p / q / half / h1 / h2 均为调用方提供的空闲格。
        """
        for i in range(8):
            self.clear(w[i])
        self.clear(n)
        self.ncopy(src, n, h1)             # n = src

        for i in range(8):
            self.clear(p)
            self.clear(q)
            self.clear(half)
            self.setv(p, 1)                # (p,q) = (1,0)  表示偶数次
            self.at(n).raw("[")
            self.dec(n)
            # ---- swap(p, q) ----
            self.clear(h1)
            self.move_val(p, h1)           # h1 = p ; p = 0
            self.move_val(q, p)            # p = q ; q = 0
            self.move_val(h1, q)           # q = h1
            # ---- p==1 说明减了偶数次，完成了一对 → half += 1 ----
            self.if_bit(p, lambda: self.inc(half), h1, h2)
            self.at(n).raw("]")

            # 位 = 1 - p   （p=1 时为偶数，最低位是 0）
            self.if_bit_else(
                p,
                lambda: None,                       # p==1 → bit = 0
                lambda i=i: self.setv(w[i], 1),      # p==0 → bit = 1
                h1, h2)

            # 下一轮：n = half
            self.clear(n)
            self.move_val(half, n)
        return self
