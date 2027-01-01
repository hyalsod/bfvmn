[简体中文](STATUS.zh.md)

# Test coverage and reproduction

This document describes how the project is verified at each stage, which test
files cover which component, and how to reproduce a run from a clean checkout.
The implemented/unimplemented feature list is in [LIMITATIONS.md](LIMITATIONS.md).

## 1. Verification approach

The chain has three independent execution paths for the same program:

1. `stage2/rv32i_sim.py` executes the RV32I flat image directly.
2. `stage1/ref_s1.py` executes the stage1 program with a reference interpreter.
3. `stage0/bfr` executes the generated standard Brainfuck.

Tests compare these paths against each other and against hand-computed expected
values. For example, `tests/test_e2e.py` runs each C case through both the
stage1 reference interpreter and real BF execution; both must agree with the
expected result. `tests/test_translation.py` compares the polyfill output cell
by cell against the reference interpreter. `tests/test_rvasm.py` compares
assembled images and disassembly against real GCC/binutils.

## 2. Test suite

`tests/run_all.py` runs every `tests/test_*.py` file and reports pass/fail
counts. Tests that compile C require the RISC-V GCC toolchain described in
[README.md](README.md); without it they fail with a toolchain error. Tests for
optional features are skipped when their prerequisites are missing.

| Area | Test files | What is checked |
| --- | --- | --- |
| End-to-end C → BF | `test_e2e.py`, `test_array.py`, `test_md5.py`, `test_compiler_entry.py` | full chain, arrays/stack frames, MD5 vs `hashlib`, entry resolution and CLI errors |
| RV32I assembler | `test_rvasm.py` | images and disassembly byte-for-byte against real GCC/binutils, directives, relocations, error paths |
| RV32I → stage1 | [test_dynamic_memory.py](tests/test_dynamic_memory.py), `test_rv32m.py`, `test_float.py` | byte and halfword lanes, cross-word accesses, partial permissions, M extension across layers, compile-time float folding and runtime failure |
| RV32I code generation | [test_codegen_rv32.py](tests/test_codegen_rv32.py), [test_sparse_memory.py](tests/test_sparse_memory.py) | constant propagation, computed jump targets, workspace placement and direct global accesses, large zero-filled ranges, permissions and bank boundaries |
| Spike CPU | [test_spike_cpu.py](tests/test_spike_cpu.py), [spike_cpu.c](tests/spike_cpu.c) | Sv32 remapping and permissions, split faults, LR/SC, modified code, timer interrupts and poweroff |
| stage1 → BF code generation | [test_codegen_s1.py](tests/test_codegen_s1.py), [test_indexed_walk.py](tests/test_indexed_walk.py) | fused copies and comparisons, streaming output, 16-bit and 24-bit indexing, sparse initialization and scratch cleanup |
| stage1 reference interpreter and polyfill | `test_translation.py`, `test_polyfill.py`, `test_polyfill_binop.py`, `test_polyfill_bitwise.py`, `test_shifts.py`, `test_word_add.py`, `test_word_bitop.py`, `test_bytebf_core.py`, `test_bytebf_incdec.py` | each stage1 operation against the reference interpreter |
| BF runner and format | `test_bf_loops.py`, `test_bf_io_flush.py`, `test_bfc.py` | loop semantics, I/O flushing, `.bfc` round-trip, step-count equality between `.bf` and `.bfc` |
| Word backend | [test_word_backend.py](tests/test_word_backend.py) | compare BF and BFC with the interpreter across arithmetic, byte I/O, loops, sparse and indexed memory, tape limits, cache isolation, tracing and fallback |
| Heatmaps and reports | `test_heatmap.py`, `test_asm_heatmap.py`, `test_explain.py` | folding-independent heatmaps, region maps, HTML reports |
| Linux syscalls and HTTPS | `test_linux_syscalls.py`, `test_linux_sockets.py`, `test_linux_https.py` | syscall lowering and host transport, socket behavior, live HTTPS logs and binary responses, optional BearSSL integration |

Run `python tests/test_spike_cpu.py` with host GCC on PATH. Each case
starts a fresh simulator process and needs no kernel image. For a comparison
with Linux running under BF, follow the [Spike guide](examples/linux_kernel/docs/SPIKE.md).
The [Spike benchmark](tests/bench_spike.py) needs matching images and the
native and BFC builds. It runs separately from `run_all.py` and verifies
guest progress, serial output and the stop report before printing a rate.

Environment switches:

- `BFVMN_MD5_BF=1`: enable the full MD5 BF execution test (slow).
- `BFVMN_BEARSSL=/path/to/bearssl-0.6`: enable the guest HTTPS test, which also
  requires Python `cryptography`.
- `RVASM_TOOLCHAIN`: directory containing `riscv-none-elf-gcc` for
  `test_rvasm.py`.
- `BFR` selects an existing runner for `test_codegen_s1.py`,
  `test_indexed_walk.py` and `test_dynamic_memory.py`. All three default to
  `build/bfr.exe` and disable caching.
  The [code generation benchmark](tests/bench_codegen.py) takes the runner
  path separately via `--runner`. See [FINDINGS.md](FINDINGS.md) for a 4 MiB run.

## 3. Reproduction

```powershell
# Build the BF runner
python stage0/build.py

# Check native fusion, region budgets, cache switching and tape retries
cargo test --release --locked --manifest-path stage0/bfr/Cargo.toml

# Run all tests
python tests\run_all.py

# Run one layer at a time
python compiler.py examples\md5.c --keep -o build\md5.bfc
'abc' | python stage2/rv32i_sim.py examples\md5_build\prog.bin `
            --sym examples\md5_build\prog.sym.json --entry _start
'abc' | python stage1/ref_s1.py examples\md5_build\prog.s1
'abc' | .\build\bfr.exe build\md5.bfc

# Run a real program end to end
'abc' | python compiler.py examples\md5.c --run
```

`build/` holds `bfr.exe` and the RISC-V toolchain (`build/tc/x/`); `.bf`/`.bfc`
outputs are generated on demand by `compiler.py`.

## 4. Implementation status

- All four stages are implemented and runnable: C (GCC) → RV32I assembly →
  RV32I flat image → stage1 → standard BF → `bfr`.
- The stage2 compiler implements the RV32I base integer subset plus RV32M and
  ecall services 1–3. Unsupported instructions raise an explicit error rather
  than generating wrong code.
- The stage1 polyfill implements the subset listed in
  [LIMITATIONS.md](LIMITATIONS.md); the reference interpreter implements the full
  specification and is used for differential tests.
- `bfr` provides the optimizing interpreter, word backend, x86-64 JIT, AOT cache, heatmaps
  and Linux syscall transport. See [stage0/bfr/README.md](stage0/bfr/README.md).
- `compiler.py` supports compressed `.bfc` output, assembly heatmaps and BF
  explain reports.

## 5. Component files

| Component | Files |
| --- | --- |
| End-to-end CLI | `compiler.py` |
| Reports | `asm_heatmap.py`, `bf_explain.py` |
| stage0 executor | `stage0/bfr/`, `stage0/bfc.py`, `stage0/build.py`, `stage0/lzma/` |
| stage1 | `stage1/s1_to_bf.py`, `stage1/ref_s1.py`, `stage1/bfcore.py`, `stage1/bytebf.py`, `stage1/wordops.py`, `stage1/runtimeops.py` |
| stage2 | `stage2/rvasm.py`, `stage2/rv32i_to_s1.py`, `stage2/rv32i_sim.py`, `stage2/linux_syscalls.py` |
| Tests | `tests/` |
