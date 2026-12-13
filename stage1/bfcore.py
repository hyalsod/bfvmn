#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage1/bfcore.py —— Brainfuck 代码缓冲 + 绝对磁头位置追踪（`BF` 类）。

单独成文件，供 `bytebf.py` / `wordops.py` / `runtimeops.py`（4×8bit 字节通道
宏库）共同混入使用，避免循环导入。

## 为什么追踪「绝对磁头位置」

手写/拼接 BF 最容易犯的错是**磁头位置算错**：多一个 `>` 或少一个 `<`，程序
仍能跑但结果全错，极难调试。`BF` 维护 `pos`，所有生成操作都通过 `at(p)` 把
磁头移到绝对位置；宏结束时磁头位置是确定的。

BF 的 `[...]` 循环天然位置平衡（进入与离开时磁头相同），所以只要每个宏自己
写对，整体追踪就是精确的。
"""

from __future__ import annotations


class BFError(Exception):
    pass


class BF:
    """Brainfuck 代码缓冲 + 绝对磁头位置追踪。"""

    def __init__(self, strict: bool = True):
        self.parts: list[str] = []
        self.pos = 0
        self.strict = strict
        self.max_addr = 0
        self.n_cmds = 0          # 生成的指令字符数（用于成本统计）

    # ---------------- 输出 ----------------
    def code(self) -> str:
        return "".join(self.parts)

    def __str__(self) -> str:
        return self.code()

    def __len__(self) -> int:
        return sum(len(p) for p in self.parts)

    def _emit(self, s: str) -> None:
        if s:
            self.parts.append(s)
            self.n_cmds += len(s)

    # ---------------- 基础 ----------------
    def raw(self, s: str) -> "BF":
        self._emit(s)
        return self

    def at(self, p: int) -> "BF":
        """把磁头移到绝对位置 p。"""
        if p < 0:
            raise BFError(f"磁头移到负地址 {p}")
        d = p - self.pos
        if d > 0:
            self._emit(">" * d)
            if p > self.max_addr:
                self.max_addr = p
        elif d < 0:
            self._emit("<" * (-d))
        self.pos = p
        return self

    def move(self, d: int) -> "BF":
        return self.at(self.pos + d)

    # ---------------- 单元操作 ----------------
    def clear(self, p: int) -> "BF":
        return self.at(p).raw("[-]")

    def add(self, p: int, n: int) -> "BF":
        """cell p += n（模 256；负数走 `-`）。"""
        if n == 0:
            return self
        self.at(p)
        n &= 0xFF
        self._emit("+" * n if n <= 128 else "-" * (256 - n))
        return self

    def setv(self, p: int, n: int) -> "BF":
        self.clear(p)
        return self.add(p, n)

    def inc(self, p: int) -> "BF":
        return self.at(p).raw("+")

    def dec(self, p: int) -> "BF":
        return self.at(p).raw("-")

    def loop(self, p: int) -> "BF":
        return self.at(p).raw("[")

    def endloop(self, p: int) -> "BF":
        return self.at(p).raw("]")

    def input(self, p: int) -> "BF":
        return self.at(p).raw(",")

    def output(self, p: int) -> "BF":
        return self.at(p).raw(".")

    # ---------------- 数据移动 ----------------
    def move_val(self, src: int, dst: int) -> "BF":
        """破坏性移动：dst += src，src 归零。"""
        if src == dst:
            return self
        self.at(src).raw("[")
        self.dec(src)
        self.at(dst).raw("+")
        self.at(src).raw("]")
        return self

    def ncopy(self, src: int, dst: int, tmp: int) -> "BF":
        """非破坏复制：dst += src，src 不变，tmp 归零。

        ⚠ 结束时 `tmp` 被清零。**绝不能把 `dst` 当 `tmp` 传进来**，
        否则 `dst` 先被清掉 —— 这是本项目实际踩过的 bug。
        """
        if src == dst or len({src, dst, tmp}) != 3:
            raise BFError("ncopy 需要三个不同地址")
        self.at(src).raw("[")
        self.dec(src)
        self.at(dst).raw("+")
        self.at(tmp).raw("+")
        self.at(src).raw("]")
        self.at(tmp).raw("[")
        self.dec(tmp)
        self.at(src).raw("+")
        self.at(tmp).raw("]")
        return self

    def copy2(self, src: int, d1: int, d2: int) -> "BF":
        """src 同时复制到 d1、d2，src 归零（三者必须不同）。"""
        if len({src, d1, d2}) != 3:
            raise BFError("copy2 需要三个不同地址")
        self.at(src).raw("[")
        self.dec(src)
        self.at(d1).raw("+")
        self.at(d2).raw("+")
        self.at(src).raw("]")
        return self
