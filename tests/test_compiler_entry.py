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
from rvasm import assemble

sys.path.insert(0, str(ROOT / "stage1"))
from ref_s1 import run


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

    def test_shared_indirect_jump(self):
        asm = assemble("""
target:
    li a7, 11
    jr a0
main:
    mv t0, ra
    li a0, 1
    jalr a0, 0(a0)
resume:
    li a1, 21
    jr t0
""")
        compiler = RV32Compiler(asm.image, asm.symbols, asm.entry_addr,
                                sections=asm.symbol_json["sections"])
        tape = run(compiler.gen(), limit=10000).tapes[0]
        self.assertEqual(tape[10], asm.symbols["resume"]["addr"])
        self.assertEqual(tape[11], 21)
        self.assertEqual(tape[17], 11)

    def test_indirect_jump_table_size_scales_with_blocks(self):
        def size(jumps):
            asm = assemble("main:\n" + "jr t0\n" * jumps)
            compiler = RV32Compiler(asm.image, asm.symbols, asm.entry_addr)
            return len(compiler.gen())

        self.assertLess(size(96), 3 * size(48))

    def test_syscall_service_keeps_dynamic_numbers(self):
        def compile_call(load_number):
            asm = assemble(f"main:\n{load_number}\necall\nret\n")
            compiler = RV32Compiler(asm.image, asm.symbols, asm.entry_addr,
                                    sections=asm.symbol_json["sections"], linux_syscalls=True)
            return compiler, compiler.gen()

        known, compact = compile_call("li a7, 64")
        dynamic, general = compile_call("mv a7, a0")
        self.assertEqual(known.linux_syscall_numbers(), {64, 93})
        self.assertIsNone(dynamic.linux_syscall_numbers())
        self.assertLess(len(compact), len(general) // 2)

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
