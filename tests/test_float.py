"""End-to-end checks for floating-point examples.

Two groups:
* ``float_fold.c`` / ``float_bits.c`` run end to end and must print exact
  IEEE 754 bit patterns (constant folding and integer-only memory/sign ops).
* ``float_arith.c`` / ``float_compare.c`` / ``float_convert.c`` use volatile
  runtime operands, so gcc emits soft-float libgcc helper calls.  The RV32I
  pipeline is ``-nostdlib``; the assembler must fail with an explicit
  undefined-symbol diagnostic mentioning the helper and libgcc.
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FOLD_OUT = """\
40700000
40580000
3eaaaaab
40600000
7f800000
ff800000
7fc00000
00000000
3ffc0000
33333334
3fd33333
00000003
fffffffe
cmp=111
"""

BITS_OUT = """\
3fc00000
00000000
80000000
3dcccccd
3dcccccd
00000001
80000001
7f7fffff
7f800000
7fc00000
3e800000
bfc00000
9999999a
3fb99999
00000000
80000000
00000001
00000000
ffffffff
7fefffff
00000000
bff80000
"""


class FloatExamplesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT))
        try:
            from compiler import find_gcc
            find_gcc()
        except SystemExit:
            raise unittest.SkipTest("RISC-V GCC is not installed")

    def compile(self, name, timeout=90):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / (name + ".bf")
            return subprocess.run(
                [sys.executable, str(ROOT / "compiler.py"),
                 str(ROOT / "examples" / (name + ".c")),
                 "--entry", "main_", "--no-compress", "-o", str(out)],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout)

    def run_example(self, name, timeout=90):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / (name + ".bf")
            return subprocess.run(
                [sys.executable, str(ROOT / "compiler.py"),
                 str(ROOT / "examples" / (name + ".c")),
                 "--entry", "main_", "--no-compress", "-o", str(out), "--run"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout)

    def test_constant_fold_runs(self):
        r = self.run_example("float_fold")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, FOLD_OUT, r.stderr)

    def test_bits_and_sign_runs(self):
        r = self.run_example("float_bits")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, BITS_OUT, r.stderr)

    def assert_softfloat_boundary(self, name, helper):
        r = self.compile(name)
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn("未定义的符号: " + helper, r.stderr)
        self.assertIn("libgcc", r.stderr)

    def test_runtime_arith_boundary(self):
        self.assert_softfloat_boundary("float_arith", "__addsf3")

    def test_runtime_compare_boundary(self):
        self.assert_softfloat_boundary("float_compare", "__nesf2")

    def test_runtime_convert_boundary(self):
        self.assert_softfloat_boundary("float_convert", "__floatsisf")


if __name__ == "__main__":
    unittest.main()
