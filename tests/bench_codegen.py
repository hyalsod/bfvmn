#!/usr/bin/env python3
"""Measure RV32 to stage1 to BF code generation without a C toolchain.

Run python tests/bench_codegen.py [--repeat 5] [--runner build/bfr.exe].
Use --large-mib 4 to include a write and read near the end of a zero-filled
section and of the simulated RAM. Both programs use the same loaded value.
Each workload starts with a load from writable data and emits a result byte.
Assembly and reference checks are outside the timings. Stage2 includes compiler
construction. Stage1 streams BF to a discard sink. The BFC timing independently
runs the compiler's stage1 translation with parallel compression and file I/O,
so it includes stage1 and should not be added to the stage1 column.

Times are medians after one warm-up. Registers and output are checked against
the RV32 simulator in stage1 and, with an existing bfr, in the final program.
"""

import argparse
import json
from pathlib import Path
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import compiler
from bytebf import bytes_of
from ref_s1 import run
from rv32i_sim import RV32Sim
from rv32i_to_s1 import RV32Compiler
from rvasm import assemble
from s1_to_bf import Translator


WORKLOADS = {
    "arithmetic": """
    li t1, 12
    li t2, 5
loop:
    add a0, a0, t2
    slli t3, a0, 7
    srli t4, a0, 25
    or a0, t3, t4
    xor a0, a0, t1
    andi t3, a0, 255
    sub a0, a0, t3
    addi t1, t1, -1
    bnez t1, loop
    add a0, a0, t3
""",
    # More than 64 blocks exercise the dispatch tree and its leaf guards.
    "branches": "".join(f"""
    andi t1, a0, {1 << (i % 8)}
    beqz t1, skip{i}
    addi a0, a0, {i + 1}
skip{i}:
""" for i in range(40)),
    "memory": """
    li t1, 4
loop:
    lbu t2, 0(t0)
    add a0, a0, t2
    sb a0, 0(t0)
    addi t0, t0, 1
    addi t1, t1, -1
    bnez t1, loop
""",
    "constants": """
    li t1, 0x10001
    li t2, 0xff00ff00
    li t3, 11
    add t4, t1, t2
    xor t5, a0, t4
    srl t5, t5, t3
    and a0, t5, t2
    sltu a1, a0, t1
    or a0, a0, a1
""",
}


def benchmark(name, body, work, repeat, runner, large=0):
    asm = assemble(f"""
.text
main:
    la t0, seed
    lw a0, 0(t0)
{body}
    li a7, 2
    ecall
    ret
.data
.balign 4
seed: .word 0x12345678
""")
    sections = dict(asm.symbol_json["sections"])
    if name == "large_bss":
        sections[".bss"] = dict(addr=0x20000, size=large, flags="aw", nobits=True)
    ram = large if name == "large_ram" else None
    s1, bfc = work / "program.s1", work / "program.bfc"
    timings = []
    for _ in range(repeat + 1):
        start = perf_counter()
        comp = RV32Compiler(asm.image, asm.symbols, asm.entry_addr,
                            base=asm.base, sections=sections, ram_bytes=ram)
        source = comp.gen()
        middle = perf_counter()
        commands = Translator(sink=lambda chunk: None).stream(source)
        end = perf_counter()
        s1.write_text(source, encoding="utf-8")
        before_bfc = perf_counter()
        raw, size = compiler.stage1_to_bfc(s1, bfc)
        after_bfc = perf_counter()
        timings.append((middle - start, end - middle, after_bfc - before_bfc))
        if commands != raw:
            raise ValueError(f"{name} BF command counts differ")

    sim = RV32Sim(asm.image, base=asm.base, mem_size=0x20000 + large)
    sim.run(asm.entry_addr, sp=comp.sp_init)
    ref = run(source, limit=5_000_000)
    if ref.tapes[0][:32] != sim.x or ref.out != sim.out:
        raise ValueError(f"{name} stage1 registers or output differ from RV32")
    steps = "-"
    if runner:
        dump = work / "tape.bin"
        # Each guest word occupies 64 BF cells. Allow for bank alignment and
        # read only the register prefix even when the dump covers many MiB.
        result = subprocess.run(
            [runner.resolve(), "--quiet", "--no-cache", "--stats-json",
             "--max-tape", str((64 << 20) + 16 * large),
             "--dump-tape", dump, bfc],
            input=b"", capture_output=True, check=True, timeout=180)
        with dump.open("rb") as stream:
            tape = stream.read(32 * 64)
        registers = [int.from_bytes(bytes(tape[p] for p in bytes_of(i, 0)), "little")
                     for i in range(32)]
        if registers != sim.x or result.stdout != sim.out:
            raise ValueError(f"{name} BF registers or output differ from RV32")
        steps = json.loads(result.stderr.splitlines()[-1])["steps"]

    times = " ".join(f"{median(t) * 1000:10.3f}" for t in zip(*timings[1:]))
    print(f"{name:11} {len(source.splitlines()):8} {ref.steps:9} {raw:11} "
          f"{size:9} {steps:>14} {times}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--runner", type=Path, help="existing bfr executable")
    parser.add_argument("--large-mib", type=int, default=0,
                        help="also access the last word of a large BSS and RAM")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    if args.large_mib < 0:
        parser.error("--large-mib must be nonnegative")
    print("workload    s1_lines  s1_steps bf_commands bfc_bytes       bf_steps "
          " stage2_ms  stage1_ms     bfc_ms")
    with tempfile.TemporaryDirectory() as tmp:
        for name, body in WORKLOADS.items():
            benchmark(name, body, Path(tmp), args.repeat, args.runner)
        if args.large_mib:
            size = args.large_mib << 20
            access = "\n    sw a0, 0(t0)\n    lw a0, 0(t0)\n"
            benchmark("large_bss", f"li t0, {0x20000 + size - 4}" + access,
                      Path(tmp), args.repeat, args.runner, size)
            benchmark("large_ram", "addi t0, sp, 60" + access,
                      Path(tmp), args.repeat, args.runner, size)


if __name__ == "__main__":
    main()
