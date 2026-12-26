#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Round-trip and execution tests for the .bfc format (7-Zip LZMA).

Covers:
  1. lossless encode/decode round-trip, including streaming;
  2. .bfc execution matches .bf stats and output;
  3. corrupt or truncated .bfc files report corruption errors;
  4. compression ratio and speed stay within bounds.
"""

import json
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "stage0"))

import bfc  # noqa: E402

BFR = ROOT / "build" / "bfr.exe"


def ensure_runner() -> Path:
    """Ensure bfr.exe exists and is not older than its sources."""
    sys.path.insert(0, str(ROOT / "stage0"))
    import build as bfbuild
    return bfbuild.ensure(BFR)


def run_stats(program: Path, inp: bytes = b"", limit="3000000000") -> dict:
    """Run once and return the parsed --stats-json output."""
    runner = ensure_runner()
    with tempfile.TemporaryDirectory() as td:
        ip = Path(td) / "in.bin"
        op = Path(td) / "out.bin"
        ip.write_bytes(inp)
        r = subprocess.run(
            [str(runner), "--quiet", "--stats-json", "--max-steps", limit,
             "-i", str(ip), "-o", str(op), str(program)],
            capture_output=True, timeout=300)
        line = [l for l in r.stderr.decode("utf-8", "replace").splitlines()
                if l.startswith("{")]
        assert line, f"没有 stats-json 输出: {r.stderr[:400]!r}"
        st = json.loads(line[-1])
        st["_out"] = op.read_bytes()
        st["_rc"] = r.returncode
        return st


# BF programs of various shapes: long runs, comments, EOF, I/O, empty program
PROGRAMS = {
    "hello": "++++++++[>++++[>++>+++>+++>+<<<<-]>+>+>->>+[<]<-]>>."
             ">---.+++++++..+++.>>.<-.<.+++.------.--------.>>+.>++.",
    "long_runs": ">" * 300 + "+" * 200 + "[" + "<" * 70 + "-" + ">" * 70 + "]"
                 + "." + "<" * 300,
    "with_comments": "这是注释\n+++\n> 更多注释\n+++\n<<.",
    "io_echo": ",.,.,.",
    "nested": "+++" + "[" + "++" + "[" + "-" + "]" + ">" + "]" + ".",
    "empty": "",
    "only_comments": "纯注释，没有任何指令",
    "single_cmds": "+-><.,[]" * 20,
    "huge_run": "+" * 100000 + "." + "-" * 100000,
}


class TestBfcRoundTrip(unittest.TestCase):
    def test_roundtrip_all(self):
        """Encode/decode must be byte-identical, including chunked streaming."""
        for name, src in PROGRAMS.items():
            with self.subTest(prog=name):
                raw = src.encode("utf-8")
                blob = bfc.compress_bytes(raw)
                back, cmds = bfc.decode(blob)
                self.assertEqual(back, raw)
                want = sum(1 for b in raw if b in bfc.CMDS)
                self.assertEqual(cmds, want)

                # Stream the encoder (used by compiler stage [4/4]) in small chunks.
                stream = bfc.Compressor()
                for i in range(0, len(raw), 7):
                    stream.write(raw[i:i + 7])
                blob2 = stream.finish()
                back2, cmds2 = bfc.decode(blob2)
                self.assertEqual(back2, raw)
                self.assertEqual(cmds2, want)

    def test_header_layout(self):
        """Header layout: magic, version, reserved bytes, raw length, LZMA props."""
        raw = b"+++[>+<-]" * 100
        blob = bfc.compress_bytes(raw)
        self.assertEqual(blob[:3], b"BFC")
        self.assertEqual(blob[3], bfc.VERSION)
        self.assertEqual(blob[3], 0x04)
        self.assertEqual(blob[4:8], b"\x00" * 4)
        self.assertEqual(struct.unpack("<Q", blob[8:16])[0], len(raw))
        # LZMA props: lc=3 lp=0 pb=2 -> (2*5+0)*9+3 = 0x5D; 1 MiB dictionary
        self.assertEqual(blob[16], 0x5D)
        self.assertEqual(struct.unpack("<I", blob[17:21])[0], 1 << 20)
        self.assertEqual(blob[21:24], b"\x00" * 3)
        self.assertEqual(bfc.HEADER_SIZE, 24)

    def test_compresses_well(self):
        """Real BF programs are highly redundant and must compress well."""
        raw = ("+>" * 5000 + "[-]" + "<" * 5000).encode()
        blob = bfc.compress_bytes(raw)
        self.assertLess(len(blob), len(raw) // 20,
                        f"压缩率异常: {len(raw)} -> {len(blob)}")

    def test_fast_enough(self):
        """Compression must stay fast."""
        raw = (b"+>-<." * 200000)      # 1.2 MB with low redundancy
        t = time.perf_counter()
        bfc.compress_bytes(raw)
        dt = time.perf_counter() - t
        self.assertLess(dt, 3.0, f"压缩太慢: {dt:.2f}s")

    def test_bad_magic_rejected(self):
        self.assertFalse(bfc.looks_like_bfc(b"NOTBFC" + b"\x00" * 40))
        with self.assertRaises(ValueError):
            bfc.decode(b"XXXX" + b"\x00" * 40)
        # Version 0x03 files are not treated as .bfc.
        old = bytearray(bfc.compress_bytes(b"+++[>+<-]."))
        old[3] = 0x03
        self.assertFalse(bfc.looks_like_bfc(bytes(old)))
        with self.assertRaises(ValueError):
            bfc.decode(bytes(old))

    def test_truncated_rejected(self):
        blob = bfc.compress_bytes(b"+++[>+<-]." * 50)
        with self.assertRaises(ValueError):
            bfc.decode(blob[:-6])


@unittest.skipUnless(BFR.parent.exists(), "需要 build 目录")
class TestBfcExecutes(unittest.TestCase):
    def test_large_stream_reads_folded_run_across_chunks(self):
        compressor = bfc.Compressor()
        compressor.write(b"[")
        chunk = b">" * (1 << 20)
        for _ in range(129):
            compressor.write(chunk)
        compressor.write(b"]+.")
        with tempfile.TemporaryDirectory() as td:
            program = Path(td) / "large.bfc"
            blob = compressor.finish()
            program.write_bytes(blob)
            result = subprocess.run([str(BFR), "--quiet", str(program)],
                                    capture_output=True, timeout=60)
            self.assertEqual((result.returncode, result.stdout), (0, b"\x01"), result.stderr)
            program.write_bytes(blob[:-10])
            result = subprocess.run([str(BFR), "--check", str(program)],
                                    capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 2)
            self.assertIn(b"corrupt .bfc", result.stderr)

    """Executing a .bfc with bfr must be fully equivalent to executing a .bf."""

    def _compare(self, name: str, src: str):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            bf = td / f"{name}.bf"
            bfc_path = td / f"{name}.bfc"
            bf.write_text(src, encoding="utf-8")
            bfc_path.write_bytes(bfc.compress_bytes(src.encode("utf-8")))

            a = run_stats(bf)
            b = run_stats(bfc_path)

            # Steps measure program work and must not depend on compression.
            self.assertEqual(b["steps"], a["steps"], f"{name}: 步数不一致")
            self.assertEqual(b["dispatched_ops"], a["dispatched_ops"],
                             f"{name}: 派发数不一致")
            self.assertEqual(b["program_commands"], a["program_commands"],
                             f"{name}: 指令数不一致")
            self.assertEqual(b["program_ops"], a["program_ops"],
                             f"{name}: 折叠操作数不一致")
            self.assertEqual(b["min_addr"], a["min_addr"], f"{name}: min_addr")
            self.assertEqual(b["max_addr"], a["max_addr"], f"{name}: max_addr")
            self.assertEqual(b["_out"], a["_out"], f"{name}: 输出不一致")
            self.assertEqual(b["stop"], a["stop"], f"{name}: 停止原因不一致")

    def test_execute_matches(self):
        for name, src in PROGRAMS.items():
            with self.subTest(prog=name):
                self._compare(name, src)

    def test_check_mode_on_bfc(self):
        """--check works on .bfc files too."""
        runner = ensure_runner()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "x.bfc"
            p.write_bytes(bfc.compress_bytes(b"+++[>+<-]."))
            r = subprocess.run([str(runner), "--check", str(p)],
                               capture_output=True, timeout=60)
            self.assertEqual(r.returncode, 0)
            self.assertIn("[bfr] ok:", r.stderr.decode("utf-8", "replace")
                          .replace("\r", ""))

    def test_corrupt_bfc_reports_corruption(self):
        """A corrupt .bfc reports corruption, not an unmatched-bracket error."""
        runner = ensure_runner()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "t.bfc"
            blob = bfc.compress_bytes(b"+++[>+<-]." * 50)
            p.write_bytes(blob[:-8])  # truncate the LZMA tail
            r = subprocess.run([str(runner), str(p)],
                               capture_output=True, timeout=60)
            self.assertNotEqual(r.returncode, 0)
            err = r.stderr.decode("utf-8", "replace")
            self.assertIn("corrupt .bfc", err)
            self.assertNotIn("unmatched", err,
                             f"误报成括号错误: {err}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
