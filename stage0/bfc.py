#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage0/bfc.py —— Brainfuck 压缩格式（.bfc）的编码器。

格式：**[RLE 中间层] + LZ4 整体压缩**，两层都在内存里完成。

    文件头（24 字节）
      'B' 'F' 'C' 0x02            魔数 + 版本
      u32  reserved (=0)          保留
      u64  uncompressed_bytes     LZ4 解压后的字节数（= RLE 中间层长度）
      u64  original_bytes         原始 .bf 文本的长度
    数据段
      LZ4 block（LZ4_compress_default，不带长度前缀，长度由头部给）

为什么分两层：

  BF 指令流有极长且高度重复的游程（实测 md5.bf 里 '<' 和 '>' 各占 48.5%，
  游程平均 30.6 字节、最长 4280）。LZ4 对这种「同一个字节重复几千次」的
  模式要先切成多个 64KB block 的 match，效率不高；先用 RLE 把游程折叠成
  几字节的描述，LZ4 面对的输入从 264MB 降到 14MB，压缩率再提升约 3.7 倍。
  实测 md5.bf：纯 LZ4 = 0.911%，RLE + LZ4 = 0.243%。

RLE 中间层的记录格式见 _encode_rle；解码在 C 里（bf_run 直接执行 .bfc）。

关键约束：**压缩全程不落盘**。中间态（RLE 缓冲、LZ4 输出）都在内存里，
避免出现「为了压一个文件先写一遍几百 MB 临时文件」这种荒谬行为。
"""

from __future__ import annotations

import struct
from pathlib import Path

MAGIC = b"BFC"
VERSION = 0x02
HEADER_SIZE = 24

# --- RLE 中间层（与 stage0/bf_run.c 的 BfcReader 严格对应） ---

K_LITERAL = 0x00   # 后跟 (n+1) 个原样字节
K_RUN = 0x40       # 后跟 1 字节 v，重复 (n+1) 次
K_LONG = 0x80      # 后跟 u32 LE 次数 + 1 字节 v
K_SKIP = 0xC0      # 后跟 (n+1) 个可丢弃字节（注释/空白）

SHORT_MAX = 64
MIN_RUN = 2

CMDS = frozenset(b"+-<>[].,")


def _emit_literal(out: bytearray, buf: bytearray) -> None:
    """把攒下的指令按 LITERAL 记录写出（每批最多 SHORT_MAX）。"""
    i = 0
    n = len(buf)
    while i < n:
        chunk = min(SHORT_MAX, n - i)
        out.append(K_LITERAL | (chunk - 1))
        out += buf[i:i + chunk]
        i += chunk
    buf.clear()


def _emit_skip(out: bytearray, data: bytes, start: int, end: int) -> None:
    """把一段非指令字符按 SKIP 记录写出（解码时丢弃）。"""
    i = start
    while i < end:
        chunk = min(SHORT_MAX, end - i)
        out.append(K_SKIP | (chunk - 1))
        out += data[i:i + chunk]
        i += chunk


def encode_rle(data: bytes) -> bytes:
    """把 BF 文本编成 RLE 中间层（不含任何文件头）。"""
    out = bytearray()
    lit = bytearray()
    n = len(data)
    i = 0

    while i < n:
        ch = data[i]

        if ch not in CMDS:
            _emit_literal(out, lit)
            j = i + 1
            while j < n and data[j] not in CMDS:
                j += 1
            _emit_skip(out, data, i, j)
            i = j
            continue

        j = i + 1
        while j < n and data[j] == ch:
            j += 1
        run = j - i

        if run >= MIN_RUN:
            _emit_literal(out, lit)
            if run <= SHORT_MAX:
                out.append(K_RUN | (run - 1))
                out.append(ch)
            else:
                out.append(K_LONG)
                out += struct.pack("<I", run)
                out.append(ch)
        else:
            lit.append(ch)
            if len(lit) >= SHORT_MAX:
                _emit_literal(out, lit)
        i = j

    _emit_literal(out, lit)
    return bytes(out)


def decode_rle(rle: bytes, want_original: int | None = None) -> bytes:
    """把 RLE 中间层解回 BF 文本（供校验/测试用）。

    want_original 给出时校验解出的长度是否与原始文本一致
    （SKIP 段不产出，所以要单独计数）。
    """
    out = bytearray()
    skipped = 0
    i = 0
    n = len(rle)
    while i < n:
        ctl = rle[i]
        i += 1
        kind = ctl & 0xC0
        low = (ctl & 0x3F) + 1
        if kind == K_LITERAL:
            if i + low > n:
                raise ValueError("truncated LITERAL")
            out += rle[i:i + low]
            i += low
        elif kind == K_RUN:
            if i + 1 > n:
                raise ValueError("truncated RUN")
            out += bytes([rle[i]]) * low
            i += 1
        elif kind == K_LONG:
            if i + 5 > n:
                raise ValueError("truncated LONG_RUN")
            cnt = struct.unpack("<I", rle[i:i + 4])[0]
            i += 4
            if cnt == 0:
                raise ValueError("zero-length LONG_RUN")
            out += bytes([rle[i]]) * cnt
            i += 1
        elif kind == K_SKIP:
            if i + low > n:
                raise ValueError("truncated SKIP")
            i += low
            skipped += low
        else:  # pragma: no cover
            raise ValueError("bad control byte")

    if want_original is not None and len(out) + skipped != want_original:
        raise ValueError(
            f"length mismatch: header {want_original}, decoded {len(out) + skipped}")
    return bytes(out)


def _lz4():
    """延迟导入 lz4；缺失时给出可执行的提示。"""
    try:
        import lz4.block  # noqa: F401
        return lz4.block
    except ImportError:
        raise SystemExit(
            "需要 lz4 模块：pip install lz4\n"
            "（只用于生成 .bfc；bf_run 执行 .bfc 不需要 Python）")


def compress_bytes(data: bytes) -> bytes:
    """BF 文本 -> 完整 .bfc 字节串。全程内存操作。"""
    lb = _lz4()
    rle = encode_rle(data)                       # 第一层：RLE（内存）
    payload = lb.compress(rle, store_size=False)  # 第二层：LZ4（内存）
    header = (MAGIC + bytes([VERSION]) + b"\x00" * 4 +
              struct.pack("<Q", len(rle)) + struct.pack("<Q", len(data)))
    assert len(header) == HEADER_SIZE
    return header + payload


def looks_like_bfc(blob: bytes) -> bool:
    """按魔数判断是不是 .bfc（不看扩展名）。"""
    return len(blob) >= HEADER_SIZE and blob[:4] == MAGIC + bytes([VERSION])


def decode(blob: bytes) -> tuple[bytes, int]:
    """完整解一份 .bfc，返回 (BF 文本, 指令总数)。供校验/测试用。"""
    if len(blob) < HEADER_SIZE or blob[:3] != MAGIC:
        raise ValueError("not a .bfc file")
    if blob[3] != VERSION:
        raise ValueError(f"unsupported .bfc version {blob[3]}")
    rle_len = struct.unpack("<Q", blob[8:16])[0]
    orig_len = struct.unpack("<Q", blob[16:24])[0]

    lb = _lz4()
    payload = blob[HEADER_SIZE:]
    try:
        rle = lb.decompress(payload, uncompressed_size=rle_len)
    except Exception as exc:  # lz4 抛的异常类型随版本变化
        raise ValueError(f"corrupt .bfc payload: {exc}")

    text = decode_rle(rle, want_original=orig_len)
    return text, sum(1 for b in text if b in CMDS)


def compress_file(src: Path, dst: Path) -> tuple[int, int]:
    """把 src(.bf) 压成 dst(.bfc)。返回 (原始字节数, 压缩后字节数)。"""
    data = src.read_bytes()
    blob = compress_bytes(data)
    dst.write_bytes(blob)
    return len(data), len(blob)


def main(argv: list[str]) -> int:
    import argparse
    import sys

    ap = argparse.ArgumentParser(description="把 .bf 压缩成 .bfc（RLE + LZ4）")
    ap.add_argument("source", help="输入的 .bf 文件")
    ap.add_argument("-o", "--output", help="输出 .bfc（默认同名换扩展名）")
    ap.add_argument("--verify", action="store_true",
                    help="编码后解码回来比对，确认无损")
    args = ap.parse_args(argv)

    src = Path(args.source)
    if not src.exists():
        print(f"找不到 {src}", file=sys.stderr)
        return 2
    dst = Path(args.output) if args.output else src.with_suffix(".bfc")

    raw, comp = compress_file(src, dst)
    ratio = (comp / raw * 100.0) if raw else 0.0
    print(f"{src} -> {dst}")
    print(f"  {raw} 字节 -> {comp} 字节  ({ratio:.3f}%"
          f"{f', x{raw / comp:.1f}' if comp else ''})")

    if args.verify:
        back, _ = decode(dst.read_bytes())
        want = bytes(b for b in src.read_bytes() if b in CMDS)
        got = bytes(b for b in back if b in CMDS)
        ok = got == want
        print("  verify:", "OK (指令流一致)" if ok else "MISMATCH")
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(__import__("sys").argv[1:]))
