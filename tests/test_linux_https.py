"""HTTPS runner I/O tests and an opt-in BearSSL integration test."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "stage0"))
sys.path.insert(0, str(ROOT / "examples"))
from build import ensure
import run_https
from run_guest_https import run_guest


class HttpsOutputTest(unittest.TestCase):
    def test_live_log_and_binary_response(self):
        # The child cannot finish until the parent has displayed and saved
        # its first messages, including a body fragment with no newline.
        script = r"""
from pathlib import Path
import sys, time
console, log, output = map(Path, sys.argv[1:])
print('[bfr] running', file=sys.stderr, flush=True)
print('https: connected', file=sys.stderr, flush=True)
sys.stdout.buffer.write(b'HTTP/1.0 200 OK\r\n\r\n\x00\xff')
sys.stdout.buffer.flush()
while not (b'guest: https: connected' in console.read_bytes()
           and b'runner: [bfr] running' in console.read_bytes()
           and b'https: connected' in log.read_bytes()
           and output.read_bytes().endswith(b'\x00\xff')):
    time.sleep(0.01)
print('https: TLS read request 5 bytes', file=sys.stderr, flush=True)
sys.stdout.buffer.write(b'\nhttps: body line\n')
"""
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            log = work / "logs" / "run.log"
            output = work / "responses" / "response.bin"
            console = work / "console.txt"
            command = [sys.executable, "-c", script, str(console), str(log), str(output)]
            with console.open("w", encoding="utf-8") as terminal, redirect_stdout(terminal):
                status = run_guest(command, output, log, 10, runner_prefix="runner: ")
            self.assertEqual(status, 0)
            self.assertEqual(output.read_bytes(), b"HTTP/1.0 200 OK\r\n\r\n\x00\xff\nhttps: body line\n")
            recorded = log.read_bytes()
            for part in (b"[bfr] running", b"https: connected", b"HTTP/1.0 200 OK",
                         b"\x00\xff", b"https: TLS read request 5 bytes", b"https: body line"):
                self.assertIn(part, recorded)
            self.assertNotIn(b"guest: ", recorded)
            self.assertNotIn(b"body line", console.read_bytes())

    def test_public_paths_and_body(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            ca = work / "root.der"
            ca.write_bytes(b"0test")
            console = io.StringIO()

            def runner(command, output, log, timeout, **kwargs):
                self.assertNotIn("--trace-syscalls", command)
                self.assertEqual(timeout, 0)
                output.write_bytes(b"HTTP/1.0 200 OK\r\nContent-Length: 4\r\n\r\nbody")
                return 0

            with (patch.multiple(run_https, ROOT=work, find_bearssl=lambda path: work,
                                 find_runner=lambda: work / "bfr", find_gcc=lambda: work / "gcc",
                                 build_stamp=lambda: "test"),
                  patch.object(socket, "getaddrinfo", return_value=[(0, 0, 0, "", ("127.0.0.1", 443))]),
                  patch.object(subprocess, "run") as build,
                  patch.object(run_https, "run_guest", side_effect=runner) as run,
                  redirect_stdout(console)):
                build.return_value.returncode = 0
                args = ["public", "https://localhost/", "--ca", str(ca), "--no-trace-syscalls",
                        "--timeout", "0", "--print-body"]
                self.assertEqual(run_https.main(args), 0)
                self.assertIn("--debug-stderr", build.call_args.args[0])
                command, output, log, _ = run.call_args.args
                key = Path(command[-1]).stem.removeprefix("client-")
                self.assertEqual(output, work / "build" / "https-public" / f"response-{key}.bin")
                self.assertEqual(log, output.with_name(f"run-{key}.log"))
                self.assertIn("\nbody\nresult: OK", console.getvalue())
                custom = ["--log", str(work / "custom.log"), "-o", str(work / "custom.bin")]
                self.assertEqual(run_https.main(args + custom), 0)
                self.assertEqual(run.call_args.args[1:3], (work / "custom.bin", work / "custom.log"))

    def test_timeout_drains_pipes(self):
        script = "import sys, time\nprint('https: waiting', file=sys.stderr, flush=True)\ntime.sleep(30)"
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(io.StringIO()):
            work = Path(folder)
            log = work / "run.log"
            with self.assertRaises(subprocess.TimeoutExpired):
                run_guest([sys.executable, "-c", script], work / "response.bin", log, 1)
            self.assertIn(b"https: waiting", log.read_bytes())


@unittest.skipUnless(os.environ.get("BFVMN_BEARSSL"), "requires BearSSL source and an extended runtime")
class GuestHttpsTest(unittest.TestCase):
    def test_authenticated_response(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        from run_https import split_guest_output

        now = datetime.now(timezone.utc)

        def issue(name, ca=None):
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
            cert = (x509.CertificateBuilder().subject_name(subject)
                    .issuer_name(ca[0].subject if ca else subject).public_key(key.public_key())
                    .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
                    .not_valid_after(now + timedelta(days=1))
                    .add_extension(x509.BasicConstraints(ca=ca is None, path_length=None), critical=True))
            if ca:
                cert = cert.add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
            return cert.sign(ca[1] if ca else key, hashes.SHA256()), key

        root = issue("BFVMN test root")
        leaf, key = issue("localhost", root)
        runner = ensure()
        body = b"Brainfuck HTTPS\x00\xff\n"
        response = f"HTTP/1.0 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
        with tempfile.TemporaryDirectory() as folder, socket.socket() as listener:
            work = Path(folder)
            (work / "root.der").write_bytes(root[0].public_bytes(serialization.Encoding.DER))
            (work / "leaf.pem").write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
            (work / "leaf.key").write_bytes(key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()))
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_2
            context.set_ciphers("ECDHE-RSA-AES128-GCM-SHA256")
            context.load_cert_chain(work / "leaf.pem", work / "leaf.key")
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(3600)
            port = str(listener.getsockname()[1])
            program = work / "client.bfc"
            build = subprocess.run([sys.executable, str(ROOT / "examples/build_linux_https.py"),
                                    os.environ["BFVMN_BEARSSL"], "localhost", "127.0.0.1",
                                    str(work / "root.der"), "--port", port, "--path", "/binary",
                                    "-o", str(program)], cwd=ROOT, capture_output=True, timeout=1200)
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)

            observed = []

            def serve():
                try:
                    peer, _ = listener.accept()
                    with peer, context.wrap_socket(peer, server_side=True) as tls:
                        request = b""
                        while b"\r\n\r\n" not in request:
                            chunk = tls.recv(4096)
                            if not chunk:
                                raise EOFError("guest disconnected before sending its request")
                            request += chunk
                        observed.append(request)
                        tls.sendall(response)
                except (OSError, EOFError) as exc:
                    observed.append(exc)

            server = threading.Thread(target=serve, daemon=True)
            server.start()
            result = subprocess.run([runner, "--linux-syscalls", "--quiet", program],
                                    capture_output=True, timeout=3600)
            server.join(timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(observed, [f"GET /binary HTTP/1.0\r\nHost: localhost:{port}\r\n"
                                        "Connection: close\r\n\r\n".encode()])
            # Guest diagnostics share stdout with the binary HTTP response.
            # Content-Length preserves the final newline and non-text bytes.
            diagnostics, actual = split_guest_output(result.stdout)
            self.assertEqual(actual, response)
            for line in diagnostics:
                self.assertTrue(line.startswith(b"https:") or not line.strip(), line)


if __name__ == "__main__":
    unittest.main()
