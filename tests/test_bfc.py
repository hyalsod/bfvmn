#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_bfc.py —— .bfc 压缩格式（7-Zip LZMA）的往返与执行一致性测试。

验证四件事：
  1. 编码/解码往返无损（逐字节一致）；
  2. bf_run 执行 .bfc 与执行 .bf 的统计与输出完全相同；
  3. 损坏/截断的 .bfc 会被明确报错，而不是被误判成程序本身写错；
  4. 压缩确实显著减小体积，且足够快（防止有人把压缩改坏了还「测试通过」）。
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

BF_RUN = ROOT / "build" / "bf_run.exe"


def ensure_runner() -> Path:
    """确保 bf_run.exe 存在且不比源码旧。"""
    sys.path.insert(0, str(ROOT / "stage0"))
    import build as bfbuild
    return bfbuild.ensure(BF_RUN)


def run_stats(program: Path, inp: bytes = b"", limit="3000000000") -> dict:
    """跑一次，返回 --stats-json 的解析结果。"""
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


# 各种形态的 BF 程序：覆盖长游程、注释、EOF、读写、空程序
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
        """编码再解码，必须逐字节一致；流式分块写入也要一致。"""
        for name, src in PROGRAMS.items():
            with self.subTest(prog=name):
                raw = src.encode("utf-8")
                blob = bfc.compress_bytes(raw)
                back, cmds = bfc.decode(blob)
                self.assertEqual(back, raw)
                want = sum(1 for b in raw if b in bfc.CMDS)
                self.assertEqual(cmds, want)

                # 流式编码器（编译器 [4/4] 走这条路）分小块喂入
                stream = bfc.Compressor()
                for i in range(0, len(raw), 7):
                    stream.write(raw[i:i + 7])
                blob2 = stream.finish()
                back2, cmds2 = bfc.decode(blob2)
                self.assertEqual(back2, raw)
                self.assertEqual(cmds2, want)

    def test_header_layout(self):
        """文件头：魔数、版本、保留位、原始长度、LZMA 属性。"""
        raw = b"+++[>+<-]" * 100
        blob = bfc.compress_bytes(raw)
        self.assertEqual(blob[:3], b"BFC")
        self.assertEqual(blob[3], bfc.VERSION)
        self.assertEqual(blob[3], 0x04)
        self.assertEqual(blob[4:8], b"\x00" * 4)
        self.assertEqual(struct.unpack("<Q", blob[8:16])[0], len(raw))
        # LZMA 属性：lc=3 lp=0 pb=2 -> (2*5+0)*9+3 = 0x5D；字典 1 MiB
        self.assertEqual(blob[16], 0x5D)
        self.assertEqual(struct.unpack("<I", blob[17:21])[0], 1 << 20)
        self.assertEqual(blob[21:24], b"\x00" * 3)
        self.assertEqual(bfc.HEADER_SIZE, 24)

    def test_compresses_well(self):
        """真实 BF 的冗余极高，必须压得下来（防止改坏压缩还绿着）。"""
        raw = ("+>" * 5000 + "[-]" + "<" * 5000).encode()
        blob = bfc.compress_bytes(raw)
        self.assertLess(len(blob), len(raw) // 20,
                        f"压缩率异常: {len(raw)} -> {len(blob)}")

    def test_fast_enough(self):
        """压缩必须快 —— 之前那版 RLE 要 18 秒，这里划一条底线。"""
        raw = (b"+>-<." * 200000)      # 1.2 MB 真实冗余度偏低的输入
        t = time.perf_counter()
        bfc.compress_bytes(raw)
        dt = time.perf_counter() - t
        self.assertLess(dt, 3.0, f"压缩太慢: {dt:.2f}s")

    def test_bad_magic_rejected(self):
        self.assertFalse(bfc.looks_like_bfc(b"NOTBFC" + b"\x00" * 40))
        with self.assertRaises(ValueError):
            bfc.decode(b"XXXX" + b"\x00" * 40)
        # 旧版 LZ4 的 0x03 文件不再被当作 .bfc
        old = bytearray(bfc.compress_bytes(b"+++[>+<-]."))
        old[3] = 0x03
        self.assertFalse(bfc.looks_like_bfc(bytes(old)))
        with self.assertRaises(ValueError):
            bfc.decode(bytes(old))

    def test_truncated_rejected(self):
        blob = bfc.compress_bytes(b"+++[>+<-]." * 50)
        with self.assertRaises(ValueError):
            bfc.decode(blob[:-6])


@unittest.skipUnless(BF_RUN.parent.exists(), "需要 build 目录")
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
            result = subprocess.run([str(BF_RUN), "--quiet", str(program)],
                                    capture_output=True, timeout=60)
            self.assertEqual((result.returncode, result.stdout), (0, b"\x01"), result.stderr)
            program.write_bytes(blob[:-10])
            result = subprocess.run([str(BF_RUN), "--check", str(program)],
                                    capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 2)
            self.assertIn(b"corrupt .bfc", result.stderr)

    """bf_run 执行 .bfc 与执行 .bf 必须完全等价。"""

    def _compare(self, name: str, src: str):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            bf = td / f"{name}.bf"
            bfc_path = td / f"{name}.bfc"
            bf.write_text(src, encoding="utf-8")
            bfc_path.write_bytes(bfc.compress_bytes(src.encode("utf-8")))

            a = run_stats(bf)
            b = run_stats(bfc_path)

            # 步数是「程序的工作量」，必须与压缩无关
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
        """--check 对 .bfc 同样可用。"""
        runner = ensure_runner()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "x.bfc"
            p.write_bytes(bfc.compress_bytes(b"+++[>+<-]."))
            r = subprocess.run([str(runner), "--check", str(p)],
                               capture_output=True, timeout=60)
            self.assertEqual(r.returncode, 0)
            self.assertIn("check: OK", r.stdout.decode("utf-8", "replace")
                          .replace("\r", ""))

    def test_corrupt_bfc_reports_corruption(self):
        """损坏的 .bfc 应报「损坏」，而不是被误报成「括号不配对」。"""
        runner = ensure_runner()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "t.bfc"
            blob = bfc.compress_bytes(b"+++[>+<-]." * 50)
            p.write_bytes(blob[:-8])  # 砍掉 LZMA 尾部
            r = subprocess.run([str(runner), str(p)],
                               capture_output=True, timeout=60)
            self.assertNotEqual(r.returncode, 0)
            err = r.stderr.decode("utf-8", "replace")
            self.assertIn("corrupt .bfc", err)
            self.assertNotIn("unmatched", err,
                             f"误报成括号错误: {err}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
