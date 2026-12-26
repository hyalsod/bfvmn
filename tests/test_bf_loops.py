"""Check optimized loops against the same folded program with --no-opt."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'stage0'))
import build as bfbuild
sys.path.insert(0, str(ROOT / 'stage1'))
from bfcore import BF


class LoopTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runner = bfbuild.ensure()

    def compare(self, source, *args, accelerated=False):
        # --no-opt keeps run-length folding, so a limit inside a run has the
        # same stopping point as in the optimized executor.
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
                return ((run.returncode, run.stdout, tape.read_bytes().rstrip(b'\0'),
                         stats['steps'], stats['min_addr'], stats['stop']),
                        stats['dispatched_ops'])

            reference, reference_dispatches = execute('--no-opt')
            actual, dispatches = execute()
            if actual[-1] == 'tape':
                # Optimized loops may stop early on tape overflow; state may differ
                # but the error semantics must match.
                self.assertEqual((actual[0], actual[-1]), (reference[0], reference[-1]))
            elif actual[-1] != 'normal':
                # On step-limit stop, state may differ but steps and error
                # semantics must match.
                self.assertEqual((actual[0], actual[3], actual[-1]),
                                 (reference[0], reference[3], reference[-1]))
            else:
                self.assertEqual(actual, reference)
            if accelerated:
                self.assertLess(dispatches, reference_dispatches // 2)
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

    def test_paired_byte_loops(self):
        for operation in ('half', 'lt', 'ge'):
            with self.subTest(operation=operation):
                b = BF()
                b.at(9).at(0).setv(0, 80).loop(0).dec(0)
                if operation == 'half':
                    b.setv(3, 255).halve_byte(3, 4, 5, 7, 8)
                else:
                    b.setv(3, 199).setv(7, 240).setv(8, 123)
                    b.decrement_pair(3, 4, 5, 7, 8, int(operation == 'lt'))
                b.endloop(0).output(7).output(8)
                steps = self.compare(b.code(), accelerated=True)[3]
                self.compare(b.code(), '--max-steps', str(steps - 80))

    def test_chunked_jit_matches_interpreter(self):
        # More than 100,000 folded ops enter the chunked JIT. Re-enter a hot
        # loop at the first chunk, then execute a loop spanning chunk edges.
        hot = '+' * 255 + '[>[-]<-]'
        filler = '[-]' * 34000
        cross = '[' + '>[-]<' * 1200 + '-]'
        program = hot + filler + '++' + cross + '>' * 70000 + '+.'
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            bf = path / 'chunk.bf'
            bf.write_text(program, encoding='ascii')
            results = []
            for fast in (False, True):
                tape = path / ('fast.tape' if fast else 'normal.tape')
                command = [self.runner, '--quiet', '--stats-json', '--dump-tape', tape]
                if fast:
                    command.append('--fast')
                command.append(str(bf))
                run = subprocess.run(command, capture_output=True, timeout=30)
                stats = json.loads(run.stderr.splitlines()[-1])
                results.append((run.returncode, run.stdout, tape.read_bytes(),
                                stats['steps'], stats['min_addr'], stats['max_addr'],
                                stats['stop']))
                if fast:
                    self.assertGreater(stats['jit_chunks'], 0)
            self.assertEqual(results[1], results[0])

    def test_chunked_jit_step_limit_and_fallback(self):
        source = ('+' * 255 + '[>[-]<-]' + '[-]' * 34000 +
                  '++[' + '>[-]<' * 1200 + '-]>' + '>' * 70000 + '+.')
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            program = path / 'chunk-limit.bf'
            program.write_text(source, encoding='ascii')
            reference = subprocess.run(
                [self.runner, '--quiet', '--stats-json', '--max-steps', '50000', program],
                capture_output=True, timeout=10)
            fast = subprocess.run(
                [self.runner, '--fast', '--quiet', '--stats-json', '--max-steps', '50000',
                 program], capture_output=True, timeout=10)
            a = json.loads(reference.stderr.splitlines()[-1])
            b = json.loads(fast.stderr.splitlines()[-1])
            self.assertEqual(fast.returncode, reference.returncode)
            self.assertEqual(fast.stdout, reference.stdout)
            self.assertEqual((b['steps'], b['stop']), (a['steps'], a['stop']))
            self.assertEqual(b['jit_chunks'], 0)

    def test_fast_jit_matches_interpreter(self):
        cases = [
            ('+++[->++[->+<]>[-]<<]>.', b'', []),
            ('++++[-].', b'', []),
            ('>' * 70000 + '+<.', b'', []),
            ('<+>.', b'', ['--allow-negative']),
            (',.', b'A', []),
            ('++++++.', b'', ['--max-steps', '3']),
        ]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            program = path / 'fast.bf'
            for source, input_data, options in cases:
                with self.subTest(source=source[:32], options=options):
                    program.write_text(source, encoding='ascii')
                    results = []
                    for fast in (False, True):
                        tape = path / ('fast-tape.bin' if fast else 'normal-tape.bin')
                        command = [self.runner, '--quiet', '--stats-json',
                                   '--dump-tape', tape, *options]
                        if fast:
                            command.insert(1, '--fast')
                        run = subprocess.run([*command, program], input=input_data,
                                             capture_output=True, timeout=10)
                        stats = json.loads(run.stderr.splitlines()[-1])
                        results.append((run.returncode, run.stdout, tape.read_bytes(),
                                        stats['steps'], stats['min_addr'], stats['max_addr'],
                                        stats['output_bytes'], stats['stop']))
                    self.assertEqual(results[1], results[0])


if __name__ == '__main__':
    unittest.main()
