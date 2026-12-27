"""Exercise BFSC1 directly and through C -> RV32 -> Brainfuck."""
import subprocess
import sys
import tempfile
import queue
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "stage0")]
import build as bfbuild
from compiler import find_gcc


def bf_output(data):
    """Write bytes using ordinary BF instructions on a single cell."""
    code, old = [], 0
    for byte in data:
        delta = (byte - old) & 255
        code.append("+" * delta if delta <= 128 else "-" * (256 - delta))
        code.append(".")
        old = byte
    return "".join(code)


def frame(nr, a0=0, a2=0, a3=0, payload=b""):
    fields = b"".join((v & 0xffffffff).to_bytes(4, "little").hex().encode()
                      for v in (nr, a0, a2, a3))
    return b"\x1eBFSC1 " + fields + b":" + payload.hex().encode() + b"\n"


def frame2(nr, a0=0, a1=0, a2=0, a3=0, a4=0, a5=0, blobs=()):
    fields = b"".join((v & 0xffffffff).to_bytes(4, "little").hex().encode()
                      for v in (nr, a0, a1, a2, a3, a4, a5))
    return (b"\x1eBFSC2 " + fields + b":" +
            b":".join(blob.hex().encode() for blob in blobs) + b"\n")


class LinuxSyscallTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runner = bfbuild.ensure()

    def run_bf(self, program, *, input=b"", cwd=None, options=(), compressed=False):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / ("program.bfc" if compressed else "program.bf")
            if compressed:
                from bfc import compress_bytes
                path.write_bytes(compress_bytes(program.encode("ascii")))
            else:
                path.write_text(program, encoding="ascii")
            return subprocess.run([str(self.runner), "--quiet", *options, str(path)],
                                  input=input, capture_output=True, cwd=cwd, timeout=60)

    def test_plain_bf_is_unchanged(self):
        data = frame(172)
        p = self.run_bf(bf_output(data) + ",.", input=b"Z")
        self.assertEqual((p.returncode, p.stdout), (0, data + b"Z"))

    def test_fast_mode_keeps_linux_syscall_transport(self):
        data = frame(999)
        for trace in (False, True):
            extra = ("--trace-syscalls",) if trace else ()
            p = self.run_bf(bf_output(data) + ",." * 8,
                            options=("--fast", "--linux-syscalls", *extra))
            self.assertEqual((p.returncode, p.stdout), (0, b"ffffffda"), p.stderr)
            if trace:
                self.assertIn(b"[bfr:syscall]", p.stderr)

    def test_protocol_and_bad_frames(self):
        requests = [(frame(999), b"ffffffda"),       # ENOSYS
                    (b"\x1eBFSC1 bad\n", b"ffffffea"),  # EINVAL
                    (frame(57, 999), b"fffffff7")]  # EBADF
        for request, expected in requests:
            for extra in ((), ("--no-fold",)):
                with self.subTest(request=request, options=extra):
                    p = self.run_bf(bf_output(request) + ",." * 8,
                                    options=("--linux-syscalls", *extra))
                    self.assertEqual((p.returncode, p.stdout), (0, expected), p.stderr)
        data = b"\x00\x1e\xff\n"
        p = self.run_bf(bf_output(frame(64, 1, len(data), payload=data)) + ",." * 8,
                        options=("--linux-syscalls",))
        self.assertEqual((p.returncode, p.stdout), (0, data + b"00000004"))
        p = self.run_bf(bf_output(frame(64, 2, len(data), payload=data)) + ",." * 8,
                        options=("--linux-syscalls",), compressed=True)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"00000004", data))

    def test_protocol_input_and_exit(self):
        p = self.run_bf(bf_output(frame(63, 0, 3)) + ",." * 14, input=b"A\0B",
                        options=("--linux-syscalls",))
        self.assertEqual((p.returncode, p.stdout), (0, b"00000003410042"))
        p = self.run_bf(bf_output(frame(93, 37)), options=("--linux-syscalls",))
        self.assertEqual((p.returncode, p.stdout), (37, b""))

    def test_bfsc2_protocol(self):
        data = b"a\x00b"
        write = frame2(64, 1, 0x10000, 3, blobs=(data,))
        p = self.run_bf(bf_output(write) + ",." * 8,
                        options=("--linux-syscalls",))
        self.assertEqual((p.returncode, p.stdout), (0, data + b"00000003"), p.stderr)

        read = frame2(63, 0, 0x10000, 3)
        p = self.run_bf(bf_output(read) + ",." * 15, input=b"Z\x00!",
                        options=("--linux-syscalls",))
        self.assertEqual((p.returncode, p.stdout), (0, b"00000003:5a0021"), p.stderr)

        # Two input blobs (renameat with two non-existent paths -> ENOENT).
        rename = frame2(38, -100, 0, -100, 0, blobs=(b"nope_a", b"nope_b"))
        p = self.run_bf(bf_output(rename) + ",." * 8,
                        options=("--linux-syscalls",))
        self.assertEqual((p.returncode, p.stdout), (0, b"fffffffe"), p.stderr)

        # Unknown syscall and malformed frame.
        for request, expected in ((frame2(999), b"ffffffda"),
                                  (b"\x1eBFSC2 bad\n", b"ffffffea")):
            with self.subTest(request=request):
                p = self.run_bf(bf_output(request) + ",." * 8,
                                options=("--linux-syscalls",))
                self.assertEqual((p.returncode, p.stdout), (0, expected), p.stderr)

        # exit_group ends the guest with the low 8 bits of a0.
        p = self.run_bf(bf_output(frame2(94, 37)), options=("--linux-syscalls",))
        self.assertEqual((p.returncode, p.stdout), (37, b""), p.stderr)

    def test_bfsc2_trace(self):
        request = frame2(172)
        p = self.run_bf(bf_output(request) + ",." * 8,
                        options=("--linux-syscalls", "--trace-syscalls"))
        self.assertEqual(p.returncode, 0)
        self.assertRegex(p.stdout, rb"^[0-9a-f]{8}$")
        self.assertIn(b"getpid nr=172", p.stderr)
        self.assertIn(b"a5=0x00000000", p.stderr)

    def test_bfsc_init_trace(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "program.bf"
            path.write_text(bf_output(b"\x1eBFSC_INIT\n") + ",." * 8, encoding="ascii")
            p = subprocess.run([str(self.runner), "--quiet", "--linux-syscalls",
                                "--trace-syscalls", "program.bf", "--", "alpha", "two words"],
                               cwd=td, capture_output=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(b"[bfr:syscall] > \\x1eBFSC_INIT\\n\n", p.stderr)
        self.assertIn(b"[bfr:syscall]   BFSC_INIT\n", p.stderr)
        self.assertIn(b'< BFSC_INIT argc=3 argv=["program.bf", "alpha", "two words"]', p.stderr)
        self.assertRegex(p.stderr, rb"reply_bytes=44 wire=42464931[0-9a-f]+\n")

    def test_extended_syscalls_c(self):
        try:
            find_gcc()
        except SystemExit:
            self.skipTest("RISC-V GCC is not installed")
        # The fixture has a 96-byte getcwd buffer. The system temp directory
        # can be much longer, notably in Windows sandbox environments.
        with tempfile.TemporaryDirectory(dir=ROOT / "build") as td:
            path = Path(td)
            program = path / "ext.bfc"
            p = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "compiler.py"),
                                str(ROOT / "tests/fixtures/linux_ext.c"),
                                "--entry", "main_", "--linux-syscalls",
                                "-o", str(program)],
                               capture_output=True, timeout=240)
            self.assertEqual(p.returncode, 0, p.stderr.decode("utf8", "replace"))
            run_dir = path / "run"
            run_dir.mkdir()
            p = subprocess.run([str(self.runner), "--quiet", "--linux-syscalls",
                                str(program)], cwd=run_dir, capture_output=True, timeout=240)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn(p.stdout, (b"ext ok\nsym ok\n", b"ext ok\nsym skip\n"))
            self.assertEqual(list(run_dir.iterdir()), [])

    def test_trace_syscalls(self):
        write = frame(64, 1, 3, payload=b"ok\n")
        read = frame(63, 0, 3)
        program = (bf_output(write) + ",." * 8 + "[-]" + bf_output(read) + ",." * 14 +
                   "[-]" + bf_output(frame(999)) + ",." * 8 + "[-]" +
                   bf_output(b"\x1eBFSC1 bad\n") + ",." * 8 + "[-]" + bf_output(frame(93, 37)))
        for trace in (False, True):
            with self.subTest(trace=trace):
                flags = ("--linux-syscalls",) + (("--trace-syscalls",) if trace else ())
                p = self.run_bf(program, input=b"A\0B", options=flags)
                self.assertEqual(p.returncode, 37)
                self.assertEqual(p.stdout, b"ok\n0000000300000003410042ffffffdaffffffea")
                if not trace:
                    self.assertEqual(p.stderr, b"")
                else:
                    self.assertIn(b"[bfr:syscall] > \\x1e" + write[1:-1] + b"\\n\n", p.stderr)
                    self.assertIn(b"write nr=64 a0=0x00000001 a2=0x00000003", p.stderr)
                    self.assertIn(b"read nr=63", p.stderr)
                    self.assertIn(b"< result=3 wire=00000003410042", p.stderr)
                    self.assertIn(b"unknown nr=999", p.stderr)
                    self.assertIn(b"< result=-38 wire=ffffffda", p.stderr)
                    self.assertIn(b"> \\x1eBFSC1 bad\\n", p.stderr)
                    self.assertIn(b"< result=-22 wire=ffffffea", p.stderr)
                    self.assertIn(b"< exit status=37 (no reply)", p.stderr)

    def test_trace_requires_linux_mode(self):
        p = subprocess.run([str(self.runner), "--trace-syscalls", "unused.bf"],
                           capture_output=True, timeout=10)
        self.assertEqual(p.returncode, 1)
        self.assertIn(b"--trace-syscalls requires --linux-syscalls", p.stderr)

    def test_trace_large_payload_and_escaping(self):
        data = bytes(range(256)) * 16
        request = frame(64, 1, len(data), payload=data)
        p = self.run_bf(bf_output(request) + ",." * 8,
                        options=("--linux-syscalls", "--trace-syscalls"))
        self.assertEqual((p.returncode, p.stdout), (0, data + b"00001000"))
        self.assertIn(b"> \\x1e" + request[1:-1] + b"\\n\n", p.stderr)
        p = self.run_bf(bf_output(b"\x1eBFSC1 bad\\\x01\n") + ",." * 8,
                        options=("--linux-syscalls", "--trace-syscalls"))
        self.assertIn(b"> \\x1eBFSC1 bad\\\\\\x01\\n\n", p.stderr)
        self.assertEqual(p.stdout, b"ffffffea")

    def test_trace_is_visible_before_blocking_read(self):
        with tempfile.TemporaryDirectory() as td:
            program = Path(td) / "read.bf"
            program.write_text(bf_output(frame(63, 0, 1)) + ",." * 10, encoding="ascii")
            p = subprocess.Popen([str(self.runner), "--quiet", "--linux-syscalls",
                                  "--trace-syscalls", str(program)], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
            lines = queue.Queue()
            reader = threading.Thread(target=lambda: lines.put(p.stderr.readline() + p.stderr.readline()),
                                      daemon=True)
            reader.start()
            try:
                try:
                    prefix = lines.get(timeout=15)
                except queue.Empty:
                    self.fail("trace was not flushed before the read blocked")
                self.assertIn(b"read nr=63", prefix)
                p.stdin.write(b"X")
                stdout, stderr = p.communicate(timeout=20)
                self.assertEqual((p.returncode, stdout), (0, b"0000000158"))
                self.assertIn(b"< result=1 wire=0000000158", stderr)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=10)
                reader.join(timeout=10)
                for stream in (p.stdin, p.stdout, p.stderr):
                    stream.close()

    def test_nonblocking_stdin_read(self):
        # fcntl(0, F_SETFL, O_NONBLOCK) then read(0, buf, 1) twice: the first
        # read returns the queued byte, the second reports -EAGAIN.
        set_nb = bf_output(frame2(25, 0, 4, 2048)) + ",.[-]" * 8
        read1 = bf_output(frame2(63, 0, 0x10000, 1))
        program = set_nb + read1 + ",.[-]" * 11 + read1 + ",.[-]" * 8
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "nonblock.bf"
            path.write_text(program, encoding="ascii")
            p = subprocess.Popen([str(self.runner), "--quiet", "--linux-syscalls",
                                  str(path)], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                p.stdin.write(b"A")
                p.stdin.flush()
                p.wait(timeout=20)
                out, err = p.stdout.read(), p.stderr.read()
                self.assertEqual((p.returncode, out),
                                 (0, b"0000000000000001:41fffffff5"), err)
            finally:
                p.stdin.close()
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=10)

    def test_input_output_files(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            (path / "in.bin").write_bytes(b"Q")
            program = path / "p.bf"
            program.write_text(bf_output(frame(63, 0, 1)) + ",." * 10,
                               encoding="ascii")
            p = subprocess.run([str(self.runner), "--quiet", "--linux-syscalls",
                                "-i", str(path / "in.bin"), "-o", str(path / "out.bin"),
                                str(program)], capture_output=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual((path / "out.bin").read_bytes(), b"0000000151")

    def test_cli_and_return_status(self):
        try:
            find_gcc()
        except SystemExit:
            self.skipTest("RISC-V GCC is not installed")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            src = path / "return.c"
            src.write_text("int main_(void) { return 42; }", encoding="ascii")
            for source, inp, status, output in (
                (src, b"", 42, b""),
                (ROOT / "examples/linux_echo.c", b"Hi\0\x1e\xff\n", 0,
                 b"Hi\0\x1e\xff\n"),
            ):
                with self.subTest(source=source):
                    p = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "compiler.py"),
                                        str(source), "--entry", "main_", "--linux-syscalls",
                                        "--run", "-o", str(path / "p.bfc")],
                                       input=inp, capture_output=True, timeout=180)
                    self.assertEqual(p.returncode, status, p.stderr.decode("utf8", "replace"))
                    self.assertEqual(p.stdout, output)

    def test_compiled_c(self):
        try:
            find_gcc()
        except SystemExit:
            self.skipTest("RISC-V GCC is not installed")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            program = path / "program.bfc"
            p = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "compiler.py"),
                                str(ROOT / "tests/fixtures/linux_syscalls.c"),
                                "--entry", "main_", "--linux-syscalls", "-o", str(program)],
                               capture_output=True, timeout=180)
            self.assertEqual(p.returncode, 0, p.stderr.decode("utf8", "replace"))
            for inp, status, output in ((b"Z", 0, b"A\0\x1e\xff\nZ"),
                                         (b"!", 37, b"A\0\x1e\xff\n")):
                with self.subTest(input=inp):
                    p = subprocess.run([str(self.runner), "--quiet", "--linux-syscalls",
                                        str(program)], input=inp, cwd=path,
                                       capture_output=True, timeout=180)
                    self.assertEqual(p.returncode, status, p.stderr)
                    self.assertEqual(p.stdout, output)
                    self.assertEqual((path / "syscall_test.bin").read_bytes(), b"A\0\x1e\xff\n")

    def test_vm_stdio_in_both_modes(self):
        try:
            find_gcc()
        except SystemExit:
            self.skipTest("RISC-V GCC is not installed")
        with tempfile.TemporaryDirectory() as td:
            program = Path(td) / "stdio.bfc"
            for linux in (False, True):
                flags = ["--linux-syscalls"] if linux else []
                with self.subTest(linux=linux):
                    p = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "compiler.py"),
                                        str(ROOT / "tests/fixtures/vm_stdio.c"), "--entry", "main_",
                                        *flags, "-o", str(program)], capture_output=True, timeout=180)
                    self.assertEqual(p.returncode, 0, p.stderr.decode("utf8", "replace"))
                    for data, expected in ((b"ab\xff\n\0ignored", b"ab\xff\n:done\n"),
                                           (b"", b":done\n"), (b"Z", b"Z:done\n")):
                        with self.subTest(data=data):
                            p = subprocess.run([str(self.runner), "--quiet", "--max-steps",
                                                "100000000000", *flags, str(program)],
                                               input=data, capture_output=True, timeout=120)
                            self.assertEqual(p.returncode, 0, p.stderr)
                            self.assertEqual(p.stdout, expected)


if __name__ == "__main__":
    unittest.main()
