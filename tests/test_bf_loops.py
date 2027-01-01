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

    def test_loop_cache_charges_site_and_body_weights(self):
        # Both sites enter with the same cells. At the second site either
        # the opening bracket or a nested decrement has two extra steps.
        first = '++[->+[->+<]<]>>[-]<<'
        for second in ('++><[->+[->+<]<]>>.', '++[->+[-+->+<]<]>>.'):
            with self.subTest(second=second):
                self.compare(first + second)
                self.compare(first + second, '--aot', '--no-cache')
                warm = '-[>-[->+.<]<-]>>[-]'
                self.compare(warm + first + second, '--jit', '--no-cache')

    def test_zero_after_scan_and_nested_unbalanced_loop(self):
        # A scan ends on a known zero. The outer loop can still shift the
        # pointer, even when the source contains a compensating move.
        self.compare('++>+<[>][->+<]+++[->++<]>.')
        self.compare('>++[>[>]<-]>.')

    def test_conditional_clear_orders_and_weights(self):
        for body in ('[[-]>[-]<]', '[>[-]<[-]]', '[>[-+-]<[-]]'):
            with self.subTest(body=body):
                for mode in ('--interp', '--aot'):
                    self.compare('>+++<++' + body + '>.', mode, '--no-cache')
                    self.compare(body + '.', mode, '--max-tape', '1', '--no-cache')

    def test_jit_copy_restore_and_byte_scratch(self):
        # Enter native code before the copies. The second copy starts with
        # a dirty temporary, so its restore must add the old value back.
        warm = '-[>-[->+.<]<-]>>[-]'
        b = BF()
        b.setv(0, 199).clear(1).clear(2).ncopy(0, 1, 2)
        b.inc(2).ncopy(0, 1, 2).output(0).output(1)
        b.setv(3, 255).setv(4, 7).halve_byte(3, 4, 5, 7, 8)
        b.output(7).output(8)
        b.setv(3, 9).setv(7, 11).decrement_pair(3, 4, 5, 7, 8, 1)
        b.output(8).at(0).raw('[>[-]<[-]]').output(1)
        self.compare(warm + b.code(), '--jit', '--no-cache')

    def test_limits_and_boundaries(self):
        self.compare('++++[-->+++<]>.')
        self.compare('+++[-->+++<]>.', '--max-steps', '12345')
        self.compare('++[->>+<<]', '--max-tape', '2')
        self.compare('++[-<+>]<.', '--allow-negative')
        self.compare('+>+>+>+<<<[>].', '--max-steps', '15')
        self.compare('>++++<+++[[-]>[-]<]>.', '--max-steps', '19')
        self.compare('+' * 7 + '[-' + '>' * 33000 + '+' + '<' * 33000 + '].')

    def test_walk_grows_after_partial_execution(self):
        # Move a decreasing counter by one stride per iteration. The first
        # iterations fit, then the remaining raw body must grow the tape.
        for direction, flags in (('>', []), ('<', ['--allow-negative'])):
            step = direction * 16384
            back = ('<' if direction == '>' else '>') * 16384
            walk = '+++++[-[-' + step + '+' + back + ']' + step + ']+.'
            steps = self.compare(walk, *flags, '--no-cache')[3]
            self.compare(walk, *flags, '--aot', '--no-cache')
            warm = '-[>-[->+.<]<-]>>[-]'
            self.compare(warm + walk, *flags, '--jit', '--no-cache')
            self.compare(walk, *flags, '--max-steps', str(steps - 2))
            self.compare(walk, *flags, '--max-tape', '70000')

    def test_marker_walk_and_pointer_branches(self):
        warm = '-[>-[->+.<]<-]>>[-]'
        for src in ('>>++>>+++[-<<]>>.>>.', '+>+[->]<.', '>++[>+<->-]<.'):
            with self.subTest(source=src):
                self.compare(warm + src, '--jit', '--no-cache')
                self.compare(src, '--aot', '--no-cache')
                self.compare(src, '--max-steps', '10', '--no-cache')

    def test_byte_quotient_at_tape_origin(self):
        b = BF()
        b.setv(4, 255).halve_byte(4, 5, 6, 0, 7).output(0).output(7)
        for backend in ('--interp', '--aot', '--jit'):
            self.compare('-[>-[->+.<]<-]>>[-]<<' + b.code(), backend, '--no-cache')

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

    def test_chunked_aot_matches_interpreter(self):
        # A medium-sized program uses the indexed whole-program emitter.
        # Exercise a long loop body and a tape growth retry after the loop.
        hot = '+' * 255 + '[>[-]<-]'
        filler = '[-]' * 34000
        cross = '[' + '>[-]<' * 1200 + '-]'
        program = hot + filler + '++' + cross + '>' * 70000 + '+.'
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            bf = path / 'chunk.bf'
            bf.write_text(program, encoding='ascii')
            results = []
            for aot in (False, True):
                tape = path / ('aot.tape' if aot else 'normal.tape')
                command = [self.runner, '--quiet', '--stats-json', '--dump-tape', tape]
                if aot:
                    command.extend(['--aot', '--no-cache'])
                command.append(str(bf))
                run = subprocess.run(command, input=b'', capture_output=True, timeout=30)
                stats = json.loads(run.stderr.splitlines()[-1])
                results.append((run.returncode, run.stdout, tape.read_bytes(),
                                stats['steps'], stats['min_addr'], stats['max_addr'],
                                stats['stop']))
                if aot:
                    self.assertGreater(stats['jit_chunks'], 0)
            self.assertEqual(results[1], results[0])

    def test_runtime_jit_compiles_hot_loop(self):
        # The inner loop runs 255 * 255 times even though its enclosing loop
        # spans many windows. The runtime JIT must find it with folding only.
        filler = '>>' + '>+' * 1200 + '<' * 1200 + '<<'
        source = '+' * 255 + '[>' + '+' * 255 + '[>+<-]<' + filler + '-]>>.'
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            program = path / 'hot.bf'
            program.write_text(source, encoding='ascii')
            results = []
            for fast in (False, True):
                command = [self.runner, '--quiet', '--stats-json', '--no-opt']
                if fast:
                    command.append('--fast')
                run = subprocess.run([*command, str(program)], input=b'',
                                     capture_output=True, timeout=30)
                stats = json.loads(run.stderr.splitlines()[-1])
                results.append((run.returncode, run.stdout, stats['steps'],
                                stats['min_addr'], stats['max_addr'],
                                stats['stop']))
                if fast:
                    self.assertGreater(stats['jit_chunks'], 0)
                    self.assertGreater(stats['jit_code_bytes'], 0)
            self.assertEqual(results[1], results[0])

    def test_jit_late_hot_loop_and_cached_step_limit(self):
        # Place the hot body across a 1,024-op window boundary by padding
        # only the skipped prefix. Output prevents loop result caching.
        prefix = '[' + ',[>[-]<-]' * 100000 + '.' * 600 + ']'
        body = '->+[->++<]>.[-]<' + '>+[-]' * 140 + '<' * 141
        hot = '+' * 255 + '[>' + '+' * 255 + '[' + body + ']<-]'
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            program = path / 'late.bf'
            program.write_text(prefix + hot, encoding='ascii')
            tape = path / 'late.tape'

            def execute(*args):
                run = subprocess.run([self.runner, '--quiet', '--stats-json', '--dump-tape',
                                      tape, *args, program], input=b'', capture_output=True,
                                     timeout=30, check=False)
                stats = json.loads(run.stderr.splitlines()[-1])
                result = (run.returncode, run.stdout, tape.read_bytes(), stats['steps'],
                          stats['dispatched_ops'], stats['min_addr'], stats['max_addr'],
                          stats['stop'])
                return result, stats['jit_chunks']

            reference, _ = execute('--interp', '--no-cache')
            self.assertEqual(reference[0], 0)
            self.assertEqual(reference[1], b'\x02' * (255 * 255))
            # Use the same cache path for both backends. The first AOT run
            # must replace the JIT image before reusing its own regions.
            for mode in ('--jit', '--jit', '--aot', '--aot'):
                result, chunks = execute(mode)
                self.assertGreaterEqual(chunks, 2)
                self.assertEqual(result, reference)
            limit = ['--max-steps', '200000']
            limited, _ = execute('--interp', *limit)
            self.assertEqual(limited[-1], 'max_steps')
            for mode in ('--jit', '--aot'):
                self.assertEqual(execute(mode, *limit), (limited, 0))

    def test_chunked_jit_step_limit_and_fallback(self):
        source = ('+' * 255 + '[>[-]<-]' + '[-]' * 34000 +
                  '++[' + '>[-]<' * 1200 + '-]>' + '>' * 70000 + '+.')
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            program = path / 'chunk-limit.bf'
            program.write_text(source, encoding='ascii')
            reference = subprocess.run(
                [self.runner, '--quiet', '--stats-json', '--max-steps', '50000', program],
                input=b'', capture_output=True, timeout=10)
            fast = subprocess.run(
                [self.runner, '--fast', '--quiet', '--stats-json', '--max-steps', '50000',
                 program], input=b'', capture_output=True, timeout=10)
            a = json.loads(reference.stderr.splitlines()[-1])
            b = json.loads(fast.stderr.splitlines()[-1])
            self.assertEqual(fast.returncode, reference.returncode)
            self.assertEqual(fast.stdout, reference.stdout)
            self.assertEqual((b['steps'], b['stop']), (a['steps'], a['stop']))
            self.assertEqual(b['jit_chunks'], 0)

    def test_jit_guard_retries_and_zero_transfers(self):
        # Warm the same window on every run. The first transfer has a zero
        # source and an out-of-range target. The second actually grows the tape
        # or hits the configured limit, depending on the flags.
        warm = '-' + '[>-[->+.<]<-]'
        right = '>' * 70000
        left = '<' * 70000
        source = warm + '>>[-]>[-' + right + '+' + left + ']<+[->-' + right + '++' + left + '<]>.'
        with tempfile.TemporaryDirectory() as td:
            program = Path(td) / 'guard.bf'
            program.write_text(source, encoding='ascii')
            tape = Path(td) / 'guard.tape'
            for options in ([], ['--max-tape', '32']):
                results = []
                for mode in ('--interp', '--jit', '--jit'):
                    run = subprocess.run([self.runner, '--quiet', '--stats-json', mode,
                                          '--dump-tape', tape, *options, program],
                                         input=b'', capture_output=True, timeout=10)
                    stats = json.loads(run.stderr.splitlines()[-1])
                    if mode == '--jit':
                        self.assertGreater(stats['jit_chunks'], 0)
                    results.append((run.returncode, run.stdout, tape.read_bytes(),
                                    stats['steps'], stats['min_addr'], stats['max_addr'],
                                    stats['stop']))
                self.assertEqual(results[0][-1], 'tape' if options else 'normal')
                self.assertEqual(results[1], results[0])
                self.assertEqual(results[2], results[0])

    def test_linked_jit_guard_after_window_crossing(self):
        # Fall through several native windows before growing the tape. A
        # guard must retry in the window that failed, including on cache hits.
        # The odd source delta and negative target exercise byte wrapping.
        body = '->' + '+[+++>---<]>[-]' * 150 + '<' * 151
        # The skipped output puts the body near the end of the first window.
        prefix = '[' + '.' * 800 + ']'
        source = prefix + '-[>-[' + body + ']<-]' + '>' * 70000 + '++[->+<]>.'
        with tempfile.TemporaryDirectory() as td:
            program = Path(td) / 'linked.bf'
            program.write_text(source, encoding='ascii')
            results = []
            for mode in ('--interp', '--jit', '--jit'):
                run = subprocess.run([self.runner, '--quiet', '--stats-json', mode, program],
                                     input=b'', capture_output=True, timeout=10, check=True)
                stats = json.loads(run.stderr.splitlines()[-1])
                if mode == '--jit':
                    self.assertGreaterEqual(stats['jit_chunks'], 2)
                results.append((run.stdout, stats['steps'], stats['dispatched_ops'],
                                stats['min_addr'], stats['max_addr'], stats['stop']))
            self.assertEqual(results[0][0], b'\x02')
            self.assertEqual(results[1], results[0])
            self.assertEqual(results[2], results[0])

    def test_fast_jit_extended_loop_ops(self):
        b = BF()
        b.at(9).at(0).setv(0, 80).loop(0).dec(0)
        b.setv(3, 255).halve_byte(3, 4, 5, 7, 8)
        b.endloop(0).output(7).output(8)
        cases = [
            '+>++<[>]<.',
            '+++[-[->+<]>]>.',
            '++++[-->++<]>.',
            b.code(),
        ]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            program = path / 'extended.bf'
            for source in cases:
                with self.subTest(source=source[:32]):
                    program.write_text(source, encoding='ascii')
                    results = []
                    for flag in (None, '--fast', '--aot'):
                        command = [self.runner, '--quiet', '--stats-json']
                        if flag == '--aot':
                            command.append('--no-cache')
                        if flag:
                            command.append(flag)
                        run = subprocess.run([*command, str(program)], input=b'',
                                             capture_output=True, timeout=10)
                        stats = json.loads(run.stderr.splitlines()[-1])
                        results.append((run.returncode, run.stdout, stats['steps'],
                                        stats['min_addr'], stats['max_addr'],
                                        stats['stop']))
                        if flag == '--aot':
                            self.assertGreater(stats['jit_code_bytes'], 0)
                    self.assertEqual(results[1], results[0])
                    self.assertEqual(results[2], results[0])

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
