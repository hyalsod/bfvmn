"""Compare bfr's optional word backend with execution of the same BF bytes.

Run from the repository root after python stage0/build.py. BFR overrides
the executable. Output each of the four lanes to observe high bits without
requesting a raw tape dump, which intentionally selects the interpreter.
The input programs are ordinary BF or BFC without a symbol table or hints.
One-byte edits, out-of-layout memory and partial execution must retain BF
semantics even when the rest of a fragment resembles a supported macro.
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "stage0"), str(ROOT / "stage1")]

import bfc
import build
from s1_to_bf import Translator

WORD_OUT = " .1 H1#8 .1 H1#8 .1 H1#8 .1 "


class WordBackendTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runner = os.environ.get("BFR") or build.ensure()

    def compare(self, source, *, options=(), backend="word", status=0, data=b"", raw=False,
                packed=False):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ("program.bfc" if packed else "program.bf")
            if packed:
                encoder = bfc.Compressor()
                Translator(sink=encoder.write).stream(source)
                path.write_bytes(encoder.finish())
            else:
                path.write_text(source if raw else Translator().run(source), encoding="ascii")
            results = []
            for mode in ("interp", "word"):
                result = subprocess.run(
                    [self.runner, "--quiet", "--stats-json", "--no-cache", "--backend", mode,
                     *options, path], input=data, capture_output=True, timeout=45)
                self.assertEqual(result.returncode, status, result.stderr[-500:])
                stats = json.loads(result.stderr.splitlines()[-1])
                results.append((result.stdout, stats))
            ref, actual = results
            self.assertEqual(actual[0], ref[0])
            self.assertEqual(actual[1]["backend"], backend)
            for key in ("program_commands", "program_ops", "stop", "guest_status", "output_bytes"):
                self.assertEqual(actual[1][key], ref[1][key], key)
            for key in ("steps", "min_addr", "max_addr", "tape_span", "tape_capacity"):
                self.assertEqual(actual[1][key], None if backend == "word" else ref[1][key], key)
            if backend == "word":
                self.assertIsNone(actual[1]["steps_per_second"])
                self.assertGreater(actual[1]["estimated_bf_steps"], 0)
                for rate, count in (("word_ops_per_second", "dispatched_ops"),
                                    ("estimated_bf_steps_per_second", "estimated_bf_steps")):
                    # JSON rounds the duration to microseconds and rates to integers.
                    elapsed = actual[1]["run_seconds"]
                    speed = actual[1][rate]
                    if speed == -1:
                        self.assertLessEqual(elapsed, 0.0001)
                    else:
                        self.assertGreaterEqual(elapsed, 0.0001)
                        self.assertAlmostEqual(speed * elapsed, actual[1][count],
                                               delta=(speed + 1) * 0.5e-6 + elapsed * 0.5)
            else:
                self.assertNotIn("word_ops_per_second", actual[1])
                self.assertNotIn("estimated_bf_steps", actual[1])
                self.assertNotIn("estimated_bf_steps_per_second", actual[1])
            return actual[0]

    def test_word_speed_display_and_loop_counts(self):
        # The inner loop executes 15 times. The output returns to Rust,
        # and the trailing pointer run adds BF work without a dispatch.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "loop.bf"
            path.write_text("+++++[>+++[>++<-]<-]>>.>>", encoding="ascii")

            def run(*options):
                result = subprocess.run([self.runner, "--no-cache", *options, path],
                                        capture_output=True, check=True, timeout=15)
                self.assertEqual(result.stdout, b"\x1e")
                return result.stderr.decode()

            word = json.loads(run("--word", "--quiet", "--stats-json"))
            reference = json.loads(run("--interp", "--quiet", "--stats-json"))
            self.assertEqual(word["dispatched_ops"], 68)
            self.assertEqual(word["estimated_bf_steps"], reference["steps"])
            self.assertIsNone(word["steps"])
            self.assertIsNone(word["steps_per_second"])
            report = run("--word")
            self.assertIn("[bfr] word speed:", report)
            self.assertIn("[bfr] speed     :", report)
            self.assertIn("(estimated BF)", report)
            self.assertNotIn("[bfr] jit ", report)
            self.assertEqual("[bfr] word code :" in report, word["jit_code_bytes"] > 0)
            self.assertNotIn("estimated BF", run("--interp"))

    def test_arithmetic_and_comparisons(self):
        parts = []
        for op in "qr&|^st*deu":
            for src in (0, 1, 5):
                parts.append(f"k1#0x800000ff >1 k1#0xffffffff >1#4 k1#259 <1#5 "
                             f"k1#0x800000ff >1#2 z1 <1#2 {op}1@{src}" + WORD_OUT)
        for op in "de":
            parts.append(f">1 z1 <1 k1#0x80010203 {op}1@1" + WORD_OUT)
        self.compare(" ".join(parts))

    def test_constants_and_lanes(self):
        parts = []
        for v in (0, 1, 2, 255, 256, 0x0101ff00, 0x80ff00ff, 0xffffff01, 0xffffffff):
            for op in "aAOXLJ":
                parts.append(f"k1#0x80aafe35 {op}1#{v}" + WORD_OUT)
            parts.append(f">1 k1#{v} <1 c1@1 X1#{v} L1#1 .1 c1@1 L1#{v} .1 ")
        for lane in range(4):
            parts.append(f">1 k1#0x805533fa <1 c1@1 H1#{8*lane} A1#255 L1#128 .1 "
                         f"c1@1 H1#{8*lane} A1#0xff00ff" + WORD_OUT)
        self.compare(" ".join(parts))

    def test_io_shifts_and_nested_loops(self):
        source = ",1 {1 -1 >1 k1#256 [1 .1 z1 ]1 <1 }1 ,1 .1 ~1" + WORD_OUT
        for op in "GHI":
            for n in (1, 7, 8, 15, 16, 24, 31):
                source += f"k1#0x81239876 {op}1#{n}" + WORD_OUT
        self.compare(source, data=b"\x02", packed=True)

    def test_walks_and_sparse_data(self):
        self.compare("Y1@2550:11223344 k1#0 f1@2550 >1" + WORD_OUT +
                     "<1 k1#0x0102 >1 k1#0x123456fe <1 F1@256 >1 z1 <1 f1@256 >1" +
                     WORD_OUT + "<1 k1#0x10203 >1 k1#0x87654321 <1 F1%65792 "
                     ">1 z1 <1 f1%65792 >1" + WORD_OUT, packed=True)
        self.compare("k1#1 f1@256", options=("--max-tape", str(257 * 64)), status=1)

    def test_observable_scratch_and_fallback(self):
        bf = Translator().run("k1#0xabbcddff >1 c1@0 .1")
        self.compare(bf + ">" * 12 + "+.", raw=True, backend="interp")
        # Break a restoring transfer while keeping it terminating.
        edited = bf.replace("[->", "[--->", 1)
        self.assertNotEqual(edited, bf)
        self.compare(edited, raw=True, backend="interp")
        self.compare("+.->+[<]>.", raw=True, backend="interp")
        self.compare("k1#255 .1", options=("--max-steps", "2"), backend="interp", status=3)
        for option in ("--allow-negative", "--no-fold", "--no-opt"):
            self.compare("k1#42 .1", options=(option,), backend="interp")
        with tempfile.TemporaryDirectory() as folder:
            dump = Path(folder) / "tape"
            self.compare("k1#42 .1", options=("--dump-tape", dump), backend="interp")
            self.assertEqual(dump.read_bytes()[0], 42)

    def test_cached_input_and_tracing(self):
        # A populated ordinary cache must not hide the folded macro stream.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "program.bf"
            path.write_text(Translator().run("k1#65 .1"), encoding="ascii")

            def run(*options):
                result = subprocess.run([self.runner, "--quiet", "--stats-json", *options, path],
                                        capture_output=True, check=True, timeout=15)
                self.assertEqual(result.stdout, b"A")
                return json.loads(result.stderr.splitlines()[-1])

            ref = run()
            self.assertEqual(ref["backend"], "interp")
            cache = path.with_suffix(".bfr_cache")
            original = cache.read_bytes()
            self.assertEqual(run("--word")["backend"], "word")
            self.assertEqual(cache.read_bytes(), original)
            trace = run("--word", "--heatmap-code", Path(folder) / "code.bmp")
            self.assertEqual(trace["backend"], "trace")
            self.assertEqual(trace["steps"], ref["steps"])
            self.assertEqual(run("--word", "--max-tape", "129")["backend"], "interp")


if __name__ == "__main__":
    unittest.main()
