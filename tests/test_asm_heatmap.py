#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for assembly-level code heatmap mapping and reports.

Covers:
  1. rvasm symbol JSON exports instructions (addr/size/line/text);
  2. deterministic BF region mapping covering all commands with no gaps;
  3. bfr region counts match per-character counts (folded and --no-fold);
  4. --asm-heatmap HTML report and model JSON agree with total steps;
  5. explicit errors for invalid region maps and options.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "stage0"))
sys.path.insert(0, str(ROOT / "stage2"))
sys.path.insert(0, str(ROOT))

import build as bfbuild  # noqa: E402
import rvasm  # noqa: E402

BFR = ROOT / "build" / "bfr.exe"
SRC_C = """\
int main_(void) {
    volatile int n = 4;
    int a[4] = {1, 2, 3, 4};
    int s = 0;
    for (int i = 0; i < n; ++i) s += a[i];
    return s;
}
"""


def ensure_runner() -> Path:
    return bfbuild.ensure(BFR)


def run_cli(argv, timeout=180):
    return subprocess.run([str(ensure_runner())] + argv,
                          capture_output=True, timeout=timeout)


def parse_map(path: Path):
    entries = []
    for line in path.read_text(encoding="ascii").splitlines():
        if not line or line.startswith("#"):
            continue
        s, e, r = [int(x) for x in line.split("\t")]
        entries.append((s, e, r))
    return entries


def parse_region_counts(path: Path):
    counts = {}
    total = None
    for line in path.read_text(encoding="ascii").splitlines():
        if not line or line.startswith("#region"):
            continue
        if line.startswith("#total\t"):
            total = int(line.split("\t")[1])
            continue
        a, b = line.split("\t")
        counts[int(a)] = int(b)
    return counts, total


class TestAssemblerListing(unittest.TestCase):
    def test_instructions_metadata(self):
        src = "\t.text\nmain:\n\tnop\n\taddi a0,a0,1\n\tcall target\n" \
              "target:\n\tret\n"
        res = rvasm.assemble(src, "<test>", base=0, entry="main")
        insns = res.symbol_json.get("instructions", [])
        self.assertTrue(insns, "符号表 JSON 应包含 instructions")
        self.assertEqual([i["addr"] for i in insns], [0, 4, 8, 16])
        self.assertEqual([i["size"] for i in insns], [4, 4, 8, 4])
        self.assertEqual([i["line"] for i in insns], [3, 4, 5, 7])
        self.assertEqual(insns[2]["text"], "call target")
        for it in insns:
            for key in ("addr", "size", "line", "text", "section"):
                self.assertIn(key, it)


class TestRegionAggregation(unittest.TestCase):
    """Exact aggregation for bfr --heatmap-region-map/--heatmap-region-data."""

    SRC = "+++[>++<-]>."
    CODE = [1, 1, 1, 1, 3, 3, 3, 3, 3, 3, 1, 1]

    def _run(self, map_text, extra=()):
        td = tempfile.mkdtemp()
        d = Path(td)
        prog = d / "p.bf"
        prog.write_text(self.SRC, encoding="utf-8")
        mp = d / "map.tsv"
        mp.write_text(map_text, encoding="ascii")
        counts_path = d / "counts.tsv"
        r = run_cli(["--quiet", "--stats-json",
                     "--heatmap-region-map", str(mp),
                     "--heatmap-region-data", str(counts_path),
                     "--max-steps", "0", *extra, str(prog)])
        return d, mp, counts_path, r

    def test_exact_partition(self):
        # 0..4 -> r0, 4..10 -> r1, 10..12 -> r2
        mp = "#start\tend\tregion\n0\t4\t0\n4\t10\t1\n10\t12\t2\n"
        d, _mp, counts_path, r = self._run(mp)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        counts, total = parse_region_counts(counts_path)
        self.assertEqual(counts, {0: sum(self.CODE[0:4]),
                                  1: sum(self.CODE[4:10]),
                                  2: sum(self.CODE[10:12])})
        self.assertEqual(counts, {0: 4, 1: 18, 2: 2})
        self.assertEqual(total, sum(self.CODE))
        stats = json.loads([ln for ln in r.stderr.decode("utf-8", "replace").splitlines()
                            if ln.startswith("{")][-1])
        self.assertEqual(stats["steps"], sum(self.CODE))

    def test_fold_invariance(self):
        mp = "0 4 0\n4 10 1\n10 12 2\n"
        d1, _, c1, r1 = self._run(mp)
        d2, _, c2, r2 = self._run(mp, ("--no-fold",))
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(c1.read_bytes(), c2.read_bytes())

    def test_overlapping_or_gapped_map_rejected(self):
        bad_maps = [
            ("0\t4\t0\n5\t12\t1\n", "region map"),
            ("0\t4\t0\n3\t12\t1\n", "region map"),
            ("0\t4\t0\n4\t13\t1\n", "out of bounds"),
            ("0\t4\t0\n4\t12\t1\n7\t9\t2\n", "region map"),
        ]
        for mp, needle in bad_maps:
            with self.subTest(map=mp):
                _d, _mp, _c, r = self._run(mp)
                self.assertNotEqual(r.returncode, 0)
                err = r.stderr.decode("utf-8", "replace")
                self.assertIn("error:", err)
                self.assertIn(needle, err)

    def test_option_validation(self):
        td = Path(tempfile.mkdtemp())
        prog = td / "p.bf"
        prog.write_text(self.SRC, encoding="utf-8")
        mp = td / "map.tsv"
        mp.write_text("0 12 0\n", encoding="ascii")
        out = td / "c.tsv"
        cases = [
            (["--heatmap-region-map", str(mp), str(prog)], "together"),
            (["--heatmap-region-data", str(out), str(prog)], "together"),
            (["--heatmap-region-map", "", "--heatmap-region-data", str(out),
              str(prog)], "empty"),
            (["--heatmap-region-map", str(td / "missing.tsv"),
              "--heatmap-region-data", str(out), str(prog)], "cannot open"),
        ]
        for argv, needle in cases:
            with self.subTest(argv=argv):
                r = run_cli(["--quiet"] + argv)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(needle, r.stderr.decode("utf-8", "replace"))


class TestCompilerAsmHeatmap(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from compiler import find_gcc
            find_gcc()
        except SystemExit:
            raise unittest.SkipTest("RISC-V GCC is not installed")

    def _compile(self, td: Path, out_name: str, *extra):
        src = td / "prog.c"
        src.write_text(SRC_C, encoding="utf-8")
        out = td / out_name
        r = subprocess.run(
            [sys.executable, str(ROOT / "compiler.py"), str(src),
             "--entry", "main_", "--asm-heatmap", "-o", str(out), *extra],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=180)
        return src, out, r

    def _check_artifacts(self, out: Path):
        heat_dir = out.with_name(out.stem + "_heatmap")
        for name in ("report.html", "asm_heatmap.json", "region_map.tsv",
                     "region_counts.tsv", "program.s"):
            self.assertTrue((heat_dir / name).exists(), f"缺少 {name}")
        model = json.loads((heat_dir / "asm_heatmap.json").read_text(encoding="utf-8"))
        bf_n = model["bf_commands"]
        steps = model["stats"]["steps"]
        self.assertGreater(bf_n, 0)
        self.assertGreater(steps, 0)
        self.assertGreater(len(model["rows"]), 0)
        self.assertGreater(len(model["misc"]), 0)

        entries = parse_map(heat_dir / "region_map.tsv")
        pos = 0
        for s, e, rid in entries:
            self.assertEqual(s, pos, "映射必须无缝覆盖 [0, bf_commands)")
            self.assertGreater(e, s)
            self.assertGreaterEqual(rid, 0)
            pos = e
        self.assertEqual(pos, bf_n)

        counts, total = parse_region_counts(heat_dir / "region_counts.tsv")
        self.assertEqual(total, steps)
        self.assertEqual(sum(counts.values()), steps)
        # Every listed range must lie within [0, bf_commands) and match char counts.
        region_ids = {rid for _, _, rid in entries}
        for row in model["rows"]:
            rid = row["region_id"]
            if rid is None:
                self.assertEqual(row["exec"], 0)
                self.assertEqual(row["chars"], 0)
                self.assertEqual(row["ranges"], [])
                continue
            self.assertIn(rid, region_ids)
            self.assertEqual(row["exec"], counts[rid])
            chars = 0
            for s, e in row["ranges"]:
                self.assertTrue(0 <= s < e <= bf_n)
                chars += e - s
            self.assertEqual(chars, row["chars"])
            self.assertGreater(row["chars"], 0)
        sum_region_exec = sum(r["exec"] for r in model["rows"]) + \
            sum(r["exec"] for r in model["misc"])
        self.assertEqual(sum_region_exec, steps)

        page = (heat_dir / "report.html").read_text(encoding="utf-8")
        self.assertNotIn("__DATA_JSON__", page)
        start = page.index('<script id="heatmap-data" type="application/json">')
        start = page.index(">", start) + 1
        end = page.index("</script>", start)
        embedded = json.loads(page[start:end])
        self.assertEqual(len(embedded["rows"]), len(model["rows"]))
        self.assertEqual(embedded["stats"]["steps"], steps)
        return model, entries, counts

    def test_end_to_end_and_deterministic(self):
        td1 = Path(tempfile.mkdtemp())
        td2 = Path(tempfile.mkdtemp())
        src1, out1, r1 = self._compile(td1, "prog.bfc")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        model1, entries1, counts1 = self._check_artifacts(out1)

        # Recompiling the same source must yield byte-identical maps and counts.
        src2 = td2 / "prog.c"
        src2.write_text(SRC_C, encoding="utf-8")
        out2 = td2 / "prog.bfc"
        r2 = subprocess.run(
            [sys.executable, str(ROOT / "compiler.py"), str(src2),
             "--entry", "main_", "--asm-heatmap", "-o", str(out2)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=180)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        h1 = out1.with_name(out1.stem + "_heatmap")
        h2 = out2.with_name(out2.stem + "_heatmap")
        self.assertEqual((h1 / "region_map.tsv").read_bytes(),
                         (h2 / "region_map.tsv").read_bytes())
        self.assertEqual((h1 / "region_counts.tsv").read_bytes(),
                         (h2 / "region_counts.tsv").read_bytes())
        model2 = json.loads((h2 / "asm_heatmap.json").read_text(encoding="utf-8"))
        self.assertEqual(model1["bf_commands"], model2["bf_commands"])
        self.assertEqual([(r["addr"], r["ranges"]) for r in model1["rows"]],
                         [(r["addr"], r["ranges"]) for r in model2["rows"]])
        self.assertEqual(entries1, parse_map(h2 / "region_map.tsv"))

    def test_explicit_dir_and_option_errors(self):
        td = Path(tempfile.mkdtemp())
        src = td / "prog.c"
        src.write_text(SRC_C, encoding="utf-8")
        custom = td / "my_heat"
        out = td / "prog.bfc"
        r = subprocess.run(
            [sys.executable, str(ROOT / "compiler.py"), str(src),
             "--entry", "main_", "--asm-heatmap", "--asm-heatmap-dir",
             str(custom), "-o", str(out)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=180)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((custom / "report.html").exists())
        self.assertFalse(out.with_name(out.stem + "_heatmap").exists())

        bad = subprocess.run(
            [sys.executable, str(ROOT / "compiler.py"), str(src),
             "--asm-heatmap-dir", str(custom)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("--asm-heatmap-dir requires --asm-heatmap", bad.stderr)


if __name__ == "__main__":
    unittest.main()
