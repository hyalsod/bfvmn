#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_bfc.py —— .bfc 压缩格式（LZ4）的往返与执行一致性测试。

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
LZ4_C = ROOT / "stage0" / "lz4" / "lz4.c"

# lz4 是生成 .bfc 才需要的依赖；缺了就别把整套测试标红
try:
    import lz4.block  # noqa: F401
    HAVE_LZ4 = True
except ImportError:
    HAVE_LZ4 = False

requires_lz4 = unittest.skipUnless(HAVE_LZ4, "需要 lz4 模块：pip install lz4")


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


@requires_lz4
class TestBfcRoundTrip(unittest.TestCase):
    def test_roundtrip_all(self):
        """编码再解码，必须逐字节一致。"""
        for name, src in PROGRAMS.items():
            with self.subTest(prog=name):
                raw = src.encode("utf-8")
                blob = bfc.compress_bytes(raw)
                back, cmds = bfc.decode(blob)
                self.assertEqual(back, raw)
                want = sum(1 for b in raw if b in bfc.CMDS)
                self.assertEqual(cmds, want)

    def test_header_layout(self):
        """文件头：魔数、版本、保留位、原始长度。"""
        raw = b"+++[>+<-]" * 100
        blob = bfc.compress_bytes(raw)
        self.assertEqual(blob[:3], b"BFC")
        self.assertEqual(blob[3], bfc.VERSION)
        self.assertEqual(blob[4:8], b"\x00" * 4)
        self.assertEqual(struct.unpack("<Q", blob[8:16])[0], len(raw))
        self.assertEqual(bfc.HEADER_SIZE, 16)

    def test_compresses_well(self):
        """真实 BF 的冗余极高，必须压得下来（防止改坏压缩还绿着）。"""
        raw = ("+>" * 5000 + "[-]" + "<" * 5000).encode()
        blob = bfc.compress_bytes(raw)
        self.assertLess(len(blob), len(raw) // 20,
                        f"压缩率异常: {len(raw)} -> {len(blob)}")

    def test_fast_enough(self):
        """压缩必须快 —— 之前那版 RLE 要 18 秒，这里划一条底线。"""
        raw = (b"+>-<." * 200000)      # 1.6 MB 真实冗余度偏低的输入
        t = time.perf_counter()
        bfc.compress_bytes(raw)
        dt = time.perf_counter() - t
        self.assertLess(dt, 3.0, f"压缩太慢: {dt:.2f}s")

    def test_bad_magic_rejected(self):
        self.assertFalse(bfc.looks_like_bfc(b"NOTBFC" + b"\x00" * 40))
        with self.assertRaises(ValueError):
            bfc.decode(b"XXXX" + b"\x00" * 40)

    def test_truncated_rejected(self):
        blob = bfc.compress_bytes(b"+++[>+<-]." * 50)
        with self.assertRaises(ValueError):
            bfc.decode(blob[:-6])


@unittest.skipUnless(BF_RUN.parent.exists(), "需要 build 目录")
class TestBfcExecutes(unittest.TestCase):
    """bf_run 执行 .bfc 与执行 .bf 必须完全等价。"""

    def _compare(self, name: str, src: str):
        if not HAVE_LZ4:
            self.skipTest("需要 lz4 模块")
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
        if not HAVE_LZ4:
            self.skipTest("需要 lz4 模块")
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
        if not HAVE_LZ4:
            self.skipTest("需要 lz4 模块")
        runner = ensure_runner()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "t.bfc"
            blob = bfc.compress_bytes(b"+++[>+<-]." * 50)
            p.write_bytes(blob[:-8])  # 砍掉 LZ4 尾部
            r = subprocess.run([str(runner), str(p)],
                               capture_output=True, timeout=60)
            self.assertNotEqual(r.returncode, 0)
            err = r.stderr.decode("utf-8", "replace")
            self.assertIn("corrupt .bfc", err)
            self.assertNotIn("unmatched", err,
                             f"误报成括号错误: {err}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
