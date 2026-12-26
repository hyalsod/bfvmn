# bfr

[简体中文](README.zh.md)

`bfr` is the stage0 Brainfuck executor, implemented in Rust (2024 edition). It
reads plain `.bf` text or compressed `.bfc` files, folds and optimizes the
program, and executes it with an optimizing interpreter, an x86-64 JIT or an AOT
cache backend. It also provides heatmaps and the Linux RV32 syscall transport.

## Build and run

```sh
cd stage0/bfr
cargo build --release
printf 'abc' | ./target/release/bfr ../../build/md5.bf
```

`md5.bf` prints `900150983cd24fb0d6963f7d28e17f72`. The first run writes
`<program>.bfr_cache` next to the program; later runs load the optimized IR from
the cache. `--no-cache` disables both reading and writing; JIT/AOT also stores
native code in the cache when enabled.

## Command line

`bfr [options] program.(bf|bfc) [input-file]`

| Option | Meaning |
| --- | --- |
| `--interp` | optimizing interpreter |
| `--jit`, `--fast` | x86-64 JIT backend |
| `--aot` | AOT backend (build or load native code from cache) |
| `--backend auto\|interp\|jit\|aot` | select backend; default `auto` (optimizing interpreter) |
| `--no-fold` | disable run-length folding (also disables optimizer passes) |
| `--no-opt`, `--no-optimize` | skip optimizer passes |
| `--no-cache` | do not read or write `.bfr_cache` |
| `--max-steps N` | abort with exit code 3 after N steps (0 = unlimited) |
| `--max-tape N` | tape span limit in bytes (default 67108864, 0 = unlimited) |
| `--allow-negative` | allow the data pointer below address 0 |
| `-i, --input FILE` | read `,` input from FILE |
| `-o, --output FILE` | write program output to FILE |
| `--dump-tape FILE` | write tape `[min..max]` as raw bytes at exit |
| `--linux-syscalls` | enable Linux RV32 syscall transport (BFSC1/BFSC2) |
| `--trace-syscalls` | trace syscall requests/replies on stderr (requires `--linux-syscalls`) |
| `--heatmap` | enable code + memory + pointer heatmaps |
| `--heatmap-code FILE` | code execution-count BMP |
| `--heatmap-mem FILE` | memory access-count BMP |
| `--heatmap-ptr FILE` | pointer-position BMP |
| `--heatmap-width N` | cells per heatmap row |
| `--heatmap-data FILE` | raw counts TSV |
| `--heatmap-region-map FILE` | BF range → region map TSV |
| `--heatmap-region-data FILE` | per-region counts TSV (with `--heatmap-region-map`) |
| `--stats-json` | print statistics as JSON on stderr |
| `--quiet` | suppress human-readable statistics |
| `--check` | parse and validate only |

Exit codes: `0` normal (or guest exit status), `1` runtime/IO/tape error,
`2` parse or corruption error, `3` `--max-steps` exceeded (or tape error with
`--allow-negative`).

## Pipeline

1. **Load** (`loader.rs`): `.bf` is read in 1 MiB chunks. `.bfc` is detected by
   the `BFC\x04` header and decoded with the 7-Zip LZMA SDK decoder in
   `stage0/lzma/` (compiled by `build.rs`). Decoded 1 MiB chunks are fed to the
   parser; the declared length and the LZMA end marker are verified. A corrupt
   or truncated file is reported as corruption rather than a bracket error.
2. **Parse/fold** (`parse.rs`): streaming parse, merges runs of `+/-` and `>/<`,
   builds bracket matches. Supports arbitrarily large files without keeping the
   source text in memory.
3. **Optimize** (`optimizer.rs`): produces optimized IR and loop side tables
   (`--no-opt` skips this). The optimized program keeps original command weights
   so step counts stay identical to the folded program.
4. **Execute**: `interp.rs`, `jit.rs` and `heat.rs` provide the interpreter,
   native code and tracing/heatmap backends; `cache.rs` handles `.bfr_cache`.

## Optimizations

- **Lexical**: run-length folding, merging/cancelling adjacent same-direction
  `+/-` and `>/<`, weight transfer.
- **Peephole / dead code**: dead-store elimination inside straight-line blocks
  (an addition overwritten before any read), no-op removal, constant
  propagation; loops known to be zero are skipped, `[` on a known nonzero cell
  is removed.
- **Dataflow / loops**: loops are classified as Clear, Linear/Even (closed-form
  iteration count and target delta), IfClear, Scan, Byte, Walk or generic Cache.
  Identical loop shapes share results, and loop caches record input/output/step
  counts for later hits.
- **Pointer and memory**: offset folding (`ptr` moves only when needed),
  relative offset access, geometric tape growth, `--max-tape` / negative address
  checks.
- **Step counting**: optimized ops keep original command weights; reported steps
  match the original folded operations.

The folding is what makes large programs practical: the generated BF is much
larger than the stage1 source, and a single folded operation can cover a whole
run of `+ - > <` characters. Step counts remain comparable because folding does
not change the weight of each character.

## Backends and cache

- **Interpreter** (default): dispatches optimized IR directly. Hot paths use raw
  pointers and closed-form loop fast paths; loop result caching reduces repeated
  dispatch.
- **JIT** (`--jit` / `--fast`): `jit.rs` compiles supported IR (`Add`, `Move`,
  `Out`, `In`, `Clear`, `Linear` including even steps, `IfClear`, `Set`, `JZ`,
  `JNZ`, `CacheJZ`, `CacheJNZ`, `Nop`) into position-independent x86-64 machine
  code. Common fast paths are emitted inline, including closed-form `Byte` and
  loop-cache lookups (`CacheJZ`/`CacheJNZ`); `Scan`, `Walk`, even-step `Linear`
  and rare fallbacks call Rust helpers through `JitCtx`. Tape growth checks are
  compact bounds tests with out-of-line cold stubs, min/max tracking uses
  conditional moves, and short jumps are relaxed to rel8, which keeps per-op
  code small. JIT performs runtime hot-region compilation: execution starts in
  the interpreter with no native code. Candidate regions are derived from the
  IR (explicit backward-branch loops up to 2048 ops, cache loops and short
  nearby glue within a 48 MB budget); the interpreter counts entries at each
  candidate region start pc, and once a candidate has been entered 512 times
  it is compiled on the spot into executable memory and later entries run
  natively.
  Previously compiled hot-region images are loaded from `.bfr_cache` and start
  as native regions; newly compiled regions are appended and the updated image
  is written back to the cache. Whole-program AOT images are ignored by the
  JIT. Statistics report the regions actually used during the run. Without
  `--quiet`, optimization passes, cache lookup, hot-region compilation
  triggers and native run entry are reported on stderr.
- **AOT** (`--aot`): ahead-of-time compilation reusing JIT code generation.
  Before execution it compiles either the whole program as one function when
  the estimated image fits 32 MB, or static hot regions (explicit backward
  loops, cache loops and nearby glue within a 48 MB budget) that the
  interpreter enters at any pc inside a region. The native image is stored
  with the optimized IR in `.bfr_cache`; later runs load and execute it
  directly without compiling. Native code uses only relative jumps and indirect
  calls through the context, so it can be reused across processes. The stored
  image carries a region table (`start`, `end`, code offset) plus a
  whole-program flag; no separate compile/run-image step is needed.
- **Cache** (`cache.rs`): magic `BFRCACHE`, version 8, 72-byte header holding
  version, flags, a 128-bit content hash plus the 64-bit file length (192 bits
  total), and uncompressed/compressed lengths of IR and native code. Both IR and
  native code are stored with LZ4 block compression. Candidate paths are: next
  to the source, the current directory, and on Windows
  `%USERPROFILE%\AppData\LocalLow\bfr\cache\<hash[0]>.bfr_cache`. A mismatched
  or corrupt cache is ignored and rebuilt.

The cache is keyed by the source content hash and the fold/optimize flags, so
changing either the program or the flags causes a rebuild instead of loading a
stale result.

## Heatmaps

Heatmap mode (`--heatmap*`) does not run optimizer passes that change the
instruction mapping and does not use JIT/AOT fast paths. `heat.rs` interprets
folded raw operations directly:

- `code`: expands each folded operation to per-BF-character execution counts.
- `mem`: counts accesses to each cell address from `+ - . , [ ]` (pointer moves
  are not counted).
- `ptr`: counts the pointer address after each step; folded moves use a
  difference array for range addition, so long moves stay O(1).
- Clear/Linear/Even loops are expanded in closed form; other loops run op by op,
  so results match `--no-fold` byte for byte.
- Outputs are 24-bit bottom-up BMP files (log-normalized warm color ramp), raw
  count TSV (`#code`, `#memory`, `#pointer` sections) and region aggregation TSV.
- Width defaults to `ceil(sqrt(cells))`; the last row is padded with black.
- Region map: TSV lines `start<TAB>end<TAB>region` (`#` comments), half-open
  ranges covering `[0, n_cmd)` exactly. Output starts with
  `#region<TAB>id<TAB>exec` and ends with `#total`.
- When no heatmap is enabled, no statistics arrays are allocated and no branch
  is added to hot loops.

## Linux syscalls

`--linux-syscalls` enables the stdio transport. BF output containing `0x1e`
starts a BFSC2 frame (`BFSC2 nr a0..a5 : blob[:blob]*`) or BFSC1 frame
(`BFSC1 nr a0 a2 a3 : payload`), terminated by `\n`. Replies are 8 hex digits,
with `:hexdata` appended for successful BFSC2 calls that return data. The
compiler emits BFSC2; the runner also accepts BFSC1 for manual protocol
debugging and existing tests.

`syscall.rs` / `syscall_impl.rs` implement identity, time, random,
file/directory, pipe/dup/fcntl, stat/getdents64, exit and socket calls
(socketpair, TCP/UDP, send/recv/msg, options, shutdown). `--trace-syscalls`
prints `[bfr:syscall]` lines on stderr even with `--quiet`. JIT/AOT call the
same engine through context helpers. See [../../SYSCALLS.md](../../SYSCALLS.md)
for the supported call list and protocol details.

## About LLVM

LLVM is not a default dependency. The build environment is not guaranteed to
have LLVM/clang/llc, and heatmaps require preserving the exact mapping from
original BF instructions to machine code; LLVM optimization merges or removes
instructions, which would require extra debug-location and instrumentation work
and could break heatmap consistency. The project uses its own lightweight
x86-64 code generator, which produces position-independent cacheable native
code while the tracing backend remains the exact path for heatmaps.

## Source layout

| File | Purpose |
| --- | --- |
| `src/main.rs` | CLI flow, cache/backend dispatch, statistics output |
| `src/cli.rs` | option parsing and validation |
| `src/loader.rs` | `.bf`/`.bfc` loading and file hash |
| `src/parse.rs` | streaming parse, folding, bracket matching |
| `src/op.rs` | raw/optimized IR and loop side-table definitions |
| `src/optimizer.rs` | optimization passes, loop classification, IR emission |
| `src/interp.rs` | optimizing interpreter and loop result cache |
| `src/jit.rs` | x86-64 JIT/AOT code generation and execution |
| `src/cache.rs` | `.bfr_cache` serialization and validation |
| `src/heat.rs` | heatmap statistics, tracing execution, BMP/TSV output |
| `src/syscall.rs` | Linux syscall interface |
| `src/syscall_impl.rs` | BFSC1/BFSC2 transport and host syscall implementation |
| `src/tape.rs` | growable bidirectional tape |
| `src/io.rs` | input/output buffers |
| `src/stats.rs` | run statistics and human/JSON output |
