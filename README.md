# bfvmn — C to Brainfuck compiler chain

[简体中文](README.zh.md)

`bfvmn` compiles C into standard Brainfuck through four stages. The C front end
is a real RISC-V GCC; everything after the assembly file is implemented in this
repository. Each stage can be run and tested on its own, which makes it possible
to compare the same program at every level: RV32I simulation, the stage1
reference interpreter, and real Brainfuck execution.

## Highlights

The three results below are built through the complete chain in this
repository, from C source to Brainfuck, and run on `bfr`.

### MD5

[The MD5 example](examples/md5.c) implements RFC 1321. The Linux syscall
build reads one line from stdin and prints the lowercase hex digest.

```powershell
python compiler.py examples/md5.c --linux-syscalls -o build/md5.bfc
'abc' | ./build/bfr.exe --linux-syscalls --quiet ./build/md5.bfc
# 900150983cd24fb0d6963f7d28e17f72
```

The measured build occupies 70,566 bytes and expands to 35,794,739 BF
commands. For the three bytes `abc` without a line ending, the optimizing
interpreter dispatched 1,744,061 operations covering 5,735,249,213 BF steps.
Median total time on Windows x86-64 was 39.4 ms with caching disabled and
9.4 ms with a warm IR cache. See [the measurements](FINDINGS.md) for the
exact input and timing procedure.

![MD5 in bfr](docs/md5.png)

### HTTPS client

[The HTTPS client](examples/linux_https.c) and BearSSL 0.6 compile to an
RV32IM image and then to Brainfuck. The guest performs the TLS 1.2 handshake,
verifies the certificate chain and hostname, sends an HTTP/1.0 GET and parses
the response. Linux RV32 syscalls provide TCP, time and random bytes.

```powershell
python examples/run_https.py local --cert-type ec --jit --no-trace-syscalls --rebuild
python examples/run_https.py local --cert-type ec --jit --no-trace-syscalls
python examples/run_https.py public https://www.bearssl.org/ --print-body
```

The local EC test produced a 1,900,792-byte `build/https-debug.bfc` with
549,087,103 BF commands. On Windows x86-64, the full command took 34.762 s
for one rebuild with a cold cache and a median of 15.112 s across three
runs reusing the guest and native code. Each run returned the same 47-byte
response. [FINDINGS.md](FINDINGS.md) gives the BFR execution times.

The guest embeds the host, IPv4 address, port, path and DER root certificate.
Omit `--no-trace-syscalls` to see the syscall trace shown below.

![HTTPS client syscall trace](docs/https_cliect.png)

### Linux kernel port

[`examples/linux_kernel/`](examples/linux_kernel/README.md) runs a real minimal
Linux 6.12 `!MMU` RV32IMA kernel with a busybox initramfs. The current BF route
compiles the freestanding RV32IMA simulator
[`sim/spike_rv32sim.c`](examples/linux_kernel/sim/spike_rv32sim.c) into
`spike_rv32sim_linux.bfc` (2,663,678 bytes). With `--linux-syscalls` it loads
`vmlinux.sim.bin` and `virt4m.dtb` through Linux syscalls and interprets the
guest on the BF target. The kernel reaches `/init`, which starts BusyBox ash as
an interactive shell; the console shows the expected panic when the shell
exits.

```
Run /init as init process
BusyBox v1.36.1 ... built-in shell (ash)
# uname
Linux
Kernel panic - not syncing: Attempted to kill init! exitcode=0x00000000
```

Run from the repository root:

```powershell
python compiler.py examples\linux_kernel\sim\spike_rv32sim.c `
  -o examples\linux_kernel\build\phase0\spike_rv32sim_linux.bfc `
  --arch rv32im --ram-bytes 4096 --linux-syscalls
.\build\bfr.exe --linux-syscalls --jit --no-cache --quiet --max-tape 134217728 `
  --input examples\linux_kernel\scripts\test\shell.input `
  .\examples\linux_kernel\build\phase0\spike_rv32sim_linux.bfc
```

In a cold Windows x86-64 JIT run (`--jit --no-cache`) with an input file
containing `uname` and `exit`, the first kernel message (`Linux version ...`)
appears at 24.29 s, the shell prompt at 220.61 s, `uname` output at 221.13 s,
and the simulator stops at 221.46 s after 22,528,468 guest instructions. The
run executes 592,868,410,074,709,343 BF steps in 203.68 s with 752 JIT regions
and 8,379,049 bytes of generated code, averaging about 112,000 guest
instructions per second plus about 20.6 s of startup. The native host simulator
finishes the same run in about 0.13-0.19 s. See
[the Linux measurements](examples/linux_kernel/README.md) for details.

![Linux kernel booting on bfr](docs/a_running_linux.png)

## Pipeline

```
  C source
    │  riscv-none-elf-gcc 15.2.0  -march=rv32i|rv32im -mabi=ilp32 -O2 -S
    ▼
  RV32I assembly
    │  stage2/rvasm.py                  assembler + linker
    ▼
  RV32I flat image + symbol table
    │  stage2/rv32i_to_s1.py            RV32I → stage1 compiler
    ▼
  stage1 program: three-tape 32-bit BF
    │  stage1/s1_to_bf.py               stage1 → stage0 polyfill
    ▼
  standard Brainfuck
    │  stage0/bfr                       optimizing interpreter / JIT / AOT
    ▼
  execution
```

- **stage2** (`rvasm.py`, `rv32i_to_s1.py`) reads a flat RV32I image, splits it
  into basic blocks and compiles each instruction directly into stage1 code.
  The compiler records which assembly instruction produced each stage1 line, so
  later tools can map generated BF back to assembly.
- **stage1** is a three-tape 32-bit extension of Brainfuck with word operations
  and absolute-index operands. The absolute-index form lets the compiler put
  registers and temporaries at fixed addresses, so every operation becomes a
  static-offset access.
- **stage0** is standard 8-bit Brainfuck. `s1_to_bf.py` translates each stage1
  instruction into a fixed-size polyfill; `bfr` then executes the result with
  run-length folding, optimization, JIT/AOT compilation and heatmap support.

The detailed design is in [DESIGN.md](DESIGN.md), the 32-bit representation in
[REPRESENTATION.md](REPRESENTATION.md), and the polyfill layout in
[LOWERING.md](LOWERING.md).

## Directory layout

```
compiler.py                  end-to-end CLI: C → BF
asm_heatmap.py               assembly-instruction ↔ BF range mapping and HTML heat report
bf_explain.py                HTML report explaining generated BF (BF ↔ assembly ↔ stage1)
demo.c                       small C example

examples/                    md5.c, vm_stdio.h, linux_syscall.h, Linux syscall and HTTP/HTTPS examples
examples/linux_kernel/       minimal Linux 6.12 nommu kernel, busybox ash/uname, RV32 spike simulator

stage0/                      standard Brainfuck (8-bit cells, the only real execution layer)
  bfr/                       Rust implementation: optimizing interpreter, x86-64 JIT, AOT cache,
                             heatmaps, Linux syscall transport
  bfc.py                     .bfc encoder and Python decoder
  build.py                   builds build/bfr.exe (and bfr on Unix)
  lzma/                      7-Zip LZMA SDK decoder (LzmaDec.c, public domain)

stage1/                      three-tape 32-bit BF with word operations
  SPEC.md                    language specification (authoritative)
  ref_s1.py                  Python reference interpreter for the full specification
  s1_to_bf.py                stage1 → stage0 polyfill
  bfcore.py                  BF code buffer and absolute head tracking
  bytebf.py                  4×8-bit byte-lane macro library
  wordops.py                 32-bit runtime word operations
  runtimeops.py              runtime bitwise / shift / comparison operations

stage2/                      RV32I
  rvasm.py                   RV32I assembler + linker
  rv32i_to_s1.py             RV32I → stage1 compiler
  rv32i_sim.py               RV32I reference simulator
  linux_syscalls.py          Linux RV32 syscall lowering and BFSC2 service generation
  README_rvasm.md            assembler manual

tests/                       test suite, run with python tests/run_all.py
```

## Requirements

- Python 3 (standard library only)
- Rust toolchain (`cargo`) to build `stage0/bfr`
- RISC-V GCC. `compiler.py` looks in `build/tc/x/` for xPack 15.2.0 first, then
  `riscv-none-elf-gcc`, `riscv64-unknown-elf-gcc` or `riscv32-esp-elf-gcc` on
  `PATH`. The toolchain is only needed when compiling C or running the
  assembler comparison tests.

## Usage

`compiler.py` runs the whole chain: GCC produces assembly, `rvasm.py` builds a
flat image, `rv32i_to_s1.py` compiles it to stage1, and `s1_to_bf.py` lowers it
to Brainfuck. By default the Brainfuck text is compressed into `.bfc`; pass
`--no-compress` or name the output `.bf` to get plain text.

```powershell
# Compile and run
python compiler.py demo.c --entry main_ --run

# Pass guest argv through bfr (requires Linux syscall mode)
python compiler.py examples/linux_echo.c --entry main_ --linux-syscalls --run -- alpha "two words"

# Compressed output (default)
python compiler.py examples/md5.c -o build/md5.bfc

# Uncompressed .bf output
python compiler.py examples/md5.c -o build/md5.bf --no-compress

# Pipe input
'abc' | python compiler.py examples/md5.c --run
# 900150983cd24fb0d6963f7d28e17f72

# Configure stack/workspace RAM (default 256 bytes, minimum 64, multiple of 4)
python compiler.py demo.c --entry main_ --ram-bytes 4096 --run

# Assembly-level code heatmap: compile, run, write a self-contained HTML report
'abc' | python compiler.py examples/md5.c --asm-heatmap -o build/md5.bfc
# report: build/md5_heatmap/report.html

# Explain generated BF without running the program
python compiler.py examples/check_longlong.c --entry main_ --explain -o build/ll.bfc
# report: build/ll_explain.html
```

When `--linux-syscalls --run` is selected, place a second `--` after the
compiler options to pass guest arguments to `bfr`. The generated program path
is used as `argv[0]`, and the remaining values become `argv[1..]`.

`--keep` keeps intermediate files in `<source_stem>_build/` next to the source
(`prog.s`, `prog.bin`, `prog.sym.json`, `prog.s1`); this is what the
layer-by-layer verification below uses. Compiler progress and runtime
statistics go to stderr, so program output on stdout stays clean.
`--max-steps` limits BF steps (default 0, unlimited). `--ram-bytes` changes the
stack and workspace size; larger RAM increases generated BF size.

Without `--entry`, the compiler tries `_start`, `main`, `main_` in that order.
The entry symbol must be defined and lie in an aligned executable section;
otherwise compilation fails. `--arch rv32im` enables the M extension (default
`rv32i`); with `rv32i`, C multiply/divide calls libgcc helpers and fails at the
`-nostdlib` link step with an explicit undefined-symbol error.

### Building and running bfr

`--run` builds `build/bfr.exe` with `stage0/build.py` when it is missing or older
than its sources. To build manually:

```powershell
python stage0/build.py                             # -> build/bfr.exe (bfr on Unix)
python compiler.py examples/md5.c -o build/md5.bfc
'abc' | .\build\bfr.exe --quiet build/md5.bfc
```

`bfr` folds adjacent `+ - > <` into count operations while keeping step counts
equal to the original character count, so folded and `--no-fold` runs report the
same `steps` and produce the same heatmap data. By default it parses, optimizes
(loop classification, peephole passes, dataflow and pointer folding) and
executes. `--no-opt` skips optimizer passes; `--no-fold` disables folding and
optimizer passes; `--no-cache` disables `.bfr_cache` reads and writes.

Backends:

- `--interp` / `--backend interp`: optimizing interpreter (default).
- `--jit` / `--fast` / `--backend jit` counts dispatches in 256-operation
  windows and compiles hot windows to x86-64 code during execution.
- `--aot` / `--backend aot` compiles the program before execution. For large
  programs it selects regions and runs the remaining code in the interpreter.

Both native backends use the interpreter when `--max-steps` is nonzero.

The `.bfr_cache` file stores the optimized IR and optional native code with LZ4
block compression, keyed by the source content hash and fold/optimize flags.
A corrupt or mismatched cache is ignored and rebuilt. See
[stage0/bfr/README.md](stage0/bfr/README.md) for all options, the cache format,
heatmaps and the syscall transport.

### Compressed format `.bfc`

Plain Brainfuck output is large (tens of megabytes for real programs), so
`compiler.py` writes `.bfc` by default; `bfr` executes both formats. The file is
a 24-byte header followed by a raw 7-Zip LZMA1 stream (no `.7z` container). The
encoder uses Python's standard `lzma` module (`FORMAT_RAW` + `FILTER_LZMA1`,
preset 3, 1 MiB dictionary). The header records the dictionary size. The
decoder is the 7-Zip LZMA SDK `LzmaDec.c` in `stage0/lzma/`, built into `bfr`
by `stage0/bfr/build.rs`.

```powershell
python compiler.py examples/md5.c -o build/md5.bfc   # default: compressed
python compiler.py examples/md5.c --no-compress      # plain .bf
.\build\bfr.exe build\md5.bfc < input.txt
python stage0/bfc.py build/md5.bf --verify           # compress an existing .bf and verify
python stage0/bfc.py --info build/md5.bfc            # show sizes without decoding
python stage0/bfc.py --decompress build/md5.bfc      # restore build/md5.bf
```

`stage0/bfc.py --info` reads only the 24-byte `.bfc` header, so it reports the
declared decoded size without decompressing the payload. `--decompress` validates
the `.bfc` header and LZMA payload before writing the decoded BF text. Use `-o`
to choose a different output path.

Header layout (little-endian):

| Offset | Size | Field |
| --- | --- | --- |
| 0 | 3 | `BFC` |
| 3 | 1 | version `0x04` |
| 4 | 4 | reserved (0) |
| 8 | 8 | uncompressed BF byte count |
| 16 | 5 | LZMA properties (1 byte `(pb*5+lp)*9+lc` + 4-byte dictionary size) |
| 21 | 3 | reserved (0) |

Properties:

- Step counts do not depend on compression: `.bfc` and `.bf` produce identical
  `steps`, `dispatched_ops`, `program_commands`, tape range and output
  (`tests/test_bfc.py` checks each of these).
- Translation and compression overlap. The compiler sends chunks to one LZMA
  worker in order, with up to eight outstanding chunks. The buffer normally
  flushes at 1 MiB. A long pointer move can produce a larger chunk. The
  compiler collects compressed output in memory and writes it once.
- The decoder checks the declared length and requires the LZMA stream to reach
  its end marker; truncated or corrupt files are reported as corruption instead
  of being misdiagnosed as unmatched brackets.
- `--check` works on `.bfc` as well.

### Tape dump and statistics

`--dump-tape FILE` writes raw tape bytes in `[min_addr..max_addr]` at exit.
`--max-tape N` limits the tape span; `--allow-negative` allows negative
addresses. `--stats-json` prints machine-readable statistics on stderr.

### Heatmaps

`bfr --heatmap` enables code, memory and pointer heatmaps and writes
`<program_stem>_heatmap/{code.bmp,memory.bmp,pointer.bmp}` next to the program.
The three maps answer different questions:

- `--heatmap-code`: how many times each original BF character executes.
  Folded runs are expanded, so the result is identical to `--no-fold`.
- `--heatmap-mem`: how many times each tape address is accessed by `+ - . , [ ]`
  (pointer moves `>` `<` are not counted).
- `--heatmap-ptr`: where the data pointer is after each step. The sum of all
  counts equals the total step count.

Individual options:

```powershell
.\build\bfr.exe --heatmap build/md5.bfc
.\build\bfr.exe --heatmap-code build/code.bmp `
                   --heatmap-mem  build/mem.bmp  `
                   --heatmap-ptr  build/ptr.bmp  `
                   --heatmap-data build/heat.tsv big.bf
```

`--heatmap-data FILE` writes raw counts as TSV (`#code`, `#memory`, `#pointer`
sections). `--heatmap-width N` sets cells per row; the default is
`ceil(sqrt(cells))`, so images are roughly square and the last row is padded
with black. Images are 24-bit BMP files with a log-normalized warm color ramp
(black → purple → red → orange → near white).

Heatmap counting is independent of folding: folded and `--no-fold` runs produce
identical TSV and BMP output. Heatmap mode uses a separate tracing backend that
preserves the original instruction mapping; Clear/Linear/Even loops are
expanded in closed form, so enabling heatmaps adds little overhead even on large
programs. See [stage0/bfr/README.md](stage0/bfr/README.md) for details.

### Assembly-level code heatmap

`bfr`'s `code.bmp` is per-BF-character heat. `compiler.py --asm-heatmap` adds
the missing link between generated BF and assembly instructions by using the
determinism of the Python compile chain:

1. `stage2/rv32i_to_s1.py` records an owner label for each emitted stage1 line
   (`insn:0x...`, `guard:0x...`, `init`, `dispatch`, `mem:load`/`mem:store`,
   ...). Dynamic memory accesses are attributed to the shared `mem:load` or
   `mem:store` service.
2. `stage1/s1_to_bf.py` records the BF byte range `[start, end)` emitted for each
   stage1 instruction and merges adjacent ranges with the same owner.
3. `compiler.py` builds the region map (`region_map.tsv`).
4. `bfr --heatmap-region-map` / `--heatmap-region-data` aggregates execution
   counts per region after the run, without writing a huge per-character TSV.
5. `asm_heatmap.py` writes a self-contained `report.html` (no network or
   external resources).

```powershell
'abc' | python compiler.py examples/md5.c --asm-heatmap -o build/md5.bfc
# build/md5_heatmap/
#   report.html           interactive report: assembly heat table + BF heat thumbnail
#   asm_heatmap.json      machine-readable model (BF ranges, counts, statistics)
#   region_map.tsv        BF range → region map (input to bfr)
#   region_counts.tsv     aggregated execution count per region
#   program.s             assembly source
```

`--asm-heatmap-dir DIR` changes the output directory. The report lists
assembly instructions in address order with function, `.s` line number, heat
(attributed BF steps), share, generated BF characters and average executions per
character; it supports sorting by address or heat and searching. The right-hand
canvas draws the BF instructions in an automatic `ceil(sqrt(N))` grid, shows the
average region heat, and lets you hover or click an instruction to highlight its
BF range `#start–#end`. Compiler overhead regions (basic-block guards, outer
dispatch, shared dynamic memory services when present, syscall engine) are
listed separately so their share of total steps is visible.

The mapping is deterministic: recompiling the same source produces byte-identical
`region_map.tsv` and `region_counts.tsv`, the BF ranges cover all BF commands
without gaps, and region counts sum to the total BF steps.

`bfr` can use the region map directly:

```powershell
.\build\bfr.exe --quiet --heatmap-region-map build/md5_heatmap/region_map.tsv `
                   --heatmap-region-data build/md5_heatmap/region_counts.tsv `
                   build/md5.bfc
```

The map is a TSV file (`#` comments, lines `start<TAB>end<TAB>region`) whose
half-open ranges must cover `[0, n_cmd)` exactly. Output starts with
`#region<TAB>id<TAB>exec` and ends with `#total`.

### BF compilation explain

`compiler.py --explain` uses the same mapping but does not run the program or
invoke `bfr`. It writes a self-contained HTML report describing each part of the
generated BF:

```powershell
python compiler.py examples/md5.c --explain -o build/md5.bfc
# default output: build/md5_explain.html; override with --explain-out FILE
```

The report includes BF character counts, top-level sections (initialization,
outer dispatch loop, each basic block, shared dynamic read/write services when
present, Linux syscall engine) with BF ranges and share bars, and per-segment
details: BF preview, corresponding RV32I instructions and source lines,
stage1 opcode counts, stage1 source line range and excerpt. It also has search/filter
controls and a function distribution table.

### Layer-by-layer verification

```powershell
python compiler.py examples/md5.c --keep -o build/md5.bfc

# stage2: RV32I simulator
'abc' | python stage2/rv32i_sim.py examples/md5_build/prog.bin `
            --sym examples/md5_build/prog.sym.json --entry _start

# stage1: reference interpreter
'abc' | python stage1/ref_s1.py examples/md5_build/prog.s1
```

## Tests

```powershell
python tests/run_all.py
```

The suite runs every `tests/test_*.py` file. Tests that compile C need the
RISC-V GCC toolchain; tests for optional features are skipped when their
prerequisites are missing. The full MD5 Brainfuck execution test is skipped
unless `BFVMN_MD5_BF=1` is set:

```powershell
$env:BFVMN_MD5_BF = '1'
python tests/run_all.py
```

See [STATUS.md](STATUS.md) for the test breakdown and environment switches.

## Design documents

| Topic | English | 中文 |
| --- | --- | --- |
| Architecture, stage split, feasibility | [DESIGN.md](DESIGN.md) | [DESIGN.zh.md](DESIGN.zh.md) |
| 32-bit cell representation (4×8-bit byte lanes) | [REPRESENTATION.md](REPRESENTATION.md) | [REPRESENTATION.zh.md](REPRESENTATION.zh.md) |
| Polyfill layout, cost model, coverage | [LOWERING.md](LOWERING.md) | [LOWERING.zh.md](LOWERING.zh.md) |
| Implemented / unimplemented | [LIMITATIONS.md](LIMITATIONS.md) | [LIMITATIONS.zh.md](LIMITATIONS.zh.md) |
| Performance measurements | [FINDINGS.md](FINDINGS.md) | [FINDINGS.zh.md](FINDINGS.zh.md) |
| Test coverage and reproduction | [STATUS.md](STATUS.md) | [STATUS.zh.md](STATUS.zh.md) |
| Linux syscalls and BFSC2 protocol | [SYSCALLS.md](SYSCALLS.md) | [SYSCALLS.zh.md](SYSCALLS.zh.md) |
| stage1 language specification | [stage1/SPEC.md](stage1/SPEC.md) | [stage1/SPEC.zh.md](stage1/SPEC.zh.md) |
| Assembler manual | [stage2/README_rvasm.md](stage2/README_rvasm.md) | [stage2/README_rvasm.zh.md](stage2/README_rvasm.zh.md) |
| Examples | [examples/README.md](examples/README.md) | [examples/README.zh.md](examples/README.zh.md) |
| bfr runner | [stage0/bfr/README.md](stage0/bfr/README.md) | [stage0/bfr/README.zh.md](stage0/bfr/README.zh.md) |

## Current boundaries

Linux syscall mode, supported calls and the BF input/output protocol are described
in [SYSCALLS.md](SYSCALLS.md). The full implemented/unimplemented list is in
[LIMITATIONS.md](LIMITATIONS.md). The main points:

- `.data*`, `.sdata*`, `.bss*` and `.sbss*` sections are mapped as writable
  storage at their image addresses; BSS is zero-initialized. Code and read-only
  sections are readable.
- Stack and workspace default to 256 bytes and can be changed with `--ram-bytes`.
  The workspace starts at `0x10000` and moves after the image if it overlaps.
  Initial `sp` is 64 bytes below the top, 16-byte aligned.
- Static addresses are accessed directly. Runtime addresses use the shared
  memory service. `lb/lbu/lh/lhu/lw` and `sb/sh/sw` support little-endian,
  unaligned and cross-word access. Dynamic reads from unmapped bytes return zero
  and writes are
  ignored; read-only bytes are not writable. Statically provable invalid accesses
  fail at compile time. There is no `malloc`.
- Direct `RV32Compiler` use requires `sections=asm.symbol_json['sections']` and
  `base=asm.base` to preserve data and BSS mappings.
- The reduced I/O header [vm_stdio.h](examples/vm_stdio.h) implements `getc` and
  `putc` through `ecall`. `printf` supports literal text, `%%`, `%s` and `%c`.
  EOF and NUL both return zero.
- All eight RV32M multiply/divide instructions are implemented; enable them with
  `--arch rv32im`. See [LIMITATIONS.md](LIMITATIONS.md).

## Acknowledgements

Most of this project was written with AI agents. Thanks to DeepSeek v4.1 Flash
1214 and GPT 6.3 Astra.

Donations are welcome: USDT-BEP20 address
`0x8043457D5887a29c864F5628fE5b61dF0d000721`.
