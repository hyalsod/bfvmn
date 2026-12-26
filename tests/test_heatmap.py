#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for bfr heatmaps (code, memory, pointer).

Covers:
  1. raw counts match hand-computed per-char code, memory and pointer counts;
  2. counts are fold-invariant: folded and --no-fold TSV/BMP are identical;
  3. BMP is a valid 24-bit bottom-up bitmap sized by --heatmap-width;
  4. long moves and negative addresses expand count ranges correctly;
  5. option errors (missing path, bad width, --heatmap-data without heatmap).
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

BFR = ROOT / "build" / "bfr.exe"


def ensure_runner() -> Path:
    return bfbuild.ensure(BFR)


def run_cli(argv, timeout=120):
    return subprocess.run([str(ensure_runner())] + argv,
                          capture_output=True, timeout=timeout)


def parse_heat_data(text: str) -> dict:
    """Parse --heatmap-data TSV into {section: [(key, value), ...]}."""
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
    """Read a 24-bit BMP and return (w, h, rows) with top-down RGB rows."""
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
        # Bottom-up: logical row y is stored as row h-1-y in the file.
        base = off + (h - 1 - y) * row_bytes
        row = []
        for c in range(w):
            p = base + c * 3
            row.append((b[p + 2], b[p + 1], b[p]))  # BGR -> RGB
        rows.append(row)
    return w, h, rows


class TestHeatmapCounts(unittest.TestCase):
    """Hand-computed program: +++[>++<-]>. (per-step counts)."""

    SRC = "+++[>++<-]>."
    CODE = [1, 1, 1, 1, 3, 3, 3, 3, 3, 3, 1, 1]
    MEM = [(0, 10), (1, 7)]
    PTR = [(0, 13), (1, 11)]  # total = 24 steps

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
        self.assertEqual((w, h), (8, 2))  # 12 commands, 8 cells per row
        # Max count (3) maps to the brightest end (near white); 0 is pure black
        self.assertEqual(rows[0][4], (255, 255, 225))  # command #4, count 3
        # Command #0 has count 1 and must be clearly darker than the max
        r1, g1, b1 = rows[0][0]
        self.assertLess(r1 + g1 + b1, 255 + 255 + 225)

        wm, hm, rm = read_bmp(d / "mem.bmp")
        self.assertEqual((wm, hm), (8, 1))
        wp, hp, rp = read_bmp(d / "ptr.bmp")
        self.assertEqual((wp, hp), (8, 1))
        # Memory [10,7]: 10 is max -> brightest; pointer [13,11] likewise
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
        """Padding cells must be pure black; empty programs produce a valid heatmap."""
        td = Path(tempfile.mkdtemp())
        prog = td / "p.bf"
        prog.write_text(self.SRC, encoding="utf-8")
        r = run_cli(["--quiet", "--heatmap-code", str(td / "c.bmp"),
                     "--heatmap-width", "8", str(prog)])
        self.assertEqual(r.returncode, 0)
        w, h, rows = read_bmp(td / "c.bmp")
        self.assertEqual((w, h), (8, 2))
        # Row 0 has 8 valid cells; row 1 has 4 valid cells and 4 black padding cells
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
        """Without --heatmap-width each bitmap uses ceil(sqrt(N)) columns."""
        td = Path(tempfile.mkdtemp())
        prog = td / "p.bf"
        prog.write_text(self.SRC, encoding="utf-8")
        r = run_cli(["--quiet", "--heatmap-code", str(td / "c.bmp"),
                     "--heatmap-mem", str(td / "m.bmp"),
                     "--heatmap-ptr", str(td / "p.bmp"), str(prog)])
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        # 12 commands: ceil(sqrt(12))=4 columns, 3 rows
        self.assertEqual(read_bmp(td / "c.bmp")[:2], (4, 3))
        # 2 addresses: ceil(sqrt(2))=2 columns, 1 row
        self.assertEqual(read_bmp(td / "m.bmp")[:2], (2, 1))
        self.assertEqual(read_bmp(td / "p.bmp")[:2], (2, 1))


class TestHeatmapDefaultDir(unittest.TestCase):
    def test_heatmap_flag_defaults(self):
        """--heatmap enables all three and writes to <program>_heatmap/ by default."""
        td = Path(tempfile.mkdtemp())
        prog = td / "demo.prog.bf"
        prog.write_text(">" * 20, encoding="utf-8")
        r = run_cli(["--quiet", "--heatmap", str(prog)])
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        outdir = td / "demo.prog_heatmap"
        self.assertTrue(outdir.is_dir())
        self.assertEqual(sorted(p.name for p in outdir.iterdir()),
                         ["code.bmp", "memory.bmp", "pointer.bmp"])
        # 20 commands / 21 addresses: ceil(sqrt(N)) columns, rows just fill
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
        """Works for programs in subdirectories and with an existing output dir."""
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
        """When transfer_loop folds a whole short loop, heatmap counts match the expanded form."""
        data = self._data("+++++[->+<]>.")
        # Commands: +++++ [ - > + < ] > .  The first 5 '+' fold into one op but count 1 each
        self.assertEqual([v for _, v in data["code"]],
                         [1, 1, 1, 1, 1, 1, 5, 5, 5, 5, 5, 1, 1])
        self.assertEqual(data["memory"], [(0, 16), (1, 6)])
        self.assertEqual(data["pointer"], [(0, 21), (1, 12)])
        self.assertEqual(sum(v for _, v in data["pointer"]), 33)

    def test_transfer_loop_folded_multi_add(self):
        """With folded +++ / ++ in the loop body, expanded counts still match per-char counts."""
        data = self._data("++++[->++<]>.")
        self.assertEqual([v for _, v in data["code"]],
                         [1, 1, 1, 1, 1, 4, 4, 4, 4, 4, 4, 1, 1])
        self.assertEqual(data["memory"], [(0, 13), (1, 9)])
        self.assertEqual(data["pointer"], [(0, 17), (1, 14)])
        self.assertEqual(sum(v for _, v in data["pointer"]), 31)
        # Folded and unfolded outputs agree on every section
        b = self._data("++++[->++<]>.", ("--no-fold",))
        self.assertEqual(data, b)

    def test_transfer_patterns_match_no_fold(self):
        """Various transfer_loop shapes: folded and --no-fold outputs agree item by item."""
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
        """Cover 0..4095 then grow right to 4096..6000: the range-diff end
        sentinel must move on growth, or new addresses get a spurious +1."""
        src = ">" * 4000 + "+" + ">" * 2000
        data = self._data(src)
        ptr = dict(data["pointer"])
        self.assertEqual(sum(ptr.values()), 6001)  # 4000 + 1 + 2000
        self.assertEqual(ptr[1], 1)
        self.assertEqual(ptr[4000], 2)  # arrive at and execute '+'
        self.assertEqual(ptr[4001], 1)  # second move segment
        self.assertEqual(ptr[4096], 1)  # cross the 4096 growth boundary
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
