"""Check stage2 mappings and generated stage1 on large zero-filled regions.

The images here contain only short instruction sequences and small literals.
Extra NOBITS sections come from section metadata, so even the bank-limit test
needs no large input file. Run with python tests/test_sparse_memory.py.
"""

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "stage1"), str(ROOT / "stage2")]

from ref_s1 import run
from rv32i_to_s1 import LowerError, MASK32, RV32Compiler
from rvasm import assemble


class SparseMemoryTest(unittest.TestCase):
    def test_dense_workspace_and_static_globals(self):
        """Keep the workspace address and stack alignment across the layout cutover."""
        asm = assemble("""
main:
    la t0, seed
    lw a0, 0(t0)
    sw a0, 60(sp)
    lw a1, 60(sp)
    ret
.data
seed: .word 0x01234567
""")
        limit = (RV32Compiler.STATIC_CELL_MAX - RV32Compiler.MEM_CELL_BASE) * 4
        for size in (256, limit, limit + 4, 4096):
            with self.subTest(size=size):
                comp = RV32Compiler(asm.image, asm.symbols, asm.entry_addr,
                                    sections=asm.symbol_json["sections"], ram_bytes=size)
                addr = asm.symbols["seed"]["addr"]
                cell = comp.memory_cells[addr]
                self.assertEqual(comp.ram_base, comp.RAM_BASE)
                self.assertEqual(comp.ram.base_cell < cell, size <= limit)
                self.assertLessEqual(cell, comp.STATIC_CELL_MAX)
                last = comp.ram_base + size - 4
                self.assertEqual(comp.memory_cells[last], comp.ram.cell(size // 4 - 1))
                source = comp.gen()
                self.assertIn(addr, comp._mem_consts.values())
                tape = run(source, limit=100_000).tapes[0]
                self.assertEqual(tape[10:12], [0x01234567] * 2)
                self.assertEqual(comp.sp_init, (comp.ram_base + size - 64) & ~15)
                self.assertEqual(tape[comp.memory_cells[comp.sp_init + 60]], tape[cell])

    def test_initialization_order_and_chunking(self):
        # The writable data is allocated before ROM, while the executable
        # word is allocated last. Metadata order differs from both.
        count = RV32Compiler.INIT_CHUNK_WORDS
        image = (assemble("main: ret").image + b"\x01\x02\x03\x04"
                 + b"\x78\x56\x34\x12" * count + bytes(4) + b"\x80")
        sections = {
            ".data": {"addr": 5, "size": len(image) - 5},
            ".text": {"addr": 0, "size": 4},
            ".rodata": {"addr": 4, "size": 1},
        }
        comp = RV32Compiler(image, {}, 0, sections=sections)
        self.assertEqual(comp.write_masks[4], 0xffffff00)
        self.assertEqual(comp.write_masks[len(image) - 1], 0xff)
        source = comp.gen()
        runs = [line[3:].split(":") for line in source.splitlines() if line.startswith("Y1@")]
        first = comp.memory_cells[4]
        self.assertEqual([(int(start), len(data) // 8) for start, data in runs],
                         [(first, count), (first + count, 1), (first + count + 2, 2)])
        tape = run(source, limit=10000).tapes[0]
        for addr, cell in comp.read_cells.items():
            if addr < len(image):
                self.assertEqual(tape[cell], int.from_bytes(image[addr:addr + 4], "little"))

    def test_large_stack_preserves_near_globals_and_last_word(self):
        asm = assemble("""
main:
    la t0, seed
    lw a0, 0(t0)
    sw a0, 60(sp)
    lw a1, 60(sp)
    lbu a2, 63(sp)
    ret
.data
seed: .word 0x89abcdef
""")
        size = 4 << 20
        comp = RV32Compiler(asm.image, asm.symbols, asm.entry_addr,
                            sections=asm.symbol_json["sections"], ram_bytes=size)
        last = comp.ram_base + size - 4
        near = comp.memory_cells[asm.symbols["seed"]["addr"]]
        self.assertLessEqual(near, comp.STATIC_CELL_MAX)
        self.assertEqual(len(comp.memory_cells), size // 4 + 1)
        self.assertEqual(comp.memory_cells[last], comp.ram.cell(size // 4 - 1))
        self.assertNotIn(last + 1, comp.memory_cells)
        self.assertNotIn(last + 4, comp.memory_cells)
        self.assertEqual(comp.memory_values[last], 0)
        source = comp.gen()
        self.assertFalse(any(int(line[3:].split(":")[0]) >= comp.ram.base_cell
                             for line in source.splitlines() if line.startswith("Y1@")))
        tape = run(source, limit=1_000_000).tapes[0]
        self.assertEqual(tape[10:13], [0x89abcdef, 0x89abcdef, 0x89])
        self.assertEqual(tape[comp.memory_cells[last]], tape[near])

    def test_partial_word_shared_with_rom(self):
        asm = assemble("""
main:
    la t0, tag
    li t1, 0x12345678
    sw t1, 2(t0)
    lw a0, 2(t0)
    lbu a1, 0(t0)
    ret
.section .rodata
tag: .byte 0x5a
""")
        tag = asm.symbols["tag"]["addr"]
        size = 2 << 20
        sections = dict(asm.symbol_json["sections"])
        sections[".bss"] = {"addr": tag + 1, "size": size}
        comp = RV32Compiler(asm.image, asm.symbols, asm.entry_addr, sections=sections)
        self.assertEqual(comp.write_masks[tag], 0xffffff00)
        self.assertEqual(comp.read_masks[tag], MASK32)
        self.assertEqual(comp.write_masks[tag + size], 0xff)
        self.assertEqual(comp._bank_set("write")[1], [tag, tag + size])
        self.assertNotIn(asm.entry_addr, comp.syscall_read_masks)
        self.assertEqual(comp.syscall_read_masks[tag + 4], MASK32)
        self.assertEqual(comp.syscall_memory_values[tag + 4], 0)
        source = comp.gen()
        # Both accesses start in the near boundary cell. The next word
        # requires a bank walk even when the guest address is constant.
        far = comp.memory_cells[tag + 4]
        self.assertGreater(far, comp.STATIC_CELL_MAX)
        self.assertNotIn(f"c1@{far}", source)
        self.assertNotIn(f"w1@{far}", source)
        self.assertIn(f"f1%{far}", source)
        self.assertIn(f"F1%{far}", source)
        tape = run(source, limit=1_000_000).tapes[0]
        self.assertEqual(tape[10:12], [0x12345678, 0x5a])
        self.assertEqual(tape[comp.memory_cells[tag]], 0x5678005a)
        self.assertEqual(tape[comp.memory_cells[tag + 4]], 0x1234)

    def test_kernel_entry_sp_is_zero(self):
        asm = assemble("main: lw a0, 0(sp)\nebreak")
        comp = RV32Compiler(asm.image, asm.symbols, asm.entry_addr,
                            sections=asm.symbol_json["sections"], kernel_mode=True)
        tape = run(comp.gen(), limit=10_000).tapes[0]
        self.assertEqual(tape[2], 0)
        self.assertEqual(tape[10], int.from_bytes(asm.image[:4], "little"))

    def test_kernel_contiguous_data_bss_and_ram(self):
        base = 0x80000000
        first = base + 4096
        count = RV32Compiler.MEM_BANK_WORDS
        image = assemble("main: ebreak").image + bytes(4088) + b"abcd"
        sections = {
            ".text": {"addr": base, "size": 4},
            ".data": {"addr": first - 4, "size": 4},
            ".bss": {"addr": first, "size": 4 * count},
        }
        comp = RV32Compiler(image, {}, base, base=base, sections=sections,
                            ram_bytes=2 << 20, kernel_mode=True)
        self.assertEqual(comp.ram_base, first + 4 * count)
        cell = comp.memory_cells[first - 4]
        self.assertEqual(comp.memory_cells[first], cell + 1)
        self.assertEqual(comp.ram.base_cell, cell + 1 + count)
        self.assertNotIn(base, comp.syscall_read_masks)
        self.assertNotIn(first - 8, comp.read_masks)
        self.assertEqual(comp.memory_values[first - 4], int.from_bytes(b"abcd", "little"))
        self.assertEqual(comp.read_cells[base], comp.MEM_CELL_BASE)
        source = comp.gen()
        runs = [int(line[3:].split(":")[0]) for line in source.splitlines()
                if line.startswith("Y1@")]
        self.assertEqual(runs, [comp.read_cells[base], cell])
        tape = run(source, limit=10_000).tapes[0]
        self.assertEqual(tape[cell], comp.memory_values[first - 4])
        for mode in ("write", "write_check", "sys_read"):
            banks, fallback, _, _ = comp._bank_set(mode)
            self.assertEqual([b.nwords for b in banks], [count, comp.ram.nwords + 1])
            self.assertEqual(banks[1].base_cell, cell + count)
            self.assertFalse(fallback)

    def test_kernel_far_boundary_and_mmio(self):
        base = 0x80000000
        start = base + 4096
        far = start + (2 << 20)
        asm = assemble(f"""
main:
    li t0, {far}
    li t1, 0x123456ab
    sw t1, 0(t0)
    lw a0, 0(t0)
    li t0, 0x10000000
    li t1, 65
    sb t1, 0(t0)
    ebreak
""", base=base)
        sections = dict(asm.symbol_json["sections"])
        sections[".bss"] = {"addr": start, "size": far - start + 1}
        sections[".rodata"] = {"addr": far + 1, "size": 1, "nobits": True}
        comp = RV32Compiler(asm.image, asm.symbols, asm.entry_addr,
                            base=base, sections=sections, kernel_mode=True)
        cell = comp.memory_cells[far]
        self.assertEqual(comp.read_masks[far], 0xffff)
        self.assertEqual(comp.write_masks[far], 0xff)
        self.assertNotIn(0x10000000, comp.read_masks)
        source = comp.gen()
        self.assertLess(comp.read_cells[asm.entry_addr], comp.STATIC_CELL_MAX)
        self.assertIn(f"f1@{cell}", source)
        self.assertIn(f"F1@{cell}", source)
        self.assertNotIn(f"c1@{cell}", source)
        result = run(source, limit=1_000_000)
        self.assertEqual(result.tapes[0][cell], 0xab)
        self.assertEqual(result.tapes[0][10:12], [0xab, 0x80200000])
        self.assertEqual(result.out, b"A")

    def test_overlap_inside_deferred_range(self):
        asm = assemble("main: ret")
        sections = dict(asm.symbol_json["sections"])
        sections[".sbss"] = {"addr": 0x111111, "size": 1}
        sections[".bss"] = {"addr": 0x1000, "size": 2 << 20}
        with self.assertRaisesRegex(LowerError, "重叠"):
            RV32Compiler(asm.image, asm.symbols, asm.entry_addr, sections=sections)

    def test_bank_limit_and_syscall_permissions(self):
        asm = assemble("main: ret")
        count = RV32Compiler.MEM_BANK_WORDS
        comp = RV32Compiler(asm.image, asm.symbols, asm.entry_addr,
                            sections=asm.symbol_json["sections"], ram_bytes=4 * (count + 1))
        for mode in ("read", "write", "sys_read", "write_check"):
            banks, fallback, masks, cells = comp._bank_set(mode)
            ram = [b for b in banks if b.start_word >= comp.ram_base // 4]
            self.assertEqual([b.nwords for b in ram], [count, 1])
            self.assertEqual(ram[1].base_cell, ram[0].base_cell + count)
            self.assertFalse(fallback)
            self.assertEqual(masks[comp.ram_base + 4 * count], MASK32)
            self.assertEqual(cells[comp.ram_base + 4 * count], ram[1].base_cell)
            self.assertEqual(asm.entry_addr in masks, mode == "read")


if __name__ == "__main__":
    unittest.main()
