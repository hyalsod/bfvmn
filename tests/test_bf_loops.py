"""Check optimized loops against the same folded program with snapshots enabled."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'stage0'))
import build as bfbuild


class LoopTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runner = bfbuild.ensure()

    def compare(self, source, *args):
        # Snapshots keep run-length folding, so a limit inside a run has the
        # same stopping point as in the fast executor.
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            program = path / 'loop.bf'
            program.write_text(source, encoding='ascii')
            tape = path / 'tape.bin'

            def execute(*flags):
                run = subprocess.run([self.runner, '--stats-json', '--dump-tape', tape,
                                      *args, *flags, program], input=b'', capture_output=True,
                                     timeout=10)
                stats = json.loads(run.stderr.splitlines()[-1])
                return (run.returncode, run.stdout, tape.read_bytes(), stats['steps'],
                        stats['min_addr'], stats['max_addr'], stats['stop'])

            reference = execute('--snapshot-every', '1000000', '--snapshot-dir', path / 'snap')
            self.assertEqual(execute(), reference)
            return reference

    def test_nested_loop_reuse(self):
        # Each iteration clears two scratch cells. Reuse the same loop with
        # identical inputs, a changed scratch byte and a different base address.
        loop = '+++[->++[->+<]>[-]<<]'
        program = '>>><<<++++[->' + loop + '<]'
        steps = self.compare(program)[3]
        self.compare(program, '--max-steps', str(steps - 8))
        self.compare(program + '>++[->>+<' + loop + '<]>.>.')

    def test_limits_and_boundaries(self):
        self.compare('++++[-->+++<]>.')
        self.compare('+++[-->+++<]>.', '--max-steps', '12345')
        self.compare('++[->>+<<]', '--max-tape', '2')
        self.compare('++[-<+>]<.', '--allow-negative')
        self.compare('+>+>+>+<<<[>].', '--max-steps', '15')
        self.compare('>++++<+++[[-]>[-]<]>.', '--max-steps', '19')
        self.compare('+' * 7 + '[-' + '>' * 33000 + '+' + '<' * 33000 + '].')


if __name__ == '__main__':
    unittest.main()
