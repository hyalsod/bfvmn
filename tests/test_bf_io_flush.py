"""A blocking BF input must make earlier output visible to its caller."""
import queue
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

    def interact(self, program, expected, reply):
        p = subprocess.Popen([str(self.runner), "--quiet", str(program)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, bufsize=0)
        received = queue.Queue()

        def read_prefix():
            data = bytearray()
            while len(data) < len(expected):
                part = p.stdout.read(len(expected) - len(data))
                if not part:
                    break
                data.extend(part)
            received.put(bytes(data))

        reader = threading.Thread(target=read_prefix, daemon=True)
        reader.start()
        try:
            try:
                prefix = received.get(timeout=15)
            except queue.Empty:
                self.fail("output was not flushed before BF input")
            self.assertEqual(prefix, expected)
            p.stdin.write(reply)
            p.stdin.close()
            p.wait(timeout=20)
            return p.returncode, p.stdout.read(), p.stderr.read()
        finally:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=10)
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
                    status, rest, err = self.interact(path, prompt, b"Z")
                    self.assertEqual(status, 0, err)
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
            fields = b"".join(n.to_bytes(4, "little").hex().encode("ascii")
                              for n in (63, 0, 16, 0))
            status, rest, err = self.interact(path, b"\x1eBFSC1 " + fields + b":\n",
                                              b"00000000")
            self.assertEqual(status, 0, err)
            self.assertTrue(rest.startswith(b"\x1eBFSC1 "), rest)


if __name__ == "__main__":
    unittest.main()
