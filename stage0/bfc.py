#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stage0/bfc.py —— Brainfuck 压缩格式（.bfc）的编码器。

格式（版本 0x04）：整份 BF 文本直接过一次 7-Zip 的 LZMA（LZMA1）。

    文件头（24 字节）
      'B' 'F' 'C' 0x04            魔数 + 版本
      u32  reserved (=0)          保留
      u64  original_bytes         解压后的 BF 文本字节数（LE）
      5 字节 LZMA 属性             1 字节 (pb*5+lp)*9+lc + 4 字节小端字典大小
      3 字节 reserved (=0)         保留
    数据段
      LZMA1 裸流（FORMAT_RAW + FILTER_LZMA1，没有 13 字节 .lzma 头，
      带结束标记；原始长度由头部给）

为什么从 LZ4 换成 LZMA：

  LZ4 压 md5.bf（93,327,634 字节）得到 1,234,103 字节（1.32%）；
  换成 7-Zip 的 LZMA（preset 6，8 MiB 字典）后只要 103,059 字节（0.110%），
  再小 12 倍。编码端用 Python 标准库 lzma，不需要安装任何第三方模块；
  解码端是随仓库的 7-Zip LZMA SDK（stage0/lzma/，Public domain）。

  这里不套 .7z 归档容器：bfc 永远是单个字节流，容器里的文件名/目录/CRC
  等结构对执行没有意义，而且 LZMA1 裸流才是 7z 压缩率优势的来源。

压缩全程在内存里完成：不产生中间文件，也不会先写一份大的 .bf 再读回来。
"""

from __future__ import annotations

import lzma
import struct
from pathlib import Path

MAGIC = b"BFC"
VERSION = 0x04
HEADER_SIZE = 24
PROPS_OFFSET = 16
PROPS_SIZE = 5

# LZMA1 参数：preset 6 的默认值显式写出来，编码/解码两边保持一致。
# 属性字节 = (pb*5 + lp)*9 + lc = (2*5 + 0)*9 + 3 = 0x5D。
LZMA_LC = 3
LZMA_LP = 0
LZMA_PB = 2
LZMA_DICT_SIZE = 1 << 23  # 8 MiB

CMDS = frozenset(b"+-<>[].,")


def _encode_filters() -> list[dict]:
    return [{
        "id": lzma.FILTER_LZMA1,
        "preset": 6,
        "dict_size": LZMA_DICT_SIZE,
        "lc": LZMA_LC,
        "lp": LZMA_LP,
        "pb": LZMA_PB,
    }]


def _props_bytes() -> bytes:
    prop = (LZMA_PB * 5 + LZMA_LP) * 9 + LZMA_LC
    return bytes([prop]) + struct.pack("<I", LZMA_DICT_SIZE)


def _decode_filters(props: bytes) -> list[dict]:
    """把头部 5 字节 LZMA 属性还原成 FILTER_LZMA1 参数。"""
    if len(props) != PROPS_SIZE:
        raise ValueError("truncated LZMA properties")
    d = props[0]
    if d >= 9 * 5 * 5:
        raise ValueError(f"invalid LZMA properties byte {d}")
    lc = d % 9
    d //= 9
    pb = d // 5
    lp = d % 5
    dict_size = struct.unpack_from("<I", props, 1)[0]
    if dict_size < 4096:
        raise ValueError(f"invalid LZMA dictionary size {dict_size}")
    return [{
        "id": lzma.FILTER_LZMA1,
        "dict_size": dict_size,
        "lc": lc,
        "lp": lp,
        "pb": pb,
    }]


def compress_bytes(data: bytes) -> bytes:
    """BF 文本 -> 完整 .bfc 字节串。全程内存操作。"""
    payload = lzma.compress(data, format=lzma.FORMAT_RAW,
                            filters=_encode_filters())
    header = (MAGIC + bytes([VERSION]) + b"\x00" * 4 +
              struct.pack("<Q", len(data)) + _props_bytes() + b"\x00" * 3)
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
    want = struct.unpack_from("<Q", blob, 8)[0]

    # 空程序是合法的：与 bf_run 一致，不解码数据段直接返回
    if want == 0:
        return b"", 0

    props = blob[PROPS_OFFSET:PROPS_OFFSET + PROPS_SIZE]
    try:
        data = lzma.decompress(blob[HEADER_SIZE:], format=lzma.FORMAT_RAW,
                               filters=_decode_filters(props))
    except (lzma.LZMAError, ValueError) as exc:
        raise ValueError(f"corrupt .bfc payload: {exc}") from exc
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

    ap = argparse.ArgumentParser(description="把 .bf 压缩成 .bfc（7-Zip LZMA）")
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
