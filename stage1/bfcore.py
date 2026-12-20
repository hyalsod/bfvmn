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


# 单字节重复串（add/at 等热路径高频使用）
_PLUS = [b"+" * i for i in range(129)]
_MINUS = [b"-" * i for i in range(128)]
_PLUS_S = ["+" * i for i in range(129)]
_MINUS_S = ["-" * i for i in range(128)]


class BF:
    """Brainfuck 代码缓冲 + 绝对磁头位置追踪。

    两套内部缓冲，对外行为一致：

    - **普通模式**（无 sink）：输出累积进 `bytearray`，而不是「字符串碎片
      列表」—— 上千万次 `_emit` 不会制造上千万个 Python 对象。`code()`
      再解码成 str（仅测试/小输出用）。
    - **流式模式**（传入 sink）：用短字符串列表攒到 `chunk_size`（默认
      1 MiB），一次 join+encode 后交给 sink（如流式 LZMA 压缩器）并清空。
      全程不保留完整 BF 文本，峰值内存只与块大小和压缩器状态有关；热路径
      就是 `list.append`，比普通模式还快。

    sink 必须同步消费传入的 bytes；`flush()` 把最后不足一块的部分送出。
    """

    def __init__(self, strict: bool = True, sink=None,
                 chunk_size: int = 1 << 20):
        self._stream = sink is not None
        self._sink = sink
        self._chunk_size = chunk_size
        if self._stream:
            self._parts: list[str] = []
            self._pending = 0
            self._emit = self._emit_stream
        else:
            self._buf = bytearray()
            self._enc_cache: dict[str, bytes] = {}
            self._move_cache: dict[int, bytes] = {}
            self._emit = self._emit_buf
        self.pos = 0
        self.strict = strict
        # 编译解释模式的可选输出预览：只记录每段开头 limit 个字符，
        # 正常编译时 _preview_left 恒为 0，热路径只多一次属性判断。
        self._preview_left = 0
        self._preview_parts: list[str] = []
        self.max_addr = 0
        self.n_cmds = 0          # 已输出的指令字节数（流式时含已 flush 的块）

    # ---------------- 输出 ----------------
    def begin_preview(self, limit: int) -> None:
        """开始记录接下来输出的前 limit 个 BF 字符（供编译解释使用）。"""
        self._preview_left = limit
        self._preview_parts = []

    def end_preview(self) -> str:
        """结束预览记录并返回已截取的 BF 片段。"""
        parts = self._preview_parts
        self._preview_left = 0
        self._preview_parts = []
        return "".join(parts)

    def _observe(self, s: str) -> None:
        left = self._preview_left
        if left <= 0 or not s:
            return
        if len(s) <= left:
            self._preview_parts.append(s)
            self._preview_left = left - len(s)
        else:
            self._preview_parts.append(s[:left])
            self._preview_left = 0

    def code_bytes(self) -> bytes:
        if self._stream:
            raise BFError("流式输出模式不能取完整 code，请使用 flush()")
        return bytes(self._buf)

    def code(self) -> str:
        return self.code_bytes().decode("ascii")

    def _flush_stream(self) -> None:
        if self._parts:
            data = "".join(self._parts).encode("ascii")
            self._parts.clear()
            self.n_cmds += self._pending
            self._pending = 0
            self._sink(data)

    def flush(self) -> None:
        """流式模式下把缓冲区剩余部分交给 sink；可重复调用。"""
        if self._stream:
            self._flush_stream()

    def stream_mark(self) -> tuple[int, int, int]:
        """标记当前流式输出位置，供 stream_fragment() 使用。"""
        return self.n_cmds, self._pending, len(self._parts)

    def stream_fragment(self, mark: tuple[int, int, int]) -> str:
        """取仍在缓冲区里的片段，忽略已 flush 或太短的片段。"""
        flushed, pending, index = mark
        if flushed != self.n_cmds or self._pending - pending < 64:
            return ""
        return "".join(self._parts[index:])

    def __str__(self) -> str:
        return self.code()

    def __len__(self) -> int:
        return self.n_cmds + self._pending if self._stream else len(self._buf)

    def _emit_stream(self, s: str) -> None:
        if s:
            if self._preview_left > 0:
                self._observe(s)
            self._parts.append(s)
            self._pending += len(s)
            if self._pending >= self._chunk_size:
                self._flush_stream()

    def _emit_buf(self, s: str) -> None:
        if not s:
            return
        if self._preview_left > 0:
            self._observe(s)
        b = self._enc_cache.get(s)
        if b is None:
            b = s.encode("ascii")
            self._enc_cache[s] = b
        self._buf.extend(b)
        self.n_cmds += len(b)

    # ---------------- 基础 ----------------
    def raw(self, s: str) -> "BF":
        # raw() is the hottest primitive during stage1 lowering. In streaming
        # mode, append here directly so every tiny BF fragment avoids another
        # Python method call through the dynamically bound _emit callback.
        if self._stream:
            if s:
                left = self._preview_left
                if left > 0:
                    self._observe(s)
                self._parts.append(s)
                pending = self._pending + len(s)
                self._pending = pending
                if pending >= self._chunk_size:
                    self._flush_stream()
        else:
            self._emit(s)
        return self

    def at(self, p: int) -> "BF":
        """把磁头移到绝对位置 p。"""
        if p < 0:
            raise BFError(f"磁头移到负地址 {p}")
        d = p - self.pos
        if d > 0:
            if self._preview_left > 0:
                self._observe(">" * d)
            if self._stream:
                self._parts.append(">" * d)
                self._pending += d
                if self._pending >= self._chunk_size:
                    self._flush_stream()
            else:
                mv = self._move_cache.get(d)
                if mv is None:
                    mv = b">" * d
                    self._move_cache[d] = mv
                self._buf.extend(mv)
                self.n_cmds += d
            if p > self.max_addr:
                self.max_addr = p
        elif d < 0:
            n = -d
            if self._preview_left > 0:
                self._observe("<" * n)
            if self._stream:
                self._parts.append("<" * n)
                self._pending += n
                if self._pending >= self._chunk_size:
                    self._flush_stream()
            else:
                mv = self._move_cache.get(d)
                if mv is None:
                    mv = b"<" * n
                    self._move_cache[d] = mv
                self._buf.extend(mv)
                self.n_cmds += n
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
        if n <= 128:
            if self._stream:
                self._emit(_PLUS_S[n])
            else:
                if self._preview_left > 0:
                    self._observe(_PLUS_S[n])
                self._buf.extend(_PLUS[n])
                self.n_cmds += n
        else:
            k = 256 - n
            if self._stream:
                self._emit(_MINUS_S[k])
            else:
                if self._preview_left > 0:
                    self._observe(_MINUS_S[k])
                self._buf.extend(_MINUS[k])
                self.n_cmds += k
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

    def decrement_pair(self, left: int, flag: int, join: int, right: int,
                       exhausted: int, result: int) -> "BF":
        """Subtract right from left until a byte is exhausted.

        The two brackets converge at a zero byte beside left, so the
        nonzero test leaves left in place. Requires consecutive left, flag
        and join cells. The result is set only if right outlasts left.
        """
        assert (flag, join) == (left + 1, left + 2)
        self.clear(join)
        self.loop(right).dec(right).setv(flag, 1)
        self.loop(left).dec(left).clear(flag).endloop(flag)
        self.at(join).raw("[")
        self.pos = flag
        self.clear(flag).clear(right).setv(exhausted, result).endloop(join)
        self.endloop(right)
        return self

    def halve_byte(self, value: int, flag: int, join: int, half: int,
                   odd: int) -> "BF":
        """Consume a byte two units at a time, leaving its quotient and remainder."""
        assert (flag, join) == (value + 1, value + 2)
        self.clear(join).clear(half).clear(odd)
        self.loop(value).dec(value).setv(flag, 1)
        self.loop(value).dec(value).inc(half).clear(flag).endloop(flag)
        self.at(join).raw("[")
        self.pos = flag
        self.clear(flag).inc(odd).endloop(join)
        self.endloop(value)
        return self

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
