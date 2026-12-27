#!/usr/bin/env python3
"""Run a Brainfuck HTTPS guest and optionally serve a local TLS response.

Both run_https.py modes use run_guest to drain the two BFR pipes concurrently.
Each run records raw bytes from both pipes in one log. Guests built by the
wrappers reserve stdout for HTTP and send complete https: lines to stderr,
alongside the runner's diagnostics and optional syscall trace. Standalone
guest images can also mix https: lines and the response on stdout.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from itertools import chain
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / "build" / "guest-https-test"
RESPONSE = b"HTTP/1.0 200 OK\r\nContent-Length: 9\r\n\r\nBF TLS ok"


def serve(listener: socket.socket, context: ssl.SSLContext,
          errors: list[BaseException]) -> None:
    try:
        peer, address = listener.accept()
        print(f"server: accepted TCP connection from {address}", flush=True)
        with peer, context.wrap_socket(peer, server_side=True) as channel:
            print(f"server: TLS {channel.version()} {channel.cipher()[0]}", flush=True)
            request = b""
            while b"\r\n\r\n" not in request:
                chunk = channel.recv(4096)
                if not chunk:
                    raise EOFError("guest disconnected before sending its request")
                request += chunk
            first_line = request.splitlines()[0]
            print(f"server: request {first_line.decode('ascii', 'replace')}", flush=True)
            channel.sendall(RESPONSE)
            print(f"server: sent {len(RESPONSE)} response bytes", flush=True)
    except BaseException as exc:
        errors.append(exc)
        print(f"server: {exc!r}", flush=True)


def pump_stdout(stream, log, response) -> None:
    # A standalone --program can start with guest diagnostics. Otherwise the
    # entire stream is HTTP, including any body lines that look like logs.
    first = stream.readline()
    if not first.startswith(b"https:"):
        chunk = first
        while chunk:
            log.write(chunk)
            log.flush()
            response.write(chunk)
            response.flush()
            chunk = stream.read1(65536)
        return

    pending = None
    for line in chain((first,), stream):
        log.write(line)
        log.flush()
        if line.startswith(b"https:"):
            if pending is not None:
                # The guest adds a newline between the response body and the next debug line; drop it
                if pending.endswith(b"\n"):
                    pending = pending[:-1]
                response.write(pending)
                pending = None
            print("guest: " + line.decode("utf-8", "replace").rstrip(), flush=True)
        else:
            if pending is not None:
                response.write(pending)
            pending = line
        response.flush()
    if pending is not None:
        response.write(pending)
        response.flush()


def pump_stderr(stream, log, runner_prefix: str = "") -> None:
    for line in stream:
        log.write(line)
        log.flush()
        prefix = "guest: " if line.startswith(b"https:") else runner_prefix
        print(prefix + line.decode("utf-8", "replace").rstrip("\r\n"), flush=True)


def run_guest(command: list[str], output_path: Path, log_path: Path, timeout: float,
              *, runner_prefix: str = "") -> int:
    """Stream BFR output, draining both pipes before closing files even on timeout."""
    if (output_path.resolve() == log_path.resolve() or
            (output_path.exists() and log_path.exists() and output_path.samefile(log_path))):
        raise SystemExit("--output and --log must refer to different files")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    with (output_path.open("wb") as output, log_path.open("wb") as log,
          subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process,
          ThreadPoolExecutor(max_workers=2) as readers):
        # A failed reader (e.g. disk full) leaves BFR blocked on a full pipe.
        def stop_on_error(reader):
            if reader.exception() is not None:
                process.kill()

        try:
            stdout = readers.submit(pump_stdout, process.stdout, log, output)
            stderr = readers.submit(pump_stderr, process.stderr, log, runner_prefix)
            stdout.add_done_callback(stop_on_error)
            stderr.add_done_callback(stop_on_error)
            status = process.wait(timeout=timeout or None)
            stdout.result()
            stderr.result()
        except BaseException:
            process.kill()
            raise
    elapsed = time.monotonic() - started
    print(f"runner: exit {status}, elapsed {elapsed:.1f} seconds", flush=True)
    return status


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--program", type=Path,
                        help="guest .bfc (default: build/https-debug.bfc with --rebuild, "
                             "otherwise build/guest-https-test/latest.bfc)")
    parser.add_argument("--runner", type=Path, default=ROOT / "build" / "bfr.exe")
    parser.add_argument("--cert", type=Path, default=ARTIFACTS / "rsa-leaf.pem")
    parser.add_argument("--key", type=Path, default=ARTIFACTS / "rsa-leaf.key")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18449)
    parser.add_argument("--output", type=Path, default=ARTIFACTS / "latest-output.bin")
    parser.add_argument("--log", type=Path, default=ARTIFACTS / "latest-run.log")
    parser.add_argument("--timeout", type=float, default=7200,
                        help="runner timeout in seconds; 0 disables it")
    parser.add_argument("--aot", action="store_true", help="enable bfr AOT execution")
    parser.add_argument("--jit", action="store_true", help="enable bfr JIT execution")
    parser.add_argument("--trace-syscalls", action=argparse.BooleanOptionalAction,
                        default=True, help="record and print the BFSC2 syscall trace")
    parser.add_argument("--rebuild", action="store_true",
                        help="rebuild the guest before running it")
    parser.add_argument("--bearssl", type=Path,
                        default=ROOT / "build" / "https-study" / "bearssl-0.6")
    parser.add_argument("--root-ca", type=Path,
                        default=ARTIFACTS / "rsa-root.der")
    parser.add_argument("--path", default="/")
    parser.add_argument("--rsa-progress", type=int, default=1,
                        help="pass through to the build; report every N RSA windows")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not 1 <= args.port <= 65535:
        raise SystemExit("port must be between 1 and 65535")
    program = args.program
    if program is None:
        program = (ROOT / "build" / "https-debug.bfc" if args.rebuild
                   else ARTIFACTS / "latest.bfc")
    if args.rebuild:
        build = [sys.executable, str(ROOT / "examples" / "build_linux_https.py"),
                 str(args.bearssl), "localhost", "127.0.0.1", str(args.root_ca),
                 "--port", str(args.port), "--path", args.path,
                 "--rsa-progress", str(args.rsa_progress), "--debug-stderr", "-o", str(program)]
        subprocess.run(build, cwd=ROOT, check=True)
    for path, description in ((program, "guest program"), (args.runner, "runner"),
                              (args.cert, "server certificate"), (args.key, "server key")):
        if not path.is_file():
            raise SystemExit(f"missing {description}: {path}")

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_2
    ciphers = "ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256"
    try:
        # OpenSSL 3 defaults to security level 2, which rejects 1024-bit RSA keys.
        context.set_ciphers(ciphers + ":@SECLEVEL=1")
    except ssl.SSLError:
        context.set_ciphers(ciphers)
    context.load_cert_chain(args.cert, args.key)
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((args.host, args.port))
    listener.listen(1)
    server_timeout = args.timeout + 5 if args.timeout else None
    listener.settimeout(server_timeout)

    server_errors: list[BaseException] = []
    server = threading.Thread(target=serve, args=(listener, context, server_errors),
                              daemon=True)
    server.start()
    command = [str(args.runner), "--linux-syscalls"]
    if args.trace_syscalls:
        command.append("--trace-syscalls")
    if args.aot:
        command.append("--aot")
    if args.jit:
        command.append("--jit")
    command.append(str(program))
    print(f"run: {' '.join(command)}", flush=True)
    try:
        status = run_guest(command, args.output, args.log, args.timeout)
        server.join(timeout=5)
    except subprocess.TimeoutExpired:
        print(f"runner: timed out after {args.timeout:g} seconds", flush=True)
        print(f"log: {args.log}", flush=True)
        return 1
    finally:
        listener.close()
    actual = args.output.read_bytes()
    print(f"output: {len(actual)} bytes in {args.output}", flush=True)
    print(f"log: {args.log}", flush=True)
    if server.is_alive():
        print("server: still waiting for a connection", flush=True)
    return 0 if status == 0 and actual == RESPONSE and not server_errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
