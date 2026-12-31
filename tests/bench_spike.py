"""Time a real Spike boot on bfr and check it against a native run.

From the repository root, pass the compiled host executable, the BFC and
a directory containing matching vmlinux.sim.bin, virt16m.dtb and rootfs.ext2.
Both machines use disk snapshots and the same poweroff input. A positive
--steps exercises demand paging, while zero preloads both images and runs
until shutdown. The native reference is outside the timed interval.

Read bfr stdout as it arrives. Only the interval between the simulator's
start and stop lines counts towards guest instructions per second. The
process interval includes loading, translation, guest execution and exit.
"""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time

PROGRESS = re.compile(rb"spike: guest steps=\d+ pc=[0-9a-f]+ priv=\d+ mtime=[0-9a-f]+\n")
STOP = re.compile(rb"spike: stopped steps=(\d+) (reason=[^\n]+)\n")
NATIVE = re.compile(rb"\[spike_rv32sim\] stopped after (\d+) instructions\n(reason=.*)\n$", re.S)
INPUT = "examples/linux_kernel/scripts/test/poweroff.input"


def measure(args, inputs, ref):
    command = [args.bfr, "--linux-syscalls", "--" + args.backend, "--stats-json",
               "--max-tape", "536870912", args.bfc, "--", *inputs]
    started = stopped = None
    transcript = bytearray()
    with tempfile.TemporaryFile() as log:
        begin = time.perf_counter()
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=log) as child:
            timeout = threading.Timer(args.timeout, child.kill)
            timeout.start()
            try:
                for line in child.stdout:
                    now = time.perf_counter()
                    if line.startswith(b"spike: starting guest "):
                        started = now
                    elif started is not None:
                        transcript.extend(line)
                        if b"spike: stopped steps=" in line:
                            stopped = now
                status = child.wait()
                elapsed = time.perf_counter() - begin
            finally:
                timeout.cancel()
        log.seek(0)
        diagnostics = log.read().splitlines()
    if status or started is None or stopped is None:
        raise RuntimeError(f"missing boot or exit report, status={status}, {diagnostics[-2:]}")
    stats = json.loads(diagnostics[-1])
    if (stats["backend"] != args.backend or stats["stop"] != "normal"
            or not stats["guest_exited"] or stats["guest_status"]):
        raise RuntimeError(f"unexpected backend or exit: {stats}")
    # The JIT can retain its requested backend name after interpreter fallback.
    if not stats["jit_code_bytes"]:
        raise RuntimeError(f"the native {args.backend} backend was unavailable")

    # A progress line can interrupt a UART line in the middle of a word.
    output = bytes(transcript).replace(b"\r", b"")
    native = ref.stderr.replace(b"\r", b"")
    checkpoints = PROGRESS.findall(output)
    if checkpoints != PROGRESS.findall(native):
        raise RuntimeError("guest progress differs from the native reference")
    uart = STOP.sub(b"", PROGRESS.sub(b"", output))
    if uart != ref.stdout.replace(b"\r", b""):
        raise RuntimeError("UART output differs from the native reference")
    result = STOP.findall(output)
    expected = NATIVE.search(native)
    if not expected or result != [(expected[1], expected[2].replace(b"\n", b" "))]:
        raise RuntimeError(f"stop report differs from the native reference: {result}")
    steps = int(expected[1])
    if args.steps:
        if steps != args.steps or not expected[2].startswith(b"reason=instruction limit\n"):
            raise RuntimeError("guest did not reach the requested instruction limit")
    elif not expected[2].startswith(b"reason=power down\ncode=00005555\nmmio=00100000\n"):
        raise RuntimeError("guest did not power off through syscon")
    return dict(backend=args.backend, steps=steps, checkpoints=len(checkpoints),
                uart_bytes=len(uart), startup_s=round(started - begin, 6),
                guest_s=round(stopped - started, 6), wall_s=round(elapsed, 6),
                guest_ips=round(steps / (stopped - started)), stop=result[0][1].decode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", type=Path)
    parser.add_argument("bfc", type=Path)
    parser.add_argument("images", type=Path)
    parser.add_argument("--bfr", default=os.environ.get("BFR", "build/bfr.exe" if os.name == "nt"
                                                        else "build/bfr"))
    parser.add_argument("--backend", choices=("word", "jit"), default="word")
    parser.add_argument("--steps", type=int, default=0)
    parser.add_argument("--progress", type=int, default=1_000_000)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--timeout", type=int, default=1200)
    args = parser.parse_args()
    if min(args.repeat, args.progress, args.timeout) < 1 or args.steps < 0:
        parser.error("steps must be nonnegative and other counts positive")
    images = args.images.resolve()
    inputs = [images / "vmlinux.sim.bin", images / "virt16m.dtb", "--disk", images / "rootfs.ext2",
              "--input", INPUT, "--progress-steps", str(args.progress), "--max-steps", str(args.steps)]
    ref = subprocess.run([args.host.resolve(), *inputs], stdin=subprocess.DEVNULL,
                         capture_output=True, check=True, timeout=args.timeout)
    for _ in range(args.repeat):
        print(json.dumps(measure(args, inputs, ref)), flush=True)


if __name__ == "__main__":
    main()
