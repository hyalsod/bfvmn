#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Encoder and decoder for the Brainfuck compressed format (.bfc).

The file is a 24-byte little-endian header followed by a raw 7-Zip LZMA1
stream (no `.7z` container and no 13-byte `.lzma` header):

    offset 0   3 bytes  magic "BFC"
    offset 3   1 byte   format version 0x04
    offset 4   4 bytes  reserved (0)
    offset 8   8 bytes  uncompressed BF byte count (u64)
    offset 16  5 bytes  LZMA properties: 1 byte (pb*5+lp)*9+lc + 4-byte dict size
    offset 21  3 bytes  reserved (0)

The stream is encoded with Python's standard `lzma` module using FORMAT_RAW
and FILTER_LZMA1, preset 3, 1 MiB dictionary, with an end marker. Preset 3 is
chosen for fast compression and a small memory footprint while still achieving
a much better ratio than LZ4; the dictionary size is carried in the header, so
the decoder does not depend on encoder settings. The decoder is the bundled
7-Zip LZMA SDK (`LzmaDec.c` in stage0/lzma/), compiled into bfr by build.rs.

The encoder accepts streaming input (the compiler feeds about 1 MiB of BF text
at a time) and collects the compressed output in memory; the result is small
enough to write once at the end. `verify()` decodes a `.bfc` and compares it
with the original BF text. See README.md ("Compressed format .bfc") for
properties and usage.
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
    """Restore FILTER_LZMA1 parameters from the 5-byte header properties."""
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
    """Streaming .bfc encoder: write() feeds BF text chunks, finish() returns the complete .bfc."""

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
    """BF text -> complete .bfc bytes, all in memory."""
    comp = Compressor(preset, dict_size)
    comp.write(data)
    return comp.finish()


def looks_like_bfc(blob: bytes) -> bool:
    """Check magic and version to detect .bfc (extension-independent)."""
    return len(blob) >= HEADER_SIZE and blob[:4] == MAGIC + bytes([VERSION])


def _parse_header(header: bytes) -> int:
    """Validate a .bfc header and return its declared BF byte count."""
    if len(header) < HEADER_SIZE or header[:3] != MAGIC:
        raise ValueError("not a .bfc file")
    if header[3] != VERSION:
        raise ValueError(f"unsupported .bfc version {header[3]}")
    return struct.unpack_from("<Q", header, 8)[0]


def get_info(blob: bytes) -> tuple[int, int]:
    """Read .bfc sizes without decoding. Returns (compressed, uncompressed)."""
    return len(blob), _parse_header(blob)


def get_file_info(src: Path) -> tuple[int, int]:
    """Read .bfc sizes from its header without decoding the payload."""
    compressed = src.stat().st_size
    with src.open("rb") as stream:
        uncompressed = _parse_header(stream.read(HEADER_SIZE))
    return compressed, uncompressed


def decode(blob: bytes) -> tuple[bytes, int]:
    """Decode .bfc back to BF text. Returns (text, command count) for verification/tests."""
    want = _parse_header(blob)

    # Empty programs are valid: like bfr, skip the payload and return directly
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


def decompress_bytes(blob: bytes) -> bytes:
    """Decode a complete .bfc byte string and return its BF text."""
    data, _ = decode(blob)
    return data


def compress_file(src: Path, dst: Path) -> tuple[int, int]:
    """Compress src (.bf) to dst (.bfc). Returns (raw bytes, compressed bytes)."""
    data = src.read_bytes()
    blob = compress_bytes(data)
    dst.write_bytes(blob)
    return len(data), len(blob)


def decompress_file(src: Path, dst: Path) -> tuple[int, int]:
    """Decompress src (.bfc) to dst (.bf). Returns (compressed bytes, raw bytes)."""
    blob = src.read_bytes()
    data = decompress_bytes(blob)
    dst.write_bytes(data)
    return len(blob), len(data)


def main(argv: list[str]) -> int:
    import argparse
    import sys

    ap = argparse.ArgumentParser(
        description="把 .bf 压缩成 .bfc，或把 .bfc 解压成 .bf（7-Zip LZMA）")
    ap.add_argument("source", help="输入的 .bf 或 .bfc 文件")
    ap.add_argument("-o", "--output", help="输出文件（默认按输入文件替换扩展名）")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--decompress", action="store_true",
                      help="解压输入的 .bfc，而不是压缩 .bf")
    mode.add_argument("--info", action="store_true",
                      help="只查看 .bfc 大小信息，不解压数据")
    ap.add_argument("--preset", type=int, default=LZMA_PRESET,
                    help=f"LZMA preset（默认 {LZMA_PRESET}；越大越慢越小）")
    ap.add_argument("--verify", action="store_true",
                    help="逐字节校验输出，确认无损")
    args = ap.parse_args(argv)

    src = Path(args.source)
    if not src.exists():
        print(f"找不到 {src}", file=sys.stderr)
        return 2

    if args.info:
        try:
            compressed, raw = get_file_info(src)
        except OSError as exc:
            print(f"读取失败：{exc}", file=sys.stderr)
            return 1
        except ValueError as exc:
            print(f"查看失败：{exc}", file=sys.stderr)
            return 1
        ratio = (compressed / raw * 100.0) if raw else 0.0
        print(f"{src}")
        print(f"  压缩大小：{compressed} 字节")
        print(f"  解压后大小：{raw} 字节")
        print(f"  压缩率：{ratio:.3f}%")
        return 0

    if args.decompress:
        dst = Path(args.output) if args.output else src.with_suffix(".bf")
        try:
            compressed, raw = decompress_file(src, dst)
        except (OSError, ValueError) as exc:
            print(f"解压失败：{exc}", file=sys.stderr)
            return 1
        print(f"{src} -> {dst}")
        print(f"  {compressed} 字节 -> {raw} 字节")
        if args.verify:
            try:
                ok = dst.read_bytes() == decompress_bytes(src.read_bytes())
            except (OSError, ValueError):
                ok = False
            print("  verify:", "OK (逐字节一致)" if ok else "MISMATCH")
            return 0 if ok else 1
        return 0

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
