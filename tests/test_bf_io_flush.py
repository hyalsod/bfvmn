"""A blocking BF input must make earlier output visible to its caller."""
import queue
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "stage0"), str(ROOT)]
import build as bfbuild
from bfc import compress_bytes
from compiler import find_gcc


def output_code(data):
    code, old = [], 0
    for byte in data:
        delta = (byte - old) & 255
        code.append("+" * delta if delta <= 128 else "-" * (256 - delta))
        code.append(".")
        old = byte
    return "".join(code)


class FlushTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runner = bfbuild.ensure()

    def interact(self, program, *exchanges):
        """Wait for each prompt before sending the corresponding reply."""
        p = subprocess.Popen([str(self.runner), "--quiet", str(program)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, bufsize=0)
        received = queue.Queue()

        def read_prefix(want):
            data = bytearray()
            while len(data) < want:
                part = p.stdout.read(want - len(data))
                if not part:
                    break
                data.extend(part)
            received.put(bytes(data))

        reader = None
        try:
            for expected, reply in exchanges:
                want = expected if isinstance(expected, int) else len(expected)
                reader = threading.Thread(target=read_prefix, args=(want,), daemon=True)
                reader.start()
                try:
                    prefix = received.get(timeout=15)
                except queue.Empty:
                    self.fail("output was not flushed before BF input")
                if not isinstance(expected, int):
                    self.assertEqual(prefix, expected)
                p.stdin.write(reply)
            p.stdin.close()
            p.wait(timeout=20)
            return p.returncode, prefix, p.stdout.read(), p.stderr.read()
        finally:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=10)
            if reader is not None:
                reader.join(timeout=10)
            for stream in (p.stdin, p.stdout, p.stderr):
                stream.close()

    def test_prompt_before_input_in_bf_and_bfc(self):
        prompt = b"\x1eBFSC1 request without newline"
        code = output_code(prompt) + ",."
        with tempfile.TemporaryDirectory() as td:
            for compressed in (False, True):
                with self.subTest(compressed=compressed):
                    path = Path(td) / ("p.bfc" if compressed else "p.bf")
                    if compressed:
                        path.write_bytes(compress_bytes(code.encode("ascii")))
                    else:
                        path.write_text(code, encoding="ascii")
                    status, prefix, rest, err = self.interact(path, (prompt, b"Z"))
                    self.assertEqual(status, 0, err)
                    self.assertEqual(prefix, prompt)
                    self.assertEqual(rest, b"Z")

    def test_compiled_protocol_without_linux_mode(self):
        try:
            find_gcc()
        except SystemExit:
            self.skipTest("RISC-V GCC is not installed")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "echo.bfc"
            p = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "compiler.py"),
                                str(ROOT / "examples/linux_echo.c"), "--entry", "main_",
                                "--linux-syscalls", "-o", str(path)],
                               capture_output=True, timeout=180)
            self.assertEqual(p.returncode, 0, p.stderr.decode("utf8", "replace"))
            # Without host syscall handling the test must supply argv[0]
            # before the guest can issue its first BFSC2 read request.
            arg = path.name.encode("ascii")
            startup = b"BFI1" + struct.pack("<II", 1, len(arg)) + arg
            status, prefix, rest, err = self.interact(
                path, (b"\x1eBFSC_INIT\n", startup), (65, b"00000000"))
            self.assertEqual(status, 0, err)
            self.assertTrue(prefix.startswith(b"\x1eBFSC2 3f000000"), prefix)
            self.assertTrue(prefix.endswith(b":\n"), prefix)
            self.assertTrue(rest.startswith(b"\x1eBFSC2 5d000000"), rest)


if __name__ == "__main__":
    unittest.main()
