"""Check RV32M against integer arithmetic, stage1 and actual Brainfuck."""
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / d) for d in ('stage0', 'stage1', 'stage2')]

from bytebf import bytes_of
from ref_s1 import run
from rvasm import assemble
from rv32i_sim import RV32Sim
from rv32i_to_s1 import RV32Compiler
from s1_to_bf import translate
import build as bfbuild

MASK = 0xffffffff
OPS = ('mul', 'mulh', 'mulhsu', 'mulhu', 'div', 'divu', 'rem', 'remu')
EDGES = [(0, 0), (0, 1), (1, 0), (MASK, 0), (0x80000000, 0),
         (1, 1), (MASK, 1), (1, MASK), (MASK, MASK), (0x80000000, MASK),
         (0x80000000, 1), (0x80000000, 0x80000000),
         (0x7fffffff, 0x80000000), (0x7fffffff, 3),
         (0xfffffff9, 3), (7, 0xfffffffd), (0xfffffff9, 0xfffffffd),
         (0xffffffff, 0x80000001), (0x12345678, 0xabcdef01)]


def signed(x):
    return x if x < 0x80000000 else x - (1 << 32)


def expected(a, b):
    sa, sb = signed(a), signed(b)
    if b:
        q = abs(sa) // abs(sb)
        if (sa < 0) != (sb < 0):
            q = -q
        rem, qu, remu = sa - q * sb, a // b, a % b
    else:
        q, rem, qu, remu = MASK, a, MASK, a
    return tuple(x & MASK for x in (a * b, (sa * sb) >> 32,
                 (sa * b) >> 32, (a * b) >> 32, q, qu, rem, remu))


def run_bf(source, cells):
    runner = bfbuild.ensure()
    with tempfile.TemporaryDirectory() as td:
        path = Path(td)
        program, dump = path / 'program.bf', path / 'tape.bin'
        program.write_text(translate(source), encoding='ascii')
        subprocess.run([str(runner), '--quiet', '--dump-tape', str(dump),
                        '--max-steps', '10000000000000', str(program)],
                       check=True, timeout=180)
        data = dump.read_bytes()
    return [int.from_bytes(data[p:p+4], 'little')
            for p in (bytes_of(cell, 0)[0] for cell in cells)]


class RV32MTest(unittest.TestCase):
    def compare(self, source, brainfuck=False):
        asm = assemble(source)
        compiler = RV32Compiler(asm.image, asm.symbols, asm.entry_addr,
                                base=asm.base, sections=asm.symbol_json['sections'],
                                ram_bytes=64)
        sim = RV32Sim(asm.image, base=asm.base, mem_size=0x20000)
        sim.run(asm.entry_addr, sp=compiler.sp_init)
        s1 = compiler.gen()
        tape = run(s1, limit=20_000_000).tapes[0]
        self.assertEqual(tape[:32], sim.x)
        if brainfuck:
            self.assertEqual(run_bf(s1, range(32)), sim.x)
        return sim.x

    def test_known_results(self):
        self.assertEqual(expected(0xfffffff9, 3),
                         (0xffffffeb, MASK, MASK, 2, 0xfffffffe, 0x55555553, MASK, 0))
        self.assertEqual(expected(0x80000000, MASK),
                         (0x80000000, 0, 0x80000000, 0x7fffffff,
                          0x80000000, 0, 0, 0x80000000))
        self.assertEqual(expected(7, 0)[4:], (MASK, MASK, 7, 7))

    def test_all_operations_and_boundaries(self):
        rng = random.Random(0x32c0de)
        pairs = EDGES + [(rng.getrandbits(32), rng.getrandbits(32))
                         for _ in range(48)]
        for a, b in pairs:
            with self.subTest(a=hex(a), b=hex(b)):
                src = '\n'.join(['.text', 'main:', f'li t0, 0x{a:08x}',
                                 f'li t1, 0x{b:08x}'] +
                                [f'{op} x{10+i}, t0, t1' for i, op in enumerate(OPS)] +
                                ['ret'])
                regs = self.compare(src, brainfuck=(a, b) in EDGES[:19])
                self.assertEqual(tuple(regs[10:18]), expected(a, b))

    def test_register_aliases(self):
        for op in OPS:
            with self.subTest(op=op):
                src = f'''.text
main:
    li t0, 0x80000001
    li t1, 0xfffffffd
    {op} t0, t0, t1
    li t0, 0xfffffff9
    {op} t1, t0, t1
    {op} t0, t0, t0
    {op} zero, t0, t1
    {op} a0, zero, t1
    ret
'''
                self.compare(src, brainfuck=True)

    def test_stage1_forms_and_source_lifetime(self):
        rng = random.Random(2718)
        pairs = EDGES + [(rng.getrandbits(32), rng.getrandbits(32)) for _ in range(12)]
        lines = []
        results = []
        for a, b in pairs:
            for op in 'ude':
                # The absolute source survives the operation.
                slot = 2 + len(results)
                lines.append(f'k1#{a} >1 k1#{b} <1 {op}1@1 w1@{slot}')
                lines.append(f'>1 w1@{slot+1} <1')
                val = ((a*b) >> 32 if op == 'u' else
                       (MASK if b == 0 else a//b) if op == 'd' else
                       (a if b == 0 else a % b))
                results.extend([val, b])
        src = '\n'.join(lines)
        cells = range(2, 2 + len(results))
        ref = run(src).tapes[0]
        self.assertEqual([ref[i] for i in cells], results)
        self.assertEqual(run_bf(src, cells), results)

    def test_stage1_immediates_adjacent_and_aliases(self):
        src = '''k1#0xffffffff u1#0xffffffff w1@2
k1#0xffffffff d1#0 w1@3
k1#0x87654321 e1#0 w1@4
k1#17 D1#3 w1@5
k1#17 E1#3 w1@6
k1#0x80000000 d1@0 w1@7
k1#0x80000000 e1@0 w1@8
k1#0xffffffff u1@0 w1@9
k1#19 >1 k1#4 <1 d1 w1@10
>1 w1@11 <1
k1#19 >1 k1#4 <1 e1 w1@12
>1 w1@13 <1'''
        cells = range(2, 14)
        values = [0xfffffffe, MASK, 0x87654321, 5, 2, 1, 0,
                  0xfffffffe, 4, 0, 3, 0]
        tape = run(src).tapes[0]
        self.assertEqual([tape[i] for i in cells], values)
        self.assertEqual(run_bf(src, cells), values)

    def test_stage1_nested_loops(self):
        src = '''k1#3 [1
>1 k1#2 [1
>1 k1#0xffffffff u1#0xffffffff d1#3 e1#5
>1 q1@2 <1 <1 -1
]1 <1 -1
]1'''
        cells = range(4)
        values = [0, 0, 4, 24]
        tape = run(src).tapes[0]
        self.assertEqual(tape[:4], values)
        self.assertEqual(run_bf(src, cells), values)

    def test_c_example(self):
        sys.path.insert(0, str(ROOT))
        try:
            from compiler import find_gcc
            try:
                find_gcc()
            except SystemExit:
                self.skipTest('RISC-V GCC is not installed')
        finally:
            sys.path.pop(0)
        cases = [('rv32m_extension.c', '', [
            'div(-7, 3)       = 0xfffffffe', 'divu(0xfffffff9, 3) = 0x55555553',
            'rem(-7, 3)       = 0xffffffff', 'remu(0xfffffff9, 3) = 0x00000000',
            'mulh(-7, 3)      = 0xffffffff', 'mulhsu(-7, 0xffffffff) = 0xfffffff9',
            'mulhu(0xfffffff9, 3) = 0x00000002', 'div(7, 0)        = 0xffffffff',
            'rem(7, 0)        = 0x00000007']),
                 ('rv32m_gcd.c', '84 30\n', ['quotient: 2', 'remainder: 24', 'gcd: 6'])]
        with tempfile.TemporaryDirectory() as td:
            for name, inp, lines in cases:
                with self.subTest(example=name):
                    result = subprocess.run([sys.executable, str(ROOT / 'compiler.py'),
                                             str(ROOT / 'examples' / name), '--entry',
                                             'main_', '--arch', 'rv32im', '--run',
                                             '-o', str(Path(td) / (name + '.bfc'))],
                                            input=inp, capture_output=True, text=True,
                                            encoding='utf-8', errors='replace', timeout=180)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), lines)


if __name__ == '__main__':
    unittest.main()
