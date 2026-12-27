"""Compare translated BF output and full 32-bit cells with the stage1 reference."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'stage1'))

from ref_s1 import S1Error, run
from s1_to_bf import LowerError, Translator, bytes_of, translate


class StreamingTranslationTest(unittest.TestCase):
    def test_replayed_fragments_match_buffered_translation(self):
        src = ("k1#3 [1 q2#17\n"
               ">3 k3#9 <3 c3@2 X1#7\n"
               "L1#1 L1#1 ]1\n") * 12
        owners = ["loop", "body", "body"] * 12
        buffered = Translator(line_owners=owners, explain=True)
        expected = buffered.run(src).encode("ascii")
        chunks = []
        streamed = Translator(sink=chunks.append, line_owners=owners, explain=True)
        streamed.b._chunk_size = 4096

        with patch.object(streamed, "_emit_item", wraps=streamed._emit_item) as emit:
            self.assertEqual(streamed.stream(src), len(expected))
        self.assertLess(emit.call_count, buffered.n_ins - 12)  # exclude 12 fused instructions
        self.assertGreater(len(chunks), 1)
        self.assertEqual(b"".join(chunks), expected)
        self.assertEqual(streamed.segments, buffered.segments)
        self.assertEqual(streamed.details, buffered.details)
        self.assertEqual(streamed.stats, buffered.stats)
        self.assertEqual(streamed.n_ins, buffered.n_ins)
        self.assertEqual(streamed.b.pos, buffered.b.pos)
        self.assertEqual(streamed.b.max_addr, buffered.b.max_addr)


class TranslationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=build, prefix='bfdiag')
        cls.addClassCleanup(temp.cleanup)
        cls.work = Path(temp.name)
        cls.runner = cls.work / 'bfr.exe'
        # bfr needs stage0/lzma/; build it through stage0/build.py.
        sys.path.insert(0, str(ROOT / 'stage0'))
        import build as bfbuild
        bfbuild.build(cls.runner, opt='-O2')

    def check_translation(self, source):
        expected = run(source, limit=1000)
        program = self.work / 'program.bf'
        dump = self.work / 'tape.bin'
        program.write_text(translate(source), encoding='ascii')
        actual = subprocess.run([self.runner, '--quiet', '--dump-tape', dump,
                                 '--max-steps', '1000000000', program],
                                input=b'', stdout=subprocess.PIPE, check=True)
        self.assertEqual(actual.stdout, expected.out, source)
        data = dump.read_bytes()
        for tape, cells in enumerate(expected.tapes):
            for index, value in enumerate(cells[:4]):
                start = bytes_of(index, tape)[0]
                word = int.from_bytes(data[start:start + 4], 'little')
                self.assertEqual(word, value, (source, tape, index))

    def test_bitwise_preserves_source_and_third_byte(self):
        for op in '&|^':
            with self.subTest(op=op):
                self.check_translation(
                    f'>1 k1#0x12345678 <1 k1#0xabcdef12 {op}1@1 .1')

    def test_wide_product_and_operand_aliases(self):
        for a, b in ((0, 1), (0xffffffff, 0xffffffff), (0x80000000, 2),
                     (0x12345678, 0x90abcdef)):
            prefix = f'k1#{a} >1 k1#{b} >1 c1@0 *1@1 '
            for suffix in ('>1 c1@0 u1@1', '<1 u1@0', '<1#2 u1@1',
                           '>1 c1@1 u1@0', '<1 c1@0 u1@1'):
                source = prefix + suffix + ' .1'
                with self.subTest(source=source):
                    self.check_translation(source)
                    chunks = []
                    tr = Translator(sink=chunks.append)
                    tr.stream(source)
                    self.assertEqual(b''.join(chunks), translate(source).encode())
                    self.assertEqual('mul-wide' in tr.stats, suffix != '<1 c1@0 u1@1')

    def test_small_signed_displacements(self):
        for delta in (2, 4, 127, 128, 255):
            self.check_translation(
                f'k1#0xffffffff a1#{delta} >1 k1#0 b1#{delta} >1 '
                f'k1#{delta} b1#{delta} >1 k1#{0x1000000 - delta} a1#{delta}')

    def test_multiply_and_compare(self):
        for op in '*st':
            for suffix in ('', '@2', '@1'):
                with self.subTest(op=op, suffix=suffix):
                    self.check_translation(
                        f'>2 >2 k2#0x12345678 <2 k2#0x80000003 {op}2{suffix} .2')

    def test_comparison_boolean_is_a_word(self):
        self.check_translation('k3#1 J3#2 .3')
        self.check_translation('k3#1 >3 k3#2 <3 t3 .3')
        self.check_translation('k3#1 >3 k3#2 <3 t3@1 .3')
        self.check_translation('k3#1 >3 k3#0xffffffff <3 s3@1 .3')

    def test_equality_peephole(self):
        for k in (0, 0x80402010, 0xffffffff):
            for v in (k, k ^ 0x10000):
                self.check_translation(f'k1#{v} X1#{k} L1#1 .1')
        self.check_translation('k1#0 X1#7 L2#1 .1 .2')

    def test_large_shift(self):
        self.check_translation('k1#1 G1#32 k2#2 H2#33 k3#0x80000000 I3#32')

    def test_byte_partition_and_aliased_copy(self):
        for shift in (0, 8, 16, 24):
            for pivot in (0, 1, 127, 255, 256):
                self.check_translation(
                    f'k1#0xff807f00 c1@0 H1#{shift} A1#255 L1#{pivot} .1 '
                    f'k2#0x00807fff >2 c2@0 H2#{shift} A2#255 L2#{pivot} .2')

    def test_equal_byte_carry_and_borrow(self):
        # A carry or borrow across a 0xff operand leaves the byte unchanged.
        for op in 'qr':
            self.check_translation(
                f'>1#3 k1#0xffffffff <1#3 k1#0x81230001 {op}1@3 .1 '
                f'k2#0x007fffff {op}2@0 .2 k3#0x80000000 {op}3@0 .3')
        self.check_translation('k1#0x00ffffff +1 k2#0x01000000 -2 k3#0 -3')

    def test_mask_borrow_and_sign_boundaries(self):
        for pivot in (0xff, 0x100, 0xff0100, 0x80000000, 0xfffffffe):
            for value in (pivot - 1, pivot, pivot + 1):
                self.check_translation(
                    f'k1#{value} L1#{pivot} k2#{value} J2#{pivot} '
                    f'k3#{value} a3#{pivot}')
        self.check_translation(
            'k1#0x81fe7f80 X1#0x81807fff k2#0x12345678 O2#0x8001ff00 '
            'k3#0xfedcba98 A3#0xff017f03')
        for n in (7, 8, 15, 16, 23, 24, 31):
            self.check_translation(
                f'k1#0x81234567 I1#{n} k2#0x71234567 H2#{n} k3#0xffff0001 G3#{n}')

    def test_counted_pointer_moves(self):
        source = 'k1#2 [1 >1#57 a1#6 <1#57 -1 ]1 >1#0 >1#57 c2@0 .1 >2# comment\n'
        self.check_translation(source)
        self.assertEqual(run('>2#257 k2#42 <2#257 c2@257 .2', tape0=2).out, b'*')
        with self.assertRaises(S1Error):
            run('>3#1 <3#2')
        with self.assertRaises(LowerError):
            translate('>3#1 <3#2')

    def test_indexed_word_read_write(self):
        self.check_translation(
            '>1#259 k1#0x12345678 <1#259 k1#3 f1@256 '
            '>1 c2@0 X1#0x01010101 <1 F1@256 k1#0 f1@256 >1 .1 '
            '<1 k1#3 f1@256 >1 .1 <1 k1#3 f1@256 >1 .1')

    def test_indexed_word_moves_carry_between_slots(self):
        self.check_translation(
            '>2#577 k2#0x87654321 <2#577 k2#321 f2@256 >2 .2 '
            'k2#0xbadc0ffe <2 F2@256 f2@256 >2 .2')

    def test_indexed_word_rewinds_across_nibble_boundaries(self):
        # Write first, then revisit in reverse order so aliasing two walks
        # or leaving a stale rewind mark changes the observed result.
        indices = (0, 15, 16, 31, 255, 256, 271, 511)
        writes = [f'k1#{i} >1 k1#{0xaabb0000 + i} <1 F1@256' for i in indices]
        reads = [f'k1#{i} f1@256 >1 .1 <1' for i in reversed(indices)]
        self.check_translation(' '.join(writes + reads))

    def test_indexed_word_24bit(self):
        out = run(
            'k1#0x100003 >1 k1#0x12345678 <1 F1%65536 '
            'k1#0x100003 f1%65536 >1 .1').out
        self.assertEqual(out, b'\x78')

    def test_indexed_word_24bit_page_and_rewind(self):
        import bfc

        # Two indices differ only in bits 12..15. A missing page walk or
        # stale marker would return the second byte for the first index.
        source = (
            'k1#2 >1 k1#0x10a5b <1 '
            '[1 >1 >1 +1 <1 F1%65536 q1#0xf000 <1 -1 ]1 '
            'k1#0x10a5b f1%65536 >1 .1')
        encoder = bfc.Compressor()
        Translator(sink=encoder.write).stream(source)
        program = self.work / 'page.bfc'
        program.write_bytes(encoder.finish())
        actual = subprocess.check_output([self.runner, '--quiet', '--no-cache', program],
                                         timeout=60)
        self.assertEqual(actual, run(source).out)

    def test_indexed_word_24bit_base_range(self):
        with self.assertRaises(LowerError):
            translate('k1#0 f1%256')
        with self.assertRaises(S1Error):
            translate('k1#0 q1%256')

    def test_word_data_does_not_move_the_stage1_pointer(self):
        self.check_translation('>3 Y3@0:01020304aabbccdd .3 <3 .3')

    def test_mul_in_loop(self):
        self.check_translation('k1#2 k2#3 >2 k2#7 <2 [1 *2@1 -1 ]1 .2')


if __name__ == '__main__':
    unittest.main(verbosity=2)
