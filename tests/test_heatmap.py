#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_heatmap.py —— bf_run 热力图（代码 / 内存 / 指针）测试。

验证：
  1. 原始计数精确符合手算（逐字符代码执行次数、内存访问次数、指针驻留步数）；
  2. 热力图计数与折叠无关：折叠模式与 --no-fold 的 TSV 和 BMP 逐字节相同；
  3. BMP 是合法的 24 位自底向上位图，尺寸由 --heatmap-width 决定；
  4. 长距离移动（折叠区间加差分）与负地址都能正确扩展计数区间；
  5. 选项错误（缺路径、宽度非法、--heatmap-data 无热力图）明确报错。
"""

import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "stage0"))
import build as bfbuild  # noqa: E402

BF_RUN = ROOT / "build" / "bf_run.exe"


def ensure_runner() -> Path:
    return bfbuild.ensure(BF_RUN)


def run_cli(argv, timeout=120):
    return subprocess.run([str(ensure_runner())] + argv,
                          capture_output=True, timeout=timeout)


def parse_heat_data(text: str) -> dict:
    """解析 --heatmap-data 的 TSV：返回 {section: [(key, value), ...]}。"""
    sections = {}
    cur = None
    for line in text.splitlines():
        if not line:
            continue
        if line.startswith("#"):
            cur = line[1:].split("\t")[0]
            sections[cur] = []
            continue
        a, b = line.split("\t")
        sections[cur].append((int(a), int(b)))
    return sections


def read_bmp(path: Path):
    """读 24 位 BMP，返回 (w, h, rows)；rows 是自上而下的 RGB 像素列表。"""
    b = path.read_bytes()
    assert b[:2] == b"BM", "bad BMP signature"
    fs = struct.unpack_from("<I", b, 2)[0]
    assert fs == len(b), "file size field mismatch"
    off = struct.unpack_from("<I", b, 10)[0]
    hs, w, h, planes, bpp, comp = struct.unpack_from("<IiiHHI", b, 14)
    assert hs == 40 and planes == 1 and bpp == 24 and comp == 0
    assert h > 0, "expected bottom-up BMP"
    assert off == 54
    row_bytes = (w * 3 + 3) & ~3
    rows = []
    for y in range(h):
        # 自底向上：逻辑第 y 行存在倒数第 y 行（文件中的第 h-1-y 行）
        base = off + (h - 1 - y) * row_bytes
        row = []
        for c in range(w):
            p = base + c * 3
            row.append((b[p + 2], b[p + 1], b[p]))  # BGR -> RGB
        rows.append(row)
    return w, h, rows


class TestHeatmapCounts(unittest.TestCase):
    """手算程序：+++[>++<-]>.（与文件头步数口径同义的逐步执行）。"""

    SRC = "+++[>++<-]>."
    CODE = [1, 1, 1, 1, 3, 3, 3, 3, 3, 3, 1, 1]
    MEM = [(0, 10), (1, 7)]
    PTR = [(0, 13), (1, 11)]  # 总和 = 24 步

    def _run_all(self, extra=()):
        td = tempfile.mkdtemp()
        d = Path(td)
        prog = d / "p.bf"
        prog.write_text(self.SRC, encoding="utf-8")
        out = d / "out.bin"
        r = run_cli(["--quiet", "--heatmap-code", str(d / "code.bmp"),
                     "--heatmap-mem", str(d / "mem.bmp"),
                     "--heatmap-ptr", str(d / "ptr.bmp"),
                     "--heatmap-data", str(d / "data.tsv"),
                     "--heatmap-width", "8", "-o", str(out), *extra,
                     str(prog)])
        self.assertEqual(r.returncode, 0,
                         r.stderr.decode("utf-8", "replace"))
        data = parse_heat_data((d / "data.tsv").read_text(encoding="utf-8"))
        return d, data, out.read_bytes()

    def test_exact_counts(self):
        d, data, out = self._run_all()
        self.assertEqual(out, b"\x06")
        self.assertEqual([v for _, v in data["code"]],
                         self.CODE)
        self.assertEqual([k for k, _ in data["code"]], list(range(12)))
        self.assertEqual(data["memory"], self.MEM)
        self.assertEqual(data["pointer"], self.PTR)
        self.assertEqual(sum(v for _, v in data["pointer"]), 24)

    def test_bmp_layout_and_colors(self):
        d, _, _ = self._run_all()
        w, h, rows = read_bmp(d / "code.bmp")
        self.assertEqual((w, h), (8, 2))  # 12 个命令，每行 8 格
        # 最大值（执行 3 次）落在渐变最亮端（近白），0 次应为纯黑
        self.assertEqual(rows[0][4], (255, 255, 225))  # 命令 #4，计数 3
        # 命令 #0 计数 1，应明显暗于最大值
        r1, g1, b1 = rows[0][0]
        self.assertLess(r1 + g1 + b1, 255 + 255 + 225)

        wm, hm, rm = read_bmp(d / "mem.bmp")
        self.assertEqual((wm, hm), (8, 1))
        wp, hp, rp = read_bmp(d / "ptr.bmp")
        self.assertEqual((wp, hp), (8, 1))
        # 内存 [10,7] 里 10 最大 -> 最亮；指针 [13,11] 同理
        self.assertEqual(rm[0][0], (255, 255, 225))
        self.assertEqual(rp[0][0], (255, 255, 225))

    def test_fold_invariance(self):
        d1, data1, _ = self._run_all()
        d2, data2, _ = self._run_all(("--no-fold",))
        self.assertEqual(data1, data2)
        for name in ("code.bmp", "mem.bmp", "ptr.bmp", "data.tsv"):
            self.assertEqual((d1 / name).read_bytes(), (d2 / name).read_bytes(),
                             f"{name} 与折叠/非折叠有关")

    def test_padding_black(self):
        """不足一行的尾部格子必须是纯黑；空程序的代码热力图也合法。"""
        td = Path(tempfile.mkdtemp())
        prog = td / "p.bf"
        prog.write_text(self.SRC, encoding="utf-8")
        r = run_cli(["--quiet", "--heatmap-code", str(td / "c.bmp"),
                     "--heatmap-width", "8", str(prog)])
        self.assertEqual(r.returncode, 0)
        w, h, rows = read_bmp(td / "c.bmp")
        self.assertEqual((w, h), (8, 2))
        # 第一行 8 个都有效；第二行只有 4 个有效，后 4 个为黑
        for c in range(4, 8):
            self.assertEqual(rows[1][c], (0, 0, 0))

        empty = td / "empty.bf"
        empty.write_text(" // only comments", encoding="utf-8")
        r = run_cli(["--quiet", "--heatmap-code", str(td / "e.bmp"),
                     "--heatmap-data", str(td / "e.tsv"),
                     "--heatmap-width", "8", str(empty)])
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        w, h, rows = read_bmp(td / "e.bmp")
        self.assertEqual((w, h), (8, 1))
        self.assertTrue(all(px == (0, 0, 0) for px in rows[0]))
        self.assertEqual(parse_heat_data(
            (td / "e.tsv").read_text(encoding="utf-8")), {"code": []})

    def test_auto_square_width(self):
        """不指定 --heatmap-width 时每张图自动取 ceil(sqrt(N)) 列。"""
        td = Path(tempfile.mkdtemp())
        prog = td / "p.bf"
        prog.write_text(self.SRC, encoding="utf-8")
        r = run_cli(["--quiet", "--heatmap-code", str(td / "c.bmp"),
                     "--heatmap-mem", str(td / "m.bmp"),
                     "--heatmap-ptr", str(td / "p.bmp"), str(prog)])
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        # 12 条命令：ceil(sqrt(12))=4 列，3 行
        self.assertEqual(read_bmp(td / "c.bmp")[:2], (4, 3))
        # 2 个地址：ceil(sqrt(2))=2 列，1 行
        self.assertEqual(read_bmp(td / "m.bmp")[:2], (2, 1))
        self.assertEqual(read_bmp(td / "p.bmp")[:2], (2, 1))


class TestHeatmapDefaultDir(unittest.TestCase):
    def test_heatmap_flag_defaults(self):
        """--heatmap 直接开启三项，默认输出到 <程序名>_heatmap/。"""
        td = Path(tempfile.mkdtemp())
        prog = td / "demo.prog.bf"
        prog.write_text(">" * 20, encoding="utf-8")
        r = run_cli(["--quiet", "--heatmap", str(prog)])
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        outdir = td / "demo.prog_heatmap"
        self.assertTrue(outdir.is_dir())
        self.assertEqual(sorted(p.name for p in outdir.iterdir()),
                         ["code.bmp", "memory.bmp", "pointer.bmp"])
        # 20 条命令 / 21 个地址：ceil(sqrt(N)) 列，行数刚好凑满
        self.assertEqual(read_bmp(outdir / "code.bmp")[:2], (5, 4))
        self.assertEqual(read_bmp(outdir / "memory.bmp")[:2], (5, 5))
        self.assertEqual(read_bmp(outdir / "pointer.bmp")[:2], (5, 5))

    def test_explicit_path_overrides_default(self):
        td = Path(tempfile.mkdtemp())
        prog = td / "p.bf"
        prog.write_text("+.", encoding="utf-8")
        custom = td / "custom_code.bmp"
        r = run_cli(["--quiet", "--heatmap", "--heatmap-code", str(custom),
                     str(prog)])
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        self.assertTrue(custom.exists())
        outdir = td / "p_heatmap"
        self.assertEqual(sorted(p.name for p in outdir.iterdir()),
                         ["memory.bmp", "pointer.bmp"])

    def test_default_dir_recursive_and_reused(self):
        """程序在子目录、目录已存在时也能正常工作。"""
        td = Path(tempfile.mkdtemp())
        sub = td / "sub"
        sub.mkdir()
        prog = sub / "x.bf"
        prog.write_text("+", encoding="utf-8")
        outdir = sub / "x_heatmap"
        outdir.mkdir()
        r = run_cli(["--quiet", "--heatmap", str(prog)])
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        self.assertEqual(len(list(outdir.glob("*.bmp"))), 3)


class TestHeatmapMovement(unittest.TestCase):
    def _data(self, src: str, extra=()):
        td = Path(tempfile.mkdtemp())
        prog = td / "p.bf"
        prog.write_text(src, encoding="utf-8")
        r = run_cli(["--quiet", "--heatmap-data", str(td / "d.tsv"),
                     "--heatmap-code", str(td / "c.bmp"),
                     "--heatmap-mem", str(td / "m.bmp"),
                     "--heatmap-ptr", str(td / "p.bmp"),
                     *extra, str(prog)])
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        return parse_heat_data((td / "d.tsv").read_text(encoding="utf-8"))

    def test_long_moves_fold_invariant(self):
        src = ">" * 5000 + "+" + "<" * 5000 + "+" + ">" * 5000 + "+"
        a = self._data(src)
        b = self._data(src, ("--no-fold",))
        self.assertEqual(a, b)
        mem = dict(a["memory"])
        ptr = dict(a["pointer"])
        self.assertEqual({k: v for k, v in mem.items() if v}, {0: 1, 5000: 2})
        self.assertEqual(sum(ptr.values()), 15003)
        self.assertEqual(ptr[0], 2)
        self.assertEqual(ptr[1], 3)
        self.assertEqual(ptr[4999], 3)
        self.assertEqual(ptr[5000], 4)
        self.assertEqual(min(ptr), 0)
        self.assertEqual(max(ptr), 5000)

    def test_transfer_loop_fast_path_counts(self):
        """transfer_loop 折叠整个短循环时，热力图计数必须等价展开。"""
        data = self._data("+++++[->+<]>.")
        # 命令：+++++ [ - > + < ] > .  —— 前 5 个 '+' 折叠成一个 op 但逐字符计 1
        self.assertEqual([v for _, v in data["code"]],
                         [1, 1, 1, 1, 1, 1, 5, 5, 5, 5, 5, 1, 1])
        self.assertEqual(data["memory"], [(0, 16), (1, 6)])
        self.assertEqual(data["pointer"], [(0, 21), (1, 12)])
        self.assertEqual(sum(v for _, v in data["pointer"]), 33)

    def test_transfer_loop_folded_multi_add(self):
        """循环体含折叠的 +++ / ++ 时，展开计数仍要与逐字符一致。"""
        data = self._data("++++[->++<]>.")
        self.assertEqual([v for _, v in data["code"]],
                         [1, 1, 1, 1, 1, 4, 4, 4, 4, 4, 4, 1, 1])
        self.assertEqual(data["memory"], [(0, 13), (1, 9)])
        self.assertEqual(data["pointer"], [(0, 17), (1, 14)])
        self.assertEqual(sum(v for _, v in data["pointer"]), 31)
        # 单靠逐操作重算也能核对：折叠/非折叠输出各项一致
        b = self._data("++++[->++<]>.", ("--no-fold",))
        self.assertEqual(data, b)

    def test_transfer_patterns_match_no_fold(self):
        """多种可走 transfer_loop 的循环形态：折叠与 --no-fold 逐项一致。"""
        cases = [
            "++++[->+++<]>.",
            "+++++[->+>++<<]>.",
            "++++[->++>+++<<]>.",
            "++++[->+<]>[-]+++.",
            ">><<++++++[-->+>++<<]>>.",
            "><+++[+++>---<]>.",
            "+++[+]++[---].",
        ]
        for src in cases:
            with self.subTest(src=src):
                a = self._data(src)
                b = self._data(src, ("--no-fold",))
                self.assertEqual(a, b)

    def test_growth_preserves_range_diff_sentinel(self):
        """先覆盖 0..4095 后向右长到 4096..6000：旧区间加的「结束哨兵」
        必须跟着扩张搬迁，否则新长出来的地址会被错误地记 +1。"""
        src = ">" * 4000 + "+" + ">" * 2000
        data = self._data(src)
        ptr = dict(data["pointer"])
        self.assertEqual(sum(ptr.values()), 6001)  # 4000 + 1 + 2000
        self.assertEqual(ptr[1], 1)
        self.assertEqual(ptr[4000], 2)  # 到达 + 执行 '+'
        self.assertEqual(ptr[4001], 1)  # 第二段移动
        self.assertEqual(ptr[4096], 1)  # 跨过 4096 扩容边界
        self.assertEqual(ptr[6000], 1)
        self.assertEqual(max(ptr), 6000)

    def test_negative_addresses(self):
        data = self._data("<+>.", ("--allow-negative",))
        self.assertEqual(data["memory"], [(-1, 1), (0, 1)])
        self.assertEqual(data["pointer"], [(-1, 2), (0, 2)])

    def test_optional_sections(self):
        td = Path(tempfile.mkdtemp())
        prog = td / "p.bf"
        prog.write_text("+.", encoding="utf-8")
        r = run_cli(["--quiet", "--heatmap-mem", str(td / "m.bmp"),
                     "--heatmap-data", str(td / "d.tsv"), str(prog)])
        self.assertEqual(r.returncode, 0)
        data = parse_heat_data((td / "d.tsv").read_text(encoding="utf-8"))
        self.assertEqual(set(data), {"memory"})
        self.assertEqual(data["memory"], [(0, 2)])


class TestHeatmapOptions(unittest.TestCase):
    def test_data_requires_heatmap(self):
        td = Path(tempfile.mkdtemp())
        prog = td / "p.bf"
        prog.write_text("+", encoding="utf-8")
        r = run_cli(["--heatmap-data", str(td / "d.tsv"), str(prog)])
        self.assertEqual(r.returncode, 1)
        self.assertIn("--heatmap-data requires", r.stderr.decode("utf-8", "replace"))

    def test_bad_width(self):
        td = Path(tempfile.mkdtemp())
        prog = td / "p.bf"
        prog.write_text("+", encoding="utf-8")
        r = run_cli(["--heatmap-width", "0", "--heatmap-code", str(td / "c.bmp"),
                     str(prog)])
        self.assertEqual(r.returncode, 1)
        self.assertIn("--heatmap-width", r.stderr.decode("utf-8", "replace"))

    def test_empty_paths_rejected(self):
        td = Path(tempfile.mkdtemp())
        prog = td / "p.bf"
        prog.write_text("+", encoding="utf-8")
        r = run_cli(["--heatmap-code", "", str(prog)])
        self.assertEqual(r.returncode, 1)
        self.assertIn("must not be empty", r.stderr.decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
