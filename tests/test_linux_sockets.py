"""Socket BFSC2 protocol and C -> RV32 -> Brainfuck integration tests."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "stage0")]
import build as bfbuild
from compiler import find_gcc
from test_linux_syscalls import bf_output, frame2


class LinuxSocketsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runner = bfbuild.ensure()

    def run_frames(self, frames, trace=False):
        # Reset the BF cell after each reply before emitting the next frame.
        code = "".join(bf_output(frame) + ",." * size + "[-]" for frame, size in frames)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "socket.bf"
            path.write_text(code, encoding="ascii")
            flags = ["--quiet", "--linux-syscalls"]
            if trace:
                flags.append("--trace-syscalls")
            return subprocess.run([str(self.runner), *flags, str(path)],
                                  capture_output=True, timeout=30)

    def test_socketpair_wire(self):
        data = b"A\x00\xff"
        frames = [
            (frame2(199, 1, 1, 0, 1), 25),
            (frame2(206, 3, 1, len(data), blobs=(data, b"")), 8),
            (frame2(207, 4, 1, len(data)), 17 + 2 * len(data)),
            (frame2(57, 3), 8), (frame2(57, 4), 8),
        ]
        p = self.run_frames(frames, trace=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, b"00000000:0300000004000000" + b"00000003" +
                         b"00000003:00000000" + data.hex().encode() + b"0000000000000000")
        self.assertIn(b"socketpair nr=199", p.stderr)
        self.assertIn(b"recvfrom nr=207", p.stderr)

    def test_errors(self):
        frames = [(frame2(198, 999, 1), 8), (frame2(201, 1, 1), 8),
                  (frame2(210, 255, 0), 8), (frame2(208, 999), 8)]
        p = self.run_frames(frames)
        self.assertEqual((p.returncode, p.stdout),
                         (0, b"ffffff9f" + b"ffffffa8" + b"fffffff7" * 2),
                         p.stderr)

    def test_compiled_examples_and_edges(self):
        try:
            find_gcc()
        except SystemExit:
            self.skipTest("RISC-V GCC is not installed")
        cases = [("examples/linux_socketpair.c",
                  b"socketpair: received=ping eof_after_shutdown=1\n", False),
                 ("examples/linux_tcp.c", b"tcp: port=", True),
                 ("examples/linux_udp.c", b"udp: port=", True),
                 ("examples/linux_message.c",
                  b"message: first=ab second=cdef total=6\n", False),
                 ("tests/fixtures/linux_sockets.c", b"socket edges ok\n", False)]
        with tempfile.TemporaryDirectory() as td:
            program = Path(td) / "socket.bfc"
            for source, expected, prefix in cases:
                with self.subTest(source=source):
                    p = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "compiler.py"),
                                        str(ROOT / source), "--entry", "main_", "--linux-syscalls",
                                        "-o", str(program)], capture_output=True, timeout=600)
                    self.assertEqual(p.returncode, 0, p.stderr.decode("utf8", "replace"))
                    p = subprocess.run([str(self.runner), "--quiet", "--linux-syscalls", str(program)],
                                       capture_output=True, timeout=180)
                    self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                    if prefix:
                        self.assertTrue(p.stdout.startswith(expected), p.stdout)
                    else:
                        self.assertEqual(p.stdout, expected)


if __name__ == "__main__":
    unittest.main()
