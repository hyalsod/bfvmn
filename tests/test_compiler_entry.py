"""Entry selection must never silently start at address zero."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import compiler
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

    def test_csr_atomic_and_kernel_mmio(self):
        def I(op, rd, f3, rs1, imm):
            return ((imm & 0xFFF) << 20) | (rs1 << 15) | (f3 << 12) | (rd << 7) | op

        def S(f3, rs1, rs2, imm):
            return (((imm >> 5) & 0x7F) << 25) | (rs2 << 20) | (rs1 << 15) | \
                   (f3 << 12) | ((imm & 0x1F) << 7) | 0x23

        def U(op, rd, imm20):
            return ((imm20 & 0xFFFFF) << 12) | (rd << 7) | op

        def amo(f5, rd, f3, rs1, rs2):
            return (f5 << 27) | (rs2 << 20) | (rs1 << 15) | (f3 << 12) | (rd << 7) | 0x2F

        def csr(f3, rd, number, rs1):
            return (number << 20) | (rs1 << 15) | (f3 << 12) | (rd << 7) | 0x73

        words = [
            U(0x37, 1, 0x10000), I(0x13, 2, 0, 0, 65), S(2, 1, 2, 0),  # UART 'A'
            U(0x37, 3, 0x80000), I(0x13, 3, 0, 3, 256), I(0x13, 4, 0, 0, 7),
            amo(0x00, 5, 2, 3, 4),                                      # amoadd 5+7
            amo(0x02, 6, 2, 3, 0), amo(0x03, 7, 2, 3, 4),               # lr/sc
            csr(1, 8, 0x340, 4), csr(1, 9, 0x340, 8),                   # mscratch
            0x00100073,                                                 # ebreak
        ]
        code = b"".join(w.to_bytes(4, "little") for w in words)
        image = bytearray(0x104)
        image[:len(code)] = code
        image[0x100:0x104] = (5).to_bytes(4, "little")
        sections = {
            ".text": {"addr": 0x80000000, "size": len(code), "flags": "ax"},
            ".data": {"addr": 0x80000100, "size": 4, "flags": "aw"},
        }
        compiler = RV32Compiler(bytes(image), {}, 0x80000000, base=0x80000000,
                                sections=sections, kernel_mode=True)
        res = run(compiler.gen(), limit=200000)
        tape = res.tapes[0]
        self.assertEqual(res.out, b"A")
        self.assertEqual(tape[11], 0x80200000)
        self.assertEqual(tape[5], 5)
        self.assertEqual(tape[6], 12)
        self.assertEqual(tape[7], 0)
        self.assertEqual(tape[8], 0)
        self.assertEqual(tape[9], 7)
        self.assertEqual(tape[compiler.memory_cells[0x80000100]], 7)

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

        # Both sizes use the binary dispatch tree (above DISPATCH_LIMIT=64).
        self.assertLess(size(192), 3 * size(96))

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

    def test_linux_startup_builds_argc_argv(self):
        asm = assemble("""
main:
    mv t0, a0
    mv t1, a1
    lw t2, 0(a1)
    lw t3, 4(a1)
    ret
""")
        compiler = RV32Compiler(asm.image, asm.symbols, asm.entry_addr,
                                sections=asm.symbol_json["sections"],
                                linux_syscalls=True)
        args = [b"guest", b"alpha", b"beta"]
        reply = b"BFI1" + len(args).to_bytes(4, "little")
        for arg in args:
            reply += len(arg).to_bytes(4, "little") + arg
        result = run(compiler.gen(), reply, limit=5_000_000)
        tape = result.tapes[0]
        self.assertEqual(tape[5], 3)  # t0 = argc
        self.assertEqual(tape[6], compiler.sp_init + 4)  # t1 = argv
        self.assertEqual(tape[7], compiler.init_arg_base)  # t2 = argv[0]
        self.assertEqual(tape[28], compiler.init_arg_base + len(args[0]) + 1)
        self.assertEqual(tape[compiler.memory_cells[compiler.init_arg_base]],
                         int.from_bytes(b"gues", "little"))

    def test_linux_startup_populates_initial_stack(self):
        asm = assemble("""
_start:
    lw t0, 0(sp)
    addi t1, sp, 4
    lw t2, 0(t1)
    lw t3, 4(t1)
    lw t4, 8(t1)
    lw t5, 12(t1)
    ret
""")
        compiler = RV32Compiler(asm.image, asm.symbols, 0,
                                sections=asm.symbol_json["sections"],
                                linux_syscalls=True)
        args = [b"guest", b"alpha"]
        reply = b"BFI1" + len(args).to_bytes(4, "little")
        for arg in args:
            reply += len(arg).to_bytes(4, "little") + arg
        tape = run(compiler.gen(), reply, limit=5_000_000).tapes[0]
        self.assertEqual(tape[5], 2)
        self.assertEqual(tape[6], compiler.sp_init + 4)
        self.assertEqual(tape[7], compiler.init_arg_base)
        self.assertEqual(tape[28], compiler.init_arg_base + len(args[0]) + 1)
        self.assertEqual(tape[29], 0)  # argv[argc]
        self.assertEqual(tape[30], 0)  # envp[0]

    def test_linux_startup_bank_does_not_cross_16bit_index_limit(self):
        asm = assemble("main:\n    ret\n")
        sections = dict(asm.symbol_json["sections"])
        # Leave the writable image run ending immediately below the 16-bit
        # indirect-addressing boundary.  The startup bank must then move to
        # the 24-bit region as a whole.
        sections[".bss"] = {
            "addr": 0x1000,
            "size": (65530 - 320) * 4,
            "flags": "aw",
            "nobits": True,
        }
        compiler = RV32Compiler(asm.image, asm.symbols, asm.entry_addr or 0,
                                sections=sections, linux_syscalls=True)
        init_words = (compiler.init_stack_bytes + compiler.INIT_ARG_BYTES) // 4
        init_cell = compiler.memory_cells[compiler.init_base]
        self.assertGreaterEqual(init_cell, 65536)
        self.assertLessEqual(init_cell + init_words, 1 << 24)

        # Fill every argv slot in the high bank. Empty arguments put their
        # terminators in the same word as bytes from other arguments.
        args = [b"a", b"", b"\x80bc"] + [b"x"] * (compiler.INIT_MAX_ARGC - 3)
        reply = b"BFI1" + len(args).to_bytes(4, "little")
        reply += b"".join(len(arg).to_bytes(4, "little") + arg for arg in args)
        tape = run(compiler.gen(), reply, limit=5_000_000).tapes[0]
        stack = compiler.memory_cells[compiler.sp_init]
        strings = compiler.memory_cells[compiler.init_arg_base]
        expected = [len(args)]
        data = bytearray()
        for arg in args:
            expected.append(compiler.init_arg_base + len(data))
            data.extend(arg + b"\0")
        expected.extend([0, 0])  # argv[argc] and envp[0]
        self.assertEqual(tape[stack:strings], expected)
        for i in range(0, len(data), 4):
            self.assertEqual(tape[strings + i // 4], int.from_bytes(data[i:i + 4], "little"))

    def test_cli_forwards_guest_arguments_to_bfr(self):
        src = ROOT / "demo.c"
        out = ROOT / "build" / "test_compiler_guest_args.bfc"
        tmpdir = ROOT / "build" / "test_compiler_guest_args_tmp"
        tmpdir.mkdir(parents=True, exist_ok=True)
        calls = []

        def fake_stage1_to_bfc(_s1_path, bfc_path, *_args, **_kwargs):
            Path(bfc_path).write_bytes(b"fake")
            return 4, 4

        def fake_run(command, **_kwargs):
            calls.append(list(command))
            return SimpleNamespace(returncode=23)

        fake_build = ModuleType("build")
        fake_build.needs_rebuild = lambda _runner: False
        with patch.object(compiler.tempfile, "mkdtemp", return_value=str(tmpdir)), \
             patch.object(compiler, "compile_c_to_asm"), \
             patch.object(compiler, "asm_to_image"), \
             patch.object(compiler, "image_to_stage1", return_value=[]), \
             patch.object(compiler, "stage1_to_bfc", side_effect=fake_stage1_to_bfc), \
             patch.object(compiler.subprocess, "run", side_effect=fake_run), \
             patch.dict(sys.modules, {"build": fake_build}):
            try:
                rc = compiler.main([
                    str(src), "-o", str(out), "--linux-syscalls", "--run",
                    "--", "alpha", "two words",
                ])
            finally:
                out.unlink(missing_ok=True)

        self.assertEqual(rc, 23)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-4:], [str(out), "--", "alpha", "two words"])
        self.assertIn("--linux-syscalls", calls[0])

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
