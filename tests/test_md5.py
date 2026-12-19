"""Cross-check the freestanding C program. Set BFVMN_MD5_BF=1 for slow BF runs."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'stage0'))
sys.path.insert(0, str(ROOT / 'stage1'))
sys.path.insert(0, str(ROOT / 'stage2'))
import compiler
from ref_s1 import run
from rv32i_sim import RV32Sim


class DigestTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(work.cleanup)
        cls.tmp = p = Path(work.name)
        compiler.compile_c_to_asm(ROOT / 'examples/md5.c', p / 'prog.s')
        compiler.asm_to_image(p / 'prog.s', p / 'prog.bin', p / 'sym.json', '_start')
        compiler.image_to_stage1(p / 'prog.bin', p / 'sym.json', p / 'prog.s1', '_start')
        cls.entry = json.loads((p / 'sym.json').read_text(encoding='utf-8'))['symbols']['_start']['addr']
        cls.image = (p / 'prog.bin').read_bytes()
        cls.source = (p / 'prog.s1').read_text(encoding='utf-8')

    def test_digest(self):
        for line, ending in [(b'', b''), (b'abc', b'\r\nignored'),
                             ('中文 test'.encode(), b'\n'), (b'abc', b'\0ignored'),
                             *((b'a' * n, b'') for n in (55, 56, 63, 64, 65, 130))]:
            with self.subTest(line=line):
                expected = hashlib.md5(line).hexdigest().encode() + b'\n'
                data = line + ending
                sim = RV32Sim(self.image).run(self.entry, inp=data)
                self.assertEqual(sim.out, expected)
                self.assertEqual(run(self.source, data, limit=20_000_000).out, expected)

    @unittest.skipUnless(os.getenv('BFVMN_MD5_BF') == '1', 'large generated BF')
    def test_bf(self):
        runner, bf = self.tmp / 'runner.exe', self.tmp / 'prog.bf'
        import build as bfbuild
        bfbuild.build(runner, opt='-O3')
        compiler.stage1_to_bf(self.tmp / 'prog.s1', bf)
        for line in (b'', b'abc', b'a' * 64):
            with self.subTest(line=line):
                result = subprocess.run([runner, bf], input=line + b'\n', check=True,
                                        stdout=subprocess.PIPE, timeout=600)
                self.assertEqual(result.stdout, hashlib.md5(line).hexdigest().encode() + b'\n')

    @unittest.skipUnless(os.getenv('BFVMN_MD5_BF') == '1', 'large generated BF')
    def test_bf_linux_syscalls(self):
        import build as bfbuild
        runner = bfbuild.ensure()
        program = self.tmp / 'linux-md5.bfc'
        result = subprocess.run([sys.executable, '-X', 'utf8', str(ROOT / 'compiler.py'),
                                 str(ROOT / 'examples/md5.c'), '--linux-syscalls', '-o', str(program)],
                                capture_output=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf8', 'replace'))
        for line in (b'', b'abc', b'a' * 64):
            with self.subTest(line=line):
                result = subprocess.run([str(runner), '--quiet', '--linux-syscalls', '--max-steps',
                                         '1000000000000', str(program)], input=line + b'\n',
                                        capture_output=True, timeout=600)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, hashlib.md5(line).hexdigest().encode() + b'\n')


if __name__ == '__main__':
    unittest.main()
