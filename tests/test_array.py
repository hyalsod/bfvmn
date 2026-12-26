"""Differential tests for RV32 arrays, stack frames and sub-word memory access."""
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / p) for p in ('stage1', 'stage2')]

from ref_s1 import run
from s1_to_bf import translate, bytes_of
from rv32i_sim import RV32Sim
from rv32i_to_s1 import RV32Compiler, LowerError
from rvasm import assemble


class ArrayTest(unittest.TestCase):
    def check(self, source, expected):
        asm = assemble(source)
        c = RV32Compiler(asm.image, asm.symbols, asm.entry_addr)
        sim = RV32Sim(asm.image, mem_size=0x20000)
        sim.run(asm.entry_addr, max_steps=10000, sp=c.sp_init)
        self.assertEqual(sim.x[10], expected)
        source_s1 = c.gen()
        tape = run(source_s1, limit=5_000_000).tapes[0]
        self.assertEqual(tape[:32], sim.x)
        for k in range(c.ram.nwords):
            cell = c.ram.cell(k)
            self.assertEqual(tape[cell] if cell < len(tape) else 0,
                             sim.ld32(c.ram_base + 4*k), f'RAM[{k}]')

        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            program, dump = path / 'program.bf', path / 'tape.bin'
            program.write_text(translate(source_s1), encoding='ascii')
            subprocess.run([ROOT / 'build/bfr.exe', '--quiet', '--dump-tape', dump,
                            '--max-steps', '100000000000', program], check=True, timeout=90)
            data = dump.read_bytes()
            for cell in [*range(32), *(c.ram.cell(i) for i in range(c.ram.nwords))]:
                index = bytes_of(cell, 0)[0]
                self.assertEqual(int.from_bytes(data[index:index+4], 'little'), tape[cell],
                                 f'BF cell {cell}')

    def test_array(self):
        self.check('''
main:
    addi sp,sp,-16
    sw ra,12(sp)
    li a0,5
    call fill
    lw ra,12(sp)
    addi sp,sp,16
    ret
fill:
    addi sp,sp,-32
    sw s0,28(sp)
    addi s0,sp,32
    li t0,0
    li t1,4
loop:
    slli t2,t0,2
    add t2,t2,sp
    mv t3,t0
    mul t3,a0,t3
    sw t3,0(t2)
    addi t0,t0,1
    blt t0,t1,loop
    lw a0,-32(s0)
    lw t1,-28(s0)
    add a0,a0,t1
    lw t1,-24(s0)
    add a0,a0,t1
    lw t1,-20(s0)
    add a0,a0,t1
    lw s0,28(sp)
    addi sp,sp,32
    ret
''', 30)

    def test_subwords(self):
        self.check('''
main:
    li t0,0x11223344
    sw t0,-4(sp)
    li t0,-2
    sb t0,-3(sp)
    lw a1,-4(sp)
    sh t0,-2(sp)
    lw a2,-4(sp)
    addi t1,sp,-4
    li t0,0x123480ab
    sb t0,3(t1)
    lb a3,3(t1)
    sh t0,0(t1)
    lh a4,0(t1)
    lhu a5,0(t1)
    lw a0,-4(sp)
    ret
''', 0xabfe80ab)

    def test_recursion(self):
        self.check('''
main:
    li a0,4
sum:
    addi sp,sp,-16
    sw ra,12(sp)
    sw a0,8(sp)
    beq a0,zero,done
    addi a0,a0,-1
    jal ra,sum
    lw t0,8(sp)
    add a0,a0,t0
done:
    lw ra,12(sp)
    addi sp,sp,16
    ret
''', 10)

    def test_frame_pointer(self):
        self.check('''
main:
    mv s0,sp
    addi sp,sp,-32
    li t0,17
    sw t0,-4(s0)
    add s0,sp,zero
    li t0,9
    sw t0,0(s0)
    lw a0,28(sp)
    addi sp,sp,32
    ret
''', 17)

    def test_stack_overflow(self):
        for op in ('sw zero', 'lw a0'):
            asm = assemble(f'main: {op},-196(sp)\nret')
            with self.subTest(op=op), self.assertRaises(LowerError):
                RV32Compiler(asm.image, asm.symbols, asm.entry_addr).gen()


if __name__ == '__main__':
    unittest.main()
