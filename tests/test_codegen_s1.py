"""Check stage1 absolute-copy fusions against the reference interpreter.

Set BFR to use a pinned executable. The tests disable the runner cache.
They compare all four bytes of both the source and the destination, including
the other two tapes that share the same scratch area. The streaming test
reuses the same source, destination and BF head for several different
operations to expose collisions in the fragment cache.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'stage1'))

from bytebf import bytes_of
from ref_s1 import parse, run
from s1_to_bf import Translator

BFR = Path(os.environ.get('BFR', ROOT / 'build' / 'bfr.exe'))


class CopyFusionTest(unittest.TestCase):
    def compare(self, source):
        expected = run(source)
        with tempfile.NamedTemporaryFile(dir=ROOT / 'build', suffix='.bf',
                                         delete=False) as tmp:
            program = Path(tmp.name)
            self.addCleanup(program.unlink, missing_ok=True)
            tmp.write(Translator().run(source).encode('ascii'))
        dump = program.with_suffix('.bin')
        self.addCleanup(dump.unlink, missing_ok=True)
        output = subprocess.check_output(
            [BFR, '--quiet', '--no-cache', '--dump-tape', dump, program],
            input=b'', timeout=30)
        data = dump.read_bytes()
        self.assertEqual(output, expected.out, source)
        for tape, cells in enumerate(expected.tapes):
            for index, value in enumerate(cells[:20]):
                pos = bytes_of(index, tape)[0]
                self.assertEqual(int.from_bytes(data[pos:pos + 4], 'little'),
                                 value, (source, tape, index))

    def test_comparisons_and_source_preservation(self):
        for k in (0, 1, 0xff, 0x100, 0x00ff0100, 0x80000000, 0xffffffff):
            # The copy travels in both directions. Nonzero destination bytes
            # must disappear even when the result is false.
            self.compare(
                f'k1#{k} >1#19 k1#0xffffffff c1@0 X1#{k} L1#1 .1 '
                f'k2#0xffffffff >2#19 k2#{k} <2#19 c2@19 X2#{k ^ 0x10000} L2#1 .2 '
                f'k3#{k} >3 c3@0 L3#{k} .3 '
                f'>3 c3@0 L3#{(k + 1) & 0xffffffff} .3 '
                f'>3 c3@0 L3#{(k - 1) & 0xffffffff} .3')

    def test_extract_lanes_and_partial_masks(self):
        for shift in (0, 8, 16, 24, 27, 32):
            self.compare(
                f'k1#0x81fe7f12 >1 k1#0xffffffff c1@0 H1#{shift} A1#0xff00037f '
                f'>1 c1@0 H1#{shift} >1 c1@0 A1#0 >1 c1@0 A1#0xff00ff00 '
                f'k2#0x81fe7f12 c2@0 H2#{shift} A2#0x8000ff03 '
                f'k3#0x81fe7f12 >3 c3@0 H3#{shift} A3#0xffffffff')

    def test_short_byte_tests_and_cross_tape_boundaries(self):
        for pivot in (0, 1, 127, 255, 256):
            self.compare(
                f'k1#0x1234567f >1 c1@0 A1#255 L1#{pivot} .1 '
                f'k2#0x765432ff c2@0 A2#255 L2#{pivot} .2 '
                f'k3#0xabcdef00 >3 c3@0 H3#8 A3#255 L3#{pivot} .3')
        self.compare('k1#0x12345678 >1 c1@0 X1#0x12345678 L2#1 '
                     '>1 c1@0 H2#8 A1#255 >1 c1@0 H1#8 A2#255 '
                     '>1 c1@0 L3#1 >1 c1@0 A1#255 L2#1')

    def test_distant_copy_uses_fewer_commands(self):
        for suffix in ('L1#256', 'X1#10 L1#1', 'H1#16 A1#255', 'A1#255'):
            source = 'c1@64 ' + suffix
            separate = Translator()
            for ins in parse(source):
                separate.translate_ins(ins)
            self.assertLess(len(Translator().run(source)), len(separate.b), suffix)

    def test_zero_result_does_not_visit_the_source(self):
        for suffix in ('A1#0', 'H1#24 A1#256', 'L1#0', 'H1#8 A1#255 L1#0'):
            with self.subTest(suffix=suffix):
                self.assertEqual(Translator().run('c1@65536 ' + suffix),
                                 Translator().run('z1'))
                self.compare('k1#0xffffffff >1 k1#255 c1@0 ' + suffix + ' .1')

    def test_cache_keeps_lane_mask_pivot_and_instruction_counts(self):
        # Each output returns the BF head to the same byte before the next
        # copy. Some identical fragments represent different numbers of ops.
        source = 'k1#0xff802401 >1 .1\n' + (
            'c1@0 A1#255 .1 c1@0 H1#0 A1#255 .1 c1@0 H1#8 A1#255 .1\n'
            'c1@0 H1#8 A1#15 .1 c1@0 L1#1 .1 c1@0 X1#0 L1#1 .1\n'
            'c1@0 X1#128 L1#1 .1 c1@0 L1#128 .1 c1@0 L1#129 .1\n'
        ) * 3
        owners = ['init'] + ['extract', 'zero', 'compare'] * 3
        buffered = Translator(line_owners=owners, explain=True)
        expected = buffered.run(source).encode('ascii')
        chunks = []
        streamed = Translator(sink=chunks.append, line_owners=owners, explain=True)
        self.assertEqual(streamed.stream(source), len(expected))
        self.assertEqual(b''.join(chunks), expected)
        self.assertEqual(streamed.n_ins, len(parse(source)))
        self.assertEqual(streamed.stats, buffered.stats)
        self.assertEqual(streamed.segments, buffered.segments)
        self.assertEqual(streamed.details, buffered.details)


if __name__ == '__main__':
    unittest.main()
