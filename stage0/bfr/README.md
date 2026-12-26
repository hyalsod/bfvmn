# bfr

[简体中文](README.zh.md)

`bfr` is the stage0 Brainfuck executor, implemented in Rust (2024 edition). It
reads plain `.bf` text or compressed `.bfc` files, folds and optimizes the
program, and executes it with an optimizing interpreter, an x86-64 JIT or an AOT
backend that uses LLVM-compiled loop kernels when clang is available. It also
provides heatmaps and the Linux RV32 syscall transport.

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
| `--debug` | print load/backend/AOT progress to stderr (also enabled by `BFR_DEBUG`) |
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
4. **Execute**: `interp.rs`, `jit.rs`, `llvm.rs` and `heat.rs` provide the
   interpreter, native code and tracing/heatmap backends; `cache.rs` handles
   `.bfr_cache`.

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
  dispatch. The dispatch loop has a separate specialization for unlimited runs
  (`--max-steps 0`) that removes step-limit checks from every operation.
- **JIT** (`--jit` / `--fast`): `jit.rs` compiles supported IR (`Add`, `Move`,
  `Out`, `In`, `Clear`, `Linear`, `IfClear`, `Set`, `JZ`, `JNZ`, `CacheJZ`,
  `CacheJNZ`, `Nop`) into position-independent x86-64 machine code. I/O and tape
  growth go through function pointers in `JitCtx`. Programs with unsupported ops
  (`Scan`, `Byte`, `Walk`) or excessive code size fall back to the interpreter
  (`jit_code_bytes=0` in statistics).
- **AOT** (`--aot`): uses the LLVM kernel backend in `llvm.rs` when a `clang`
  toolchain is available. Clang lookup tries `BFR_CLANG`, `CLANG`, `clang` on
  `PATH`, the Windows NDK under `%LOCALAPPDATA%/Android/Sdk/ndk`, and standard
  LLVM install directories. `llvm.rs` groups `CACHE_JZ`/`CACHE_JNZ` loops by
  shape (identical relative body operations and weights), emits one function per
  supported shape, compiles the module at `-O2` to an object file, and extracts
  the relocation-free `.text` code together with its symbol offsets. The result
  is stored in `.bfr_cache` with the optimized IR. At runtime the interpreter
  handles the loop-cache probe and hits; on a miss for a supported shape it calls
  the native kernel to execute the remaining loop iterations on the tape, then
  stores the result in the loop cache. If clang is unavailable, compilation
  fails, or no shape is supported, `--aot` falls back to the x86 JIT emitter and
  then to the interpreter. `--debug` (or `BFR_DEBUG`) prints cache hits/misses,
  clang discovery, shape analysis, compilation timing, and kernel call counts.
- **Cache** (`cache.rs`): magic `BFRCACHE`, version 6, 72-byte header holding
  version, flags, a 128-bit content hash plus the 64-bit file length (192 bits
  total), and uncompressed/compressed lengths of IR and native code. Both IR and
  native code are stored with LZ4 block compression; a native payload starts
  with a kind byte (`0` = x86 JIT code, `2` = LLVM loop kernels). Candidate
  paths are: next to the source, the current directory, and on Windows
  `%USERPROFILE%\AppData\LocalLowfr\cache\<hash[0]>.bfr_cache`. A mismatched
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

## LLVM backend

LLVM is an optional runtime toolchain for `--aot`, not a build dependency:
`cargo build` never invokes LLVM. When `--aot` runs without a cached native
blob, `llvm.rs` looks for clang, lowers the supported cache-loop shapes to
textual LLVM IR, and compiles them with `clang -O2` to an object file. The
`.text` section is extracted only if it has no relocations, and the kernel code
is cached in `.bfr_cache`. If clang is missing, compilation fails, or the
program has no supported cache-loop shapes, `--aot` falls back to the built-in
x86-64 emitter in `jit.rs` and then to the interpreter. Heatmaps never use these
native paths: `--heatmap*` runs the tracing backend in `heat.rs`, which
preserves the exact mapping from original BF instructions to counts.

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
| `src/llvm.rs` | LLVM loop-kernel AOT backend: shape analysis, IR emission, clang invocation, object extraction |
| `src/cache.rs` | `.bfr_cache` serialization and validation |
| `src/heat.rs` | heatmap statistics, tracing execution, BMP/TSV output |
| `src/syscall.rs` | Linux syscall interface |
| `src/syscall_impl.rs` | BFSC1/BFSC2 transport and host syscall implementation |
| `src/tape.rs` | growable bidirectional tape |
| `src/io.rs` | input/output buffers |
| `src/stats.rs` | run statistics and human/JSON output |
