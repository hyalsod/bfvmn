#!/usr/bin/env python3
"""Check and time the native bfr backends on a standalone BF program.

Run python tests/bench_bfr.py path/to/mandelbrot.bf after building bfr.
The program receives EOF on stdin. Each invocation uses a fresh process
with the cache disabled. The interpreter and one untimed run per native
backend dump the tape. Timed runs still check stdout, command counts and
the observed tape span. A program too short to trigger JIT compilation
does not provide a native JIT timing.

The process interval includes launch and collecting the captured output.
The runner reports its own execution and wall intervals in seconds.
"""

import argparse
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import tempfile
from time import perf_counter


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "build" / ("bfr.exe" if os.name == "nt" else "bfr")


def run(args, backend, dump=None):
    cmd = [args.runner, "--" + backend, "--no-cache", "--quiet", "--stats-json"]
    if dump is not None:
        cmd.extend(["--dump-tape", dump])
    cmd.append(args.program)
    start = perf_counter()
    result = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                            timeout=args.timeout)
    elapsed = perf_counter() - start
    if result.returncode:
        raise RuntimeError(f"{backend} exited with {result.returncode}: {result.stderr!r}")
    stats = json.loads(result.stderr)
    if stats["backend"] != backend or stats["stop"] != "normal":
        raise RuntimeError(f"unexpected execution result: {stats}")
    if backend != "interp" and not stats["jit_code_bytes"]:
        raise RuntimeError(f"{backend} generated no native code")
    state = (result.stdout, stats["steps"], stats["min_addr"], stats["max_addr"])
    return state, (stats["run_seconds"], stats["wall_seconds"], elapsed)


def check_run(args, backend):
    # Close the handle before bfr opens the file on Windows.
    with tempfile.NamedTemporaryFile(suffix=".tape", delete=False) as f:
        path = Path(f.name)
    try:
        state, _ = run(args, backend, path)
        return state, path.read_bytes()
    finally:
        path.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("program", type=Path)
    parser.add_argument("--runner", type=Path, default=RUNNER)
    parser.add_argument("--repeat", type=int, default=11)
    parser.add_argument("--timeout", type=float, default=60, help="seconds per process")
    args = parser.parse_args()
    if args.repeat < 1 or args.timeout <= 0:
        parser.error("--repeat and --timeout must be positive")

    samples = {"aot": [], "jit": []}
    expected, tape = check_run(args, "interp")
    for backend in samples:
        if check_run(args, backend) != (expected, tape):
            raise RuntimeError(f"{backend} output, steps or tape differ from interpreter")
    print(f"output={len(expected[0])} bytes  steps={expected[1]}  tape={expected[2]}..{expected[3]}")
    for _ in range(args.repeat):
        for backend, times in samples.items():
            actual, timing = run(args, backend)
            if actual != expected:
                raise RuntimeError(f"{backend} changed result on timed run {len(times) + 1}")
            times.append(timing)
    print(f"median of {args.repeat} runs per backend (ms)")
    for backend, times in samples.items():
        execution, wall, process = (1000 * median(values) for values in zip(*times))
        print(f"{backend}  run={execution:.2f}  wall={wall:.2f}  process={process:.2f}")


if __name__ == "__main__":
    main()
