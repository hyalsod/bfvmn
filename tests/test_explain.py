#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for the BF compilation explain HTML report (compiler.py --explain).

Covers:
  1. self-contained HTML with a parseable model satisfying mapping invariants;
  2. BF previews match the generated .bf text, folded and unfolded paths agree;
  3. instruction descriptions cover generated code and function addresses match;
  4. --explain does not run the program; default naming, --explain-out, errors.
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "stage2"))
sys.path.insert(0, str(ROOT / "stage1"))

import bf_explain  # noqa: E402

SRC_C = """\
int main_(void) {
    volatile int n = 4;
    int a[4] = {1, 2, 3, 4};
    int s = 0;
    for (int i = 0; i < n; ++i) s += a[i];
    return s;
}
"""


def parse_model(html_text: str) -> dict:
    marker = '<script id="explain-data" type="application/json">'
    a = html_text.index(marker) + len(marker)
    b = html_text.index("</script>", a)
    return json.loads(html_text[a:b])


def parse_bf_counts(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    return {ch: text.count(ch) for ch in bf_explain.BF_CHARS}


class ExplainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._td = tempfile.TemporaryDirectory()
        cls.td = Path(cls._td.name)
        cls.src = cls.td / "tiny.c"
        cls.src.write_text(SRC_C, encoding="utf-8")

        cls.bf_path = cls.td / "tiny.bf"
        cls.u_html = cls.td / "tiny_u.html"
        cls.bfc_path = cls.td / "tiny.bfc"
        cls.c_html = cls.td / "tiny_c.html"
        cls._compile(["--no-compress", "--explain", "--explain-out",
                      str(cls.u_html), "-o", str(cls.bf_path)])
        cls._compile(["--explain", "--explain-out", str(cls.c_html),
                      "-o", str(cls.bfc_path)])
        cls.u_model = parse_model(cls.u_html.read_text(encoding="utf-8"))
        cls.c_model = parse_model(cls.c_html.read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        cls._td.cleanup()

    @classmethod
    def _compile(cls, extra, stdin=b""):
        r = subprocess.run(
            [sys.executable, str(ROOT / "compiler.py"), str(cls.src),
             "--entry", "main_", *extra],
            input=stdin, capture_output=True, timeout=120)
        if r.returncode != 0:
            raise AssertionError(
                f"compile failed rc={r.returncode}: "
                f"{r.stderr.decode('utf-8', 'replace')[-800:]}")
        return r

    def test_html_is_self_contained(self):
        html_text = self.u_html.read_text(encoding="utf-8")
        for needle in ("BF 编译解释", "explain-data", "BF 文件结构总览",
                       "stage1 微指令"):
            self.assertIn(needle, html_text)
        self.assertNotIn("<script src", html_text)
        self.assertNotIn("<link ", html_text)
        self.assertNotIn("http://", html_text)
        self.assertNotIn("https://", html_text)

    def test_model_partitions_bf_and_parts(self):
        m = self.u_model
        n = m["bf_commands"]
        self.assertEqual(n, self.bf_path.stat().st_size)
        self.assertEqual(m["format"], "bf")
        self.assertEqual(sum(m["bf_counts"].values()), n)
        self.assertEqual(m["bf_counts"], parse_bf_counts(self.bf_path))

        pos = 0
        for i, seg in enumerate(m["segments"]):
            self.assertEqual(seg["id"], i)
            self.assertEqual(seg["start"], pos)
            self.assertGreater(seg["end"], seg["start"])
            self.assertEqual(seg["chars"], seg["end"] - seg["start"])
            self.assertGreater(seg["s1"]["n_ops"], 0)
            self.assertEqual(
                sum(v for _k, v in seg["s1"]["ops"]), seg["s1"]["n_ops"])
            self.assertTrue(seg["s1"]["preview"])
            self.assertTrue(seg["bf_preview"])
            pos = seg["end"]
        self.assertEqual(pos, n)

        pos = 0
        seen_ids = []
        for i, p in enumerate(m["parts"]):
            self.assertEqual(p["id"], i)
            self.assertEqual(p["start"], pos)
            self.assertGreater(p["end"], p["start"])
            self.assertEqual(p["chars"], p["end"] - p["start"])
            self.assertGreater(p["pct"], 0)
            self.assertTrue(p["desc"])
            self.assertTrue(p["seg_ids"])
            self.assertEqual(p["start"], m["segments"][p["seg_ids"][0]]["start"])
            self.assertEqual(p["end"], m["segments"][p["seg_ids"][-1]]["end"])
            seen_ids.extend(p["seg_ids"])
            pos = p["end"]
        self.assertEqual(pos, n)
        self.assertEqual(seen_ids, list(range(len(m["segments"]))))

        kinds = {p["kind"] for p in m["parts"]}
        self.assertIn("init", kinds)
        self.assertIn("dispatch_head", kinds)
        self.assertIn("dispatch_tail", kinds)
        self.assertIn("block", kinds)
        self.assertIn("mem_load", kinds)

    def test_instruction_semantics_and_functions(self):
        m = self.u_model
        insn_segs = [s for s in m["segments"] if s["kind"] == "insn"]
        self.assertTrue(insn_segs)
        for seg in insn_segs:
            self.assertTrue(seg["asm"])
            self.assertTrue(seg["addr_hex"])
            self.assertGreater(seg["line"], 0)
            self.assertTrue(seg["symbol"])
            self.assertTrue(seg["insn_desc"], seg["asm"])
            self.assertNotIn("other", seg["kind"])
        funcs = [f["name"] for f in m["functions"]]
        self.assertIn("main_", funcs)
        total_insns = sum(f["insns"] for f in m["functions"])
        self.assertEqual(total_insns, m["stats"]["asm_insns"])
        self.assertEqual(total_insns, len({s["addr_hex"] for s in insn_segs}))

    def test_bf_preview_matches_generated_text(self):
        text = self.bf_path.read_text(encoding="utf-8")
        m = self.u_model
        for seg in m["segments"]:
            head = seg["bf_preview"]
            s, e = seg["start"], seg["end"]
            self.assertEqual(head, text[s:s + len(head)],
                             f"segment {seg['id']} preview mismatch")
            if seg["bf_truncated"]:
                self.assertEqual(len(head), 160)
                self.assertGreater(e - s, len(head))
            else:
                self.assertEqual(len(head), e - s)

    def test_compressed_and_uncompressed_models_match(self):
        self.assertEqual(self.c_model["bf_commands"], self.u_model["bf_commands"])
        for key in ("bf_counts", "stats", "parts", "segments", "functions",
                    "stage1_top", "s1_lines"):
            self.assertEqual(self.c_model[key], self.u_model[key], key)
        self.assertEqual(self.c_model["format"], "bfc")
        self.assertEqual(self.c_model["compressed_size"],
                         self.bfc_path.stat().st_size)

    def test_default_output_name_and_custom_output_without_run(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            out = d / "prog.bfc"
            r = self._compile(["--explain", "--explain-out", str(d / "custom.html"),
                               "-o", str(out)])
            # Without --run: stdout is only the output path, no execution.
            self.assertEqual(r.stdout.decode("utf-8", "replace").strip(), str(out))
            self.assertTrue((d / "custom.html").exists())
            self.assertFalse((d / "prog_explain.html").exists())

            r = self._compile(["--explain", "-o", str(d / "auto.bfc")])
            self.assertTrue((d / "auto_explain.html").exists())
            model = parse_model(
                (d / "auto_explain.html").read_text(encoding="utf-8"))
            self.assertEqual(model["format"], "bfc")
            self.assertEqual(model["stats"]["segments"],
                             len(self.u_model["segments"]))

    def test_explain_option_validation(self):
        r = subprocess.run(
            [sys.executable, str(ROOT / "compiler.py"), str(self.src),
             "--explain-out", str(self.td / "x.html")],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--explain-out requires --explain", r.stderr)


class DescribeRv32Tests(unittest.TestCase):
    def test_common_instructions(self):
        cases = [
            ("addi\tsp,sp,-48", "sp = sp + -48"),
            ("lw\tt2,12(a0)", "从内存 [a0 + 12] 读取"),
            ("sw\ts0,44(sp)", "向内存 [sp + 44] 写入 s0"),
            ("beq\ts6,t0,.L2", "若 s6 == t0"),
            ("bgtu\ta0,s4,.L29", "若 a0 >（无符号） s4"),
            ("jal\tra,foo", "返回地址"),
            ("call\tprintf.constprop.0", "调用 printf.constprop.0"),
            ("ecall", "系统调用"),
            ("mul\ta0,a1,a2", "RV32M"),
            ("lui\tt5,%hi(.LANCHOR0)", "<< 12"),
            ("slli\ts6,s6,2", "逻辑左移 2 位"),
        ]
        for text, needle in cases:
            with self.subTest(text=text):
                self.assertIn(needle, bf_explain.describe_rv32(text))

    def test_unknown_returns_empty(self):
        self.assertEqual(bf_explain.describe_rv32("frobnicate x1, x2"), "")
        self.assertEqual(bf_explain.describe_rv32(""), "")


if __name__ == "__main__":
    unittest.main()
