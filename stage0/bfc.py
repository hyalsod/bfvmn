#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage0/bfc.py —— Brainfuck 压缩格式（.bfc）的编码器。

格式：整份 BF 文本直接过一遍 LZ4。就这么简单。

    文件头（16 字节）
      'B' 'F' 'C' 0x03            魔数 + 版本
      u32  reserved (=0)          保留
      u64  original_bytes         解压后的 BF 文本字节数
    数据段
      LZ4 block（LZ4_compress_default，不带长度前缀，长度由头部给）

为什么不做游程编码：

  早先版本在 LZ4 前面加了一层 RLE，把 md5.bf 从 0.911% 压到 0.243%。
  但那层 RLE 是纯 Python 逐字节循环，压 276 MB 要 18 秒，而 LZ4 本身
  只要 0.03 秒 —— 慢 600 倍，只换来 3.7 倍的体积收益。对一个每次改代码
  都要跑的编译流程，这个交易不划算，所以去掉了。

  体积仍然好得离谱（见 README 实测表）：BF 指令流的冗余极高，LZ4 已经
  能压到 1% 以下。

压缩全程在内存里完成：不产生中间文件，也不会先写一份大的 .bf 再读回来。
"""

from __future__ import annotations

import struct
from pathlib import Path

MAGIC = b"BFC"
VERSION = 0x03
HEADER_SIZE = 16

CMDS = frozenset(b"+-<>[].,")


def _lz4():
    """延迟导入 lz4；缺失时给出可执行的提示。"""
    try:
        import lz4.block
        return lz4.block
    except ImportError:
        raise SystemExit(
            "需要 lz4 模块：pip install lz4\n"
            "（只用于生成 .bfc；bf_run 执行 .bfc 不需要 Python）")


def compress_bytes(data: bytes) -> bytes:
    """BF 文本 -> 完整 .bfc 字节串。全程内存操作。"""
    lb = _lz4()
    payload = lb.compress(data, store_size=False)
    header = (MAGIC + bytes([VERSION]) + b"\x00" * 4 +
              struct.pack("<Q", len(data)))
    assert len(header) == HEADER_SIZE
    return header + payload


def looks_like_bfc(blob: bytes) -> bool:
    """按魔数 + 版本判断是不是 .bfc（不看扩展名）。"""
    return len(blob) >= HEADER_SIZE and blob[:4] == MAGIC + bytes([VERSION])


def decode(blob: bytes) -> tuple[bytes, int]:
    """把 .bfc 解回 BF 文本。返回 (文本, 指令总数)。供校验/测试用。"""
    if len(blob) < HEADER_SIZE or blob[:3] != MAGIC:
        raise ValueError("not a .bfc file")
    if blob[3] != VERSION:
        raise ValueError(f"unsupported .bfc version {blob[3]}")
    want = struct.unpack("<Q", blob[8:16])[0]

    lb = _lz4()
    try:
        data = lb.decompress(blob[HEADER_SIZE:], uncompressed_size=want)
    except Exception as exc:  # lz4 抛的异常类型随版本变化
        raise ValueError(f"corrupt .bfc payload: {exc}")
    if len(data) != want:
        raise ValueError(f"length mismatch: header {want}, decoded {len(data)}")
    return data, sum(1 for b in data if b in CMDS)


def compress_file(src: Path, dst: Path) -> tuple[int, int]:
    """把 src(.bf) 压成 dst(.bfc)。返回 (原始字节数, 压缩后字节数)。"""
    data = src.read_bytes()
    blob = compress_bytes(data)
    dst.write_bytes(blob)
    return len(data), len(blob)


def main(argv: list[str]) -> int:
    import argparse
    import sys

    ap = argparse.ArgumentParser(description="把 .bf 压缩成 .bfc（LZ4）")
    ap.add_argument("source", help="输入的 .bf 文件")
    ap.add_argument("-o", "--output", help="输出 .bfc（默认同名换扩展名）")
    ap.add_argument("--verify", action="store_true",
                    help="编码后解码回来逐字节比对，确认无损")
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
        ok = back == src.read_bytes()
        print("  verify:", "OK (逐字节一致)" if ok else "MISMATCH")
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(__import__("sys").argv[1:]))
