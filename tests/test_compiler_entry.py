"""Entry selection must never silently start at address zero."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from compiler import find_gcc, resolve_entry
from rv32i_to_s1 import LowerError, RV32Compiler


class EntryTest(unittest.TestCase):
    def test_resolution(self):
        meta = {
            "symbols": {"main_": {"addr": 0}, "main": {"addr": 4},
                        "_start": {"addr": 8}, "data": {"addr": 12}},
            "sections": {".text": {"addr": 0, "size": 12, "flags": "ax"},
                         ".data": {"addr": 12, "size": 4, "flags": "aw"}},
        }
        self.assertEqual(resolve_entry(meta, None), ("_start", 8))
        self.assertEqual(resolve_entry(meta, "main_"), ("main_", 0))
        del meta["symbols"]["_start"]
        self.assertEqual(resolve_entry(meta, None), ("main", 4))
        del meta["symbols"]["main"]
        self.assertEqual(resolve_entry(meta, None), ("main_", 0))
        for name in ("missing", "data"):
            with self.subTest(name=name), self.assertRaises(SystemExit):
                resolve_entry(meta, name)
        with self.assertRaises(SystemExit):
            resolve_entry({"symbols": {}}, None)

    def test_lowerer_rejects_non_code_entry(self):
        with self.assertRaises(LowerError):
            RV32Compiler(bytes.fromhex("67800000"), {}, 4)

    def test_cli_default_and_missing_entries(self):
        try:
            find_gcc()
        except SystemExit:
            self.skipTest("RISC-V GCC is not installed")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            src = path / "test.c"
            out = path / "test.bfc"
            src.write_text("int unused(void) { return 99; } "
                           "int main_(void) { return 7; } int data = 1;",
                           encoding="ascii")

            def compile(*args):
                return subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "compiler.py"),
                                       str(src), "-o", str(out), *args],
                                      capture_output=True, text=True, encoding="utf8",
                                      errors="replace", timeout=180)

            p = compile("--linux-syscalls", "--run")
            self.assertEqual(p.returncode, 7, p.stderr)
            self.assertIn("自动选择 main_", p.stderr)
            out.unlink(missing_ok=True)
            for entry, message in (("missing", "未定义"), ("data", "可执行代码")):
                p = compile("--entry", entry)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn(message, p.stderr)
                self.assertFalse(out.exists())
            src.write_text("int only(void) { return 1; }", encoding="ascii")
            p = compile()
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("找不到入口符号", p.stderr)
            self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
