#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Brainfuck code buffer with absolute head-position tracking (`BF`).

This module is shared by the byte-channel macro libraries (`bytebf.py`,
`wordops.py`, `runtimeops.py`) to avoid circular imports.

Why track an absolute head position: when generating BF code by hand or by
concatenating macro fragments, the most common bug is a wrong pointer
position. A missing `>` or an extra `<` still produces a runnable program but
corrupts the result, and it is hard to find by inspection. `BF` keeps `pos`
and routes every emitted operation through `at(p)`, so each macro starts and
ends at a known absolute cell. BF loops `[...]` are naturally position
balanced (entry and exit have the same pointer), so the bookkeeping stays
exact as long as each macro is correct.

The buffer has two modes with identical external behaviour:
- Buffered mode: output accumulates in a bytearray. `code()` decodes it to str
  for tests and small outputs.
- Streaming mode: short strings are collected up to `chunk_size` (default
  1 MiB), joined, encoded and passed to a sink (for example a streaming LZMA
  compressor), then cleared. The full BF text never lives in memory; the hot
  path is just `list.append`.
"""

from __future__ import annotations


class BFError(Exception):
    pass


# Repeated single-character strings (hot path in add/at).
_PLUS = [b"+" * i for i in range(129)]
_MINUS = [b"-" * i for i in range(128)]
_PLUS_S = ["+" * i for i in range(129)]
_MINUS_S = ["-" * i for i in range(128)]


class BF:
    """Brainfuck code buffer with absolute head-position tracking.

    Two internal buffers with identical external behaviour:
    - Buffered mode (no sink): output accumulates in a bytearray; `code()`
      decodes it to str.
    - Streaming mode (sink given): short strings are collected up to
      `chunk_size` (default 1 MiB), joined, encoded and handed to the sink,
      then cleared.

    sink must consume the bytes synchronously; `flush()` emits the trailing
    partial chunk.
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
        # Optional output preview for the compile-explainer: records the first
        # `limit` chars of a segment. During normal compilation _preview_left
        # stays 0, so the hot path only pays one attribute check.
        self._preview_left = 0
        self._preview_parts: list[str] = []
        self.max_addr = 0
        self.n_cmds = 0          # emitted instruction bytes (includes flushed chunks)

    # ---------------- Output ----------------
    def begin_preview(self, limit: int) -> None:
        """Start recording the first `limit` emitted BF chars (for the explainer)."""
        self._preview_left = limit
        self._preview_parts = []

    def end_preview(self) -> str:
        """Stop preview recording and return the captured BF fragment."""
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
        """In streaming mode, hand the remaining buffer to sink; idempotent."""
        if self._stream:
            self._flush_stream()

    def stream_mark(self) -> tuple[int, int, int]:
        """Mark the current stream position for stream_fragment()."""
        return self.n_cmds, self._pending, len(self._parts)

    def stream_fragment(self, mark: tuple[int, int, int]) -> str:
        """Return the still-buffered fragment, or "" if flushed or too short."""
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

    # ---------------- Basics ----------------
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
        """Move the head to absolute position p."""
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

    # ---------------- Cell operations ----------------
    def clear(self, p: int) -> "BF":
        return self.at(p).raw("[-]")

    def add(self, p: int, n: int) -> "BF":
        """cell p += n (mod 256; negative deltas emit `-`)."""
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

    # ---------------- Data movement ----------------
    def move_val(self, src: int, dst: int) -> "BF":
        """Destructive move: dst += src, src becomes 0."""
        if src == dst:
            return self
        self.at(src).raw("[")
        self.dec(src)
        self.at(dst).raw("+")
        self.at(src).raw("]")
        return self

    def ncopy(self, src: int, dst: int, tmp: int, *, subtract: bool = False) -> "BF":
        """Add or subtract src from dst, restoring src from a zero temporary.

        `tmp` is cleared on exit; never pass `dst` as `tmp` (dst would be
        cleared first). All three addresses must differ.
        """
        if src == dst or len({src, dst, tmp}) != 3:
            raise BFError("ncopy 需要三个不同地址")
        self.at(src).raw("[")
        self.dec(src)
        self.at(dst).raw("-" if subtract else "+")
        self.at(tmp).raw("+")
        self.at(src).raw("]")
        self.at(tmp).raw("[")
        self.dec(tmp)
        self.at(src).raw("+")
        self.at(tmp).raw("]")
        return self

    def copy2(self, src: int, d1: int, d2: int) -> "BF":
        """Copy src to d1 and d2, clearing src (three distinct addresses)."""
        if len({src, d1, d2}) != 3:
            raise BFError("copy2 需要三个不同地址")
        self.at(src).raw("[")
        self.dec(src)
        self.at(d1).raw("+")
        self.at(d2).raw("+")
        self.at(src).raw("]")
        return self
