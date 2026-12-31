"""Compare mapped memory accesses across RV32, stage1 and Brainfuck.

Set BFR to select a specific runner. Each BF program runs without a cache.
"""
import os
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'stage1'), str(ROOT / 'stage2')]

from bytebf import bytes_of
from ref_s1 import run
from rvasm import assemble
from rv32i_sim import RV32Sim
from rv32i_to_s1 import RV32Compiler, LowerError
from s1_to_bf import translate

BFR = Path(os.environ.get('BFR', ROOT / 'build' / 'bfr.exe'))


class DynamicMemoryTest(unittest.TestCase):
    def check_bf(self, comp, source_s1, tape):
        with tempfile.NamedTemporaryFile(suffix='.bf', delete=False) as stream:
            program = Path(stream.name)
            self.addCleanup(program.unlink, missing_ok=True)
            stream.write(translate(source_s1).encode('ascii'))
        dump = program.with_suffix('.bin')
        self.addCleanup(dump.unlink, missing_ok=True)
        subprocess.run([BFR, '--quiet', '--no-cache', '--dump-tape', dump,
                        '--max-steps', '1000000000000', program],
                       check=True, timeout=180)
        data = dump.read_bytes()
        for cell in [*range(32), *comp.memory_cells.values()]:
            pos = bytes_of(cell, 0)[0]
            actual = int.from_bytes(data[pos:pos + 4], 'little')
            self.assertEqual(actual, tape[cell] if cell < len(tape) else 0,
                             f'stage1 cell {cell}')

    def compare(self, source, *, base=0, ram_bytes=256, brainfuck=False):
        asm = assemble(source, base=base)
        comp = RV32Compiler(asm.image, asm.symbols, asm.entry_addr,
                            base=asm.base, sections=asm.symbol_json['sections'],
                            ram_bytes=ram_bytes)
        sim = RV32Sim(asm.image, base=base,
                      mem_size=max(0x20000, comp.ram_base + ram_bytes + 4))
        sim.run(asm.entry_addr, max_steps=10000, sp=comp.sp_init)
        source_s1 = comp.gen()
        tape = run(source_s1, limit=20_000_000).tapes[0]
        self.assertEqual(tape[:32], sim.x)
        for addr, cell in comp.memory_cells.items():
            actual = tape[cell] if cell < len(tape) else 0
            self.assertEqual(actual & comp.write_masks[addr],
                             sim.ld32(addr) & comp.write_masks[addr], hex(addr))
        if brainfuck:
            self.check_bf(comp, source_s1, tape)
        return comp

    def test_globals_and_cross_word_accesses(self):
        self.compare('''
.text
.globl main
main:
    la t0, initialized
    lw a0, 0(t0)
    lbu a1, 3(t0)
    li t1, 0x89abcdef
    sw t1, 1(t0)
    lw a2, 1(t0)
    lb a3, 1(t0)
    lbu a4, 1(t0)
    lh a5, 3(t0)
    lhu a6, 3(t0)
    li t1, -2
    sh t1, 3(t0)
    sb t1, 7(t0)
    lw a7, 2(t0)
    la t2, zeroed
    lw s1, 0(t2)
    sw t1, 0(t2)
    lw s2, 0(t2)
    la t3, literal
    lbu s3, 1(t3)
    sw t1, -3(sp)
    lw s4, -3(sp)
    ret
.section .rodata
literal: .byte 0x12, 0x80, 0x34
.data
.balign 4
initialized: .word 0x11223344, 0x55667788
.bss
.balign 4
zeroed: .space 8
''')

    def test_dynamic_bf(self):
        self.compare('''
.text
main:
    la t0, ptr
    lw t0, 0(t0)
    li t1, 0x80ff
    sh t1, 3(t0)
    lh a0, 3(t0)
    lhu a1, 3(t0)
    lw a2, 1(t0)
    ret
.data
.balign 4
ptr: .word data
data: .word 0x12345678, 0x9abcdef0
''', ram_bytes=128, brainfuck=True)

    def test_dynamic_byte_only_service(self):
        # Only byte accesses reach the services. The pointer load is static.
        self.compare('''
.text
main:
    la t0, ptr
    lw t0, 0(t0)
    li t1, 0x1234ff80
    sb t1, 3(t0)
    lb a0, 3(t0)
    lbu a1, 3(t0)
    sb a0, 4(t0)
    lbu a2, 4(t0)
    ret
.data
.balign 4
ptr: .word data
data: .word 0x11223344, 0x55667788
''', ram_bytes=128, brainfuck=True)

    def test_dynamic_halfword_lanes(self):
        # Loading the pointer keeps every subsequent address dynamic.
        # Use disjoint words so the memory comparison catches clobbered
        # neighbors even if a load and a store make the same lane error.
        comp = self.compare('''
.text
main:
    la t0, ptr
    lw t0, 0(t0)
    li t1, 0xdead8000
    sh t1, 0(t0)
    lh a0, 0(t0)
    lhu a1, 0(t0)
    li t1, 0xbeeffe03
    sh t1, 5(t0)
    lhu a2, 5(t0)
    lh a3, 5(t0)
    lw s0, 4(t0)
    li t1, 0x12347fff
    sh t1, 10(t0)
    lh a4, 10(t0)
    lhu a5, 10(t0)
    lb s1, 10(t0)
    li t1, 0x12348001
    sh t1, 15(t0)
    lh a6, 15(t0)
    lhu a7, 15(t0)
    lbu s2, 16(t0)
    sb t1, 11(t0)
    lhu s3, 10(t0)
    sw t1, 4(t0)
    lh s4, 5(t0)
    ret
.data
.balign 4
ptr: .word data
data: .word 0x11223344, 0x55667788, 0x99aabbcc, 0xddeeff00, 0x87654321
''', ram_bytes=128, brainfuck=True)
        self.assertIn('mem:load', comp.line_owners)
        self.assertIn('mem:store', comp.line_owners)

    def test_dynamic_unaligned_word_tails(self):
        # After the first two byte stores, the remaining halfword starts
        # at lane 3, 0 or 1. Only the last two tails fit in one word.
        self.compare('''
.text
main:
    la t0, ptr
    lw t0, 0(t0)
    li t1, 0x89abcdef
    sh t1, 6(t0)
    sw t1, 1(t0)
    lw a0, 1(t0)
    sw t1, 10(t0)
    lw a1, 10(t0)
    sw t1, 19(t0)
    lw a2, 19(t0)
    ret
.data
.balign 4
ptr: .word data
data: .word 0x11223344, 0x55667788, 0x99aabbcc, 0xddeeff00, 0x87654321, 0x76543210
''', ram_bytes=128, brainfuck=True)

    def test_dynamic_halfword_partial_word(self):
        # The simulator has flat writable memory. Check guest mapping
        # permissions explicitly for a word containing ROM, RAM and a hole.
        asm = assemble('''
.text
main:
    la t0, ptr
    lw t0, 0(t0)
    li t1, 0xabcdef80
    sh t1, 0(t0)
    lh a0, 0(t0)
    lhu a1, 0(t0)
    sh t1, 2(t0)
    lh a2, 2(t0)
    lw a3, 0(t0)
    ret
.section .rodata
.balign 4
ptr: .word literal
literal: .byte 0x41
.data
data: .byte 0x22, 0x33
''')
        comp = RV32Compiler(asm.image, asm.symbols, asm.entry_addr,
                            sections=asm.symbol_json['sections'])
        addr = asm.symbols['literal']['addr']
        self.assertEqual(comp.write_masks[addr], 0x00ffff00)
        self.assertEqual(comp.read_masks[addr], 0x00ffffff)
        source = comp.gen()
        tape = run(source, limit=20_000_000).tapes[0]
        self.assertEqual(tape[10:14], [0xffffef41, 0xef41, 0x80, 0x0080ef41])
        self.check_bf(comp, source, tape)

    def test_ram_relocation_and_size(self):
        comp = self.compare('''
.text
main:
    addi t0, sp, -400
    li t1, 0x12345678
    sw t1, 0(t0)
    lw a0, 0(t0)
    ret
''', base=0x10000, ram_bytes=512)
        self.assertGreaterEqual(comp.ram_base, 0x11000)
        self.assertEqual(comp.ram.nwords, 128)

    def test_large_bss_keeps_literals_and_small_globals_near(self):
        # Cross from the deferred bank into the small section with one
        # unaligned store. Guest addresses must still be contiguous.
        comp = self.compare('''
.text
main:
    la t0, ptr
    lw t0, 0(t0)
    li t1, 0x12345678
    sw t1, -2(t0)
    lw a0, -2(t0)
    ret
.section .rodata
.balign 4
ptr: .word small
.bss
.balign 4
large: .space 262148
.section .sbss,"aw",@nobits
small: .space 4
''')
        large = comp.symbols['large']['addr']
        small = comp.symbols['small']['addr']
        self.assertEqual(small, large + 262148)
        self.assertGreaterEqual(comp.memory_cells[large], 65536)
        self.assertLess(comp.memory_cells[small], 65536)
        self.assertLess(comp.read_cells[comp.symbols['ptr']['addr']], 65536)

    def test_register_aliases_and_all_lanes(self):
        rng = random.Random(719)
        lines = ['.text', 'main:', 'la t0, data']
        for _ in range(16):
            value = rng.getrandbits(32)
            offset = rng.randrange(0, 13)
            store = rng.choice(('sb', 'sh', 'sw'))
            load = rng.choice(('lb', 'lbu', 'lh', 'lhu', 'lw'))
            lines += [f'li t1, 0x{value:08x}', f'{store} t1, {offset}(t0)',
                      f'{load} a0, {offset}(t0)']
        lines += ['sw t0, 0(t0)', 'lw t0, 0(t0)', 'la t0, data',
                  'lw zero, 1(t0)', 'lw a1, 1(t0)', 'ret', '.data',
                  '.balign 4', 'data: .space 20']
        self.compare('\n'.join(lines))

    def test_unmapped_and_readonly_bytes(self):
        asm = assemble('''
.text
main:
    la t0, literal
    li t1, 0x89abcdef
    sw t1, 1(t0)
    lbu a0, 1(t0)
    lbu a1, 2(t0)
    lbu a2, 3(t0)
    lbu a3, 4(t0)
    lw a4, 3(t0)
    li t2, 0xdeadbeef
    sw t1, 0(t2)
    lw a5, 0(t2)
    ret
.section .rodata
literal: .byte 0x11, 0x22, 0x33
.data
data: .byte 0x44, 0x55, 0x66, 0x77, 0x88
''')
        self.assertEqual(asm.symbols['data']['addr'], asm.symbols['literal']['addr'] + 3)
        comp = RV32Compiler(asm.image, asm.symbols, asm.entry_addr,
                            sections=asm.symbol_json['sections'])
        tape = run(comp.gen(), limit=20_000_000).tapes[0]
        self.assertEqual(tape[10:16], [0x22, 0x33, 0xab, 0x89, 0x776689ab, 0])

    def test_ram_boundary_and_address_wrap(self):
        asm = assemble('''
.text
main:
    addi t0, sp, 63
    li t1, 0x123456ab
    sw t1, 0(t0)
    lw a0, 0(t0)
    addi t0, sp, -193
    sw t1, 0(t0)
    lw a1, 0(t0)
    li t0, -1
    lhu a2, 0(t0)
    ret
''')
        comp = RV32Compiler(asm.image, asm.symbols, asm.entry_addr,
                            sections=asm.symbol_json['sections'])
        tape = run(comp.gen(), limit=20_000_000).tapes[0]
        self.assertEqual(tape[10], 0xab)
        self.assertEqual(tape[11], 0x12345600)  # bytes at the start of RAM
        self.assertEqual(tape[12], asm.image[0] << 8)

    def test_paged_ram_aligned_and_cross_page(self):
        self.compare('''
main:
    li t0, 0x100fc
    li a0, 0x12345678
    sw a0, 0(t0)
    lw a1, 0(t0)
    sw a0, 3(t0)
    lw a2, 3(t0)
    ret
''', ram_bytes=4096, brainfuck=True)

    def test_nested_dispatch_and_load_continuations(self):
        # Alternate targets on both sides of the partition tree. Each load
        # returns to a different block and the last branch goes backwards.
        lines = ['.text', 'main:', 'li t0, 3', 'li a0, 0', 'li t2, 7',
                 'sw t2, -4(sp)', 'j step0']
        for i in [*range(0, 72, 2), *range(1, 72, 2)]:
            target = f'step{i + 1}' if i < 71 else 'done'
            lines += [f'step{i}:', 'lw t1, -4(sp)', 'add a0, a0, t1', f'j {target}']
        lines += ['done:', 'addi t0, t0, -1', 'bnez t0, step0', 'ret']
        self.compare('\n'.join(lines), ram_bytes=8192, brainfuck=True)

    def test_static_invalid_access_and_size(self):
        asm = assemble('main: lw a0,-196(sp)\nret\n')
        with self.assertRaises(LowerError):
            RV32Compiler(asm.image, asm.symbols, asm.entry_addr).gen()
        with self.assertRaises(LowerError):
            RV32Compiler(asm.image, asm.symbols, asm.entry_addr, ram_bytes=65)


if __name__ == '__main__':
    unittest.main()
