"""Check stage1 indexed loads and stores against the reference interpreter.

Set BFR to select an existing runner. Each execution uses an uncached BFC
program and checks output, selected full words and the dedicated walk cells.
The two index widths share those cells across all three stage1 tapes.
The size test streams to a compressor without allocating the addressed
memory, so it also covers bases beyond the runner's default tape limit.
"""

import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'stage1'), str(ROOT / 'stage0')]

import bfc
from bfcore import BF
from bytebf import SLOT, WALK, bytes_of
from ref_s1 import S1Error, run
from s1_to_bf import LowerError, Translator

BFR = Path(os.environ.get('BFR', ROOT / 'build' / 'bfr.exe'))


class IndexedWalkTest(unittest.TestCase):
    def compare(self, source, slots):
        expected = run(source, limit=1000)
        encoder = bfc.Compressor()
        Translator(sink=encoder.write).stream(source)
        with tempfile.NamedTemporaryFile(suffix='.bfc', delete=False) as stream:
            program = Path(stream.name)
            self.addCleanup(program.unlink, missing_ok=True)
            stream.write(encoder.finish())
        dump = program.with_suffix('.bin')
        self.addCleanup(dump.unlink, missing_ok=True)
        output = subprocess.check_output(
            [BFR, '--quiet', '--no-cache', '--max-tape', str(128 << 20),
             '--dump-tape', dump, program],
            input=b'', timeout=60)
        self.assertEqual(output, expected.out)
        data = dump.read_bytes()
        for slot in slots:
            for tape, words in enumerate(expected.tapes):
                offset = bytes_of(slot, tape)[0]
                value = int.from_bytes(data[offset:offset + 4], 'little')
                self.assertEqual(value, words[slot] if slot < len(words) else 0,
                                 (slot, tape))
        for lane in range(WALK, SLOT):
            self.assertFalse(any(data[lane::SLOT]), f'dirty walk lane {lane}')

    def test_minimum_bank_bases(self):
        for marker, base in (('@', 256), ('%', 65536)):
            for op in ('f', 'F'):
                with self.subTest(op=op, marker=marker):
                    invalid = f'{op}1{marker}{base - 1}'
                    with self.assertRaises(S1Error):
                        run(invalid)
                    with self.assertRaises(LowerError):
                        Translator().run(invalid)
                    self.compare(f'{op}1{marker}{base}', (0, 1, base))

    def test_data_walk_counters_fit_the_slot(self):
        # A 16-slot stride and one hex digit per WALK cell bound the
        # distance. Streaming does not allocate the target tape.
        limit = 16 << (4 * (SLOT - WALK))
        translator = Translator(sink=lambda chunk: None)
        translator.stream(f'Y1@{limit - 1}:01000000')
        self.assertGreaterEqual(translator.b.max_addr, (limit - 1) * SLOT + 3)
        with self.assertRaises(LowerError):
            Translator().stream(f'Y1@{limit}:01000000')

    def test_carry_across_banks_and_repeated_rewind(self):
        # Both targets are slot 0x20000 on separate tapes. The narrow
        # access carries into bit 16, and the wide access needs that bit
        # from the index itself. High garbage must be masked before addition.
        self.compare('''
            >2#17 >3#17
            k2#0xdeadffff >2 k2#0x80abcdef <2
            k3#0xa5010000 >3 k3#0xff000100 <3
            k1#3 [1
                F2@65537 F3%65536
                >2 z2 <2 >3 z3 <3
                f3%65536 >3 .3 +3 <3
                f2@65537 >2 .2 +2 <2
                -1
            ]1
        ''', (0, 17, 18, 0x10000, 0x1ffff, 0x20000))

    def test_zero_distance_and_overlapping_operands(self):
        # The first walk stays at the index slot. The second starts to
        # the right of the base and stores to the operand slot itself.
        self.compare('''
            >1#256 k1#0x80000000 f1@256 >1 .1
            k1#2 >1 k1#0x11223344 <1 F1@256 f1@256 >1 .1
            k1#0 >1 k1#0x1234abcd <1 F1@256 >1 z1 <1 f1@256 >1 .1
        ''', range(256, 260))

    def test_forward_walk_transfer_order(self):
        # The JIT can carry the control byte when its transfer comes last.
        # Use a four-byte stride to isolate one counter and one payload.
        translator = Translator()
        translator._walk([0, 1], 4, mark=2, payload=(3,))
        expected = BF()
        expected.loop(0).dec(0).inc(6)
        expected.move_val(1, 5).move_val(3, 7).move_val(0, 4).endloop(4)
        self.assertEqual(translator.b.code(), expected.code())

    def test_bank_rewind(self):
        # Stores have plain backward loops. The bank adjustment must
        # rewind before the high byte, and only for nonzero step counts.
        for gap in (256, 257, 65535):
            code = Translator().run(f'>1#58 F1@{58 + gap}')
            rewinds = re.findall(r'\[-(<+)\]', code)
            strides = [256, 16, 1] if gap == 256 else [257, 256, 16, 1]
            self.assertEqual([len(move) for move in rewinds], [s * SLOT for s in strides])

    def test_wide_page_bias_boundary(self):
        # At the last biased gap the page count is 240 + 15. One more
        # slot requires the full displacement path. Both use all five
        # strides and must rewind through the reused counter cells.
        for gap in (241 * 4096 - 1, 241 * 4096):
            base = 58 + gap
            with self.subTest(gap=gap):
                self.compare(f'''
                    >2#58 k2#0xab01ffff >2 k2#0x12345678 <2
                    k1#2 [1 F2%{base} >2 z2 <2 f2%{base} >2 .2 +2 <2 -1 ]1
                ''', (58, 59, base, base + 0x1ffff))

    def test_constant_leg_and_full_high_byte(self):
        # From MEM_INDEX (58), cover distances 256/257 and 65535/65536,
        # plus two intermediate banks. At gap and index 0xffff the bank
        # and high byte counters both reach 255. Repeat with a zero index.
        for base in (314, 315, 2304, 9587, 65593, 65594):
            with self.subTest(base=base):
                self.compare(f'''
                    >2#58 k2#0x7fffffff >2 k2#0x12345678 <2 F2@{base}
                    k2#0 >2 k2#0x87654321 <2 F2@{base}
                    k2#0xffff f2@{base} >2 .2 <2
                    k2#0 f2@{base} >2 .2
                ''', (58, 59, base, base + 65535))

    def test_sparse_data_runs_and_rewind(self):
        # Cross a 4 MiB guest gap, overwrite one word and visit another
        # tape before returning. The loop repeats with nonzero old data.
        base = (1 << 20) + 65536
        source = f'''
            k1#2 [1
                Y3@{base}:0102030405060708 Y3@{base + 1}:11223344
                Y2@{base - 65537}:aabbccdd Y1@17:22446688
                k3#1 f3@{base} >3 .3 <3 -1
            ]1
        '''
        self.compare(source, (0, 1, 17, base - 65537, base, base + 1))
        run = f'Y1@{base}:01020304 Y1@{base + 1}:05060708 .1'
        translator = Translator(sink=lambda chunk: None)
        self.assertLess(translator.stream(run), 32768)
        self.assertGreaterEqual(translator.b.max_addr, (base + 1) * SLOT + 3)

    def test_large_base_has_bounded_code_size(self):
        # Bound the compressed size as well as the cost of expanding the
        # loop bodies. A compact file alone does not guarantee long strides.
        base = (1 << 20) + 17
        for op in ('f', 'F'):
            for form, bits in (('@', 16), ('%', 24)):
                with self.subTest(op=op, form=form):
                    encoder = bfc.Compressor()
                    translator = Translator(sink=encoder.write)
                    with patch.object(translator, '_walk', wraps=translator._walk) as walk:
                        size = translator.stream(f'{op}1{form}{base}')
                    strides = [1, 16, 256] if bits == 16 else [1, 16, 256, 4096, 65536]
                    self.assertEqual([call.args[1] for call in walk.call_args_list],
                                     [s * SLOT for s in strides])
                    self.assertLess(size, (1 if bits == 16 else 70) << 20)
                    self.assertLess(len(encoder.finish()), 12 << 10)
                    self.assertGreaterEqual(translator.b.max_addr,
                                            (base + (1 << bits)) * SLOT - 1)


if __name__ == '__main__':
    unittest.main()
