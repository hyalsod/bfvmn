"""Opt-in TLS integration test. Set BFVMN_BEARSSL to the BearSSL source path."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "stage0"))
sys.path.insert(0, str(ROOT / "examples"))
from build import ensure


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
