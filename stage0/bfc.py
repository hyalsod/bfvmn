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

压缩参数（preset 3，1 MiB 字典）：

  编码端用 Python 标准库 lzma，不需要安装任何第三方模块；解码端是随仓库
  的 7-Zip LZMA SDK（stage0/lzma/，Public domain）。这里不套 .7z 归档容器：
  bfc 永远是单个字节流，容器里的文件名/目录/CRC 等结构对执行没有意义。

  为什么不用更高的 preset 6 / 8 MiB 字典：BF 文本有 76 MB 级，preset 6
  的 BT4 匹配器要 2 秒左右、约 100 MB 内部状态，而 preset 3 + 1 MiB 字典
  只要约 0.3 秒、约 10 MB，压缩率仍有 0.21%（LZ4 约 1.32%，体积小 6 倍
  多）。对每次改代码都要跑的编译流程，时间和内存更值钱。字典大小写在头部
  属性里，解码端不依赖编码时的选择。

  `Compressor` 支持流式写入：编译器每生成 1 MiB BF 文本就喂一块进来，不
  必先在内存里拼出完整的 76 MB 字符串/字节串。输出仍收集在内存里（压缩后
  只有百 KB 级），全程不产生中间文件。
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

LZMA_LC = 3
LZMA_LP = 0
LZMA_PB = 2
LZMA_DICT_SIZE = 1 << 20   # 1 MiB
LZMA_PRESET = 3
PROPS_BYTE = (LZMA_PB * 5 + LZMA_LP) * 9 + LZMA_LC   # 0x5D

CMDS = frozenset(b"+-<>[].,")


def _encode_filters(preset: int = LZMA_PRESET,
                    dict_size: int = LZMA_DICT_SIZE) -> list[dict]:
    return [{
        "id": lzma.FILTER_LZMA1,
        "preset": preset,
        "dict_size": dict_size,
        "lc": LZMA_LC,
        "lp": LZMA_LP,
        "pb": LZMA_PB,
    }]


def _props_bytes(dict_size: int = LZMA_DICT_SIZE) -> bytes:
    return bytes([PROPS_BYTE]) + struct.pack("<I", dict_size)


def _header(size: int, props: bytes) -> bytes:
    header = (MAGIC + bytes([VERSION]) + b"\x00" * 4 +
              struct.pack("<Q", size) + props + b"\x00" * 3)
    assert len(header) == HEADER_SIZE
    return header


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


class Compressor:
    """流式 .bfc 编码器：`write()` 喂 BF 文本块，`finish()` 返回完整 .bfc。"""

    def __init__(self, preset: int = LZMA_PRESET,
                 dict_size: int = LZMA_DICT_SIZE):
        self._enc = lzma.LZMACompressor(
            format=lzma.FORMAT_RAW,
            filters=_encode_filters(preset, dict_size))
        self._props = _props_bytes(dict_size)
        self._parts: list[bytes] = []
        self.size = 0

    def write(self, data) -> None:
        if not data:
            return
        self.size += len(data)
        out = self._enc.compress(data)
        if out:
            self._parts.append(out)

    def finish(self) -> bytes:
        out = self._enc.flush()
        if out:
            self._parts.append(out)
        return _header(self.size, self._props) + b"".join(self._parts)


def compress_bytes(data, preset: int = LZMA_PRESET,
                   dict_size: int = LZMA_DICT_SIZE) -> bytes:
    """BF 文本 -> 完整 .bfc 字节串。全程内存操作。"""
    comp = Compressor(preset, dict_size)
    comp.write(data)
    return comp.finish()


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
    ap.add_argument("--preset", type=int, default=LZMA_PRESET,
                    help=f"LZMA preset（默认 {LZMA_PRESET}；越大越慢越小）")
    ap.add_argument("--verify", action="store_true",
                    help="编码后解码回来逐字节比对，确认无损")
    args = ap.parse_args(argv)

    src = Path(args.source)
    if not src.exists():
        print(f"找不到 {src}", file=sys.stderr)
        return 2
    dst = Path(args.output) if args.output else src.with_suffix(".bfc")

    data = src.read_bytes()
    blob = compress_bytes(data, preset=args.preset)
    dst.write_bytes(blob)
    raw, comp = len(data), len(blob)
    ratio = (comp / raw * 100.0) if raw else 0.0
    print(f"{src} -> {dst}")
    print(f"  {raw} 字节 -> {comp} 字节  ({ratio:.3f}%"
          f"{f', x{raw / comp:.1f}' if comp else ''})")

    if args.verify:
        back, _ = decode(dst.read_bytes())
        ok = back == data
        print("  verify:", "OK (逐字节一致)" if ok else "MISMATCH")
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(__import__("sys").argv[1:]))
