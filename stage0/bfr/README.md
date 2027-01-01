[简体中文](README.zh.md)

# bfr

`bfr` is the stage0 Brainfuck executor, implemented in Rust (2024 edition). It
reads plain `.bf` text or compressed `.bfc` files, folds and optimizes the
program, and executes it with the optimizing interpreter, the word backend,
the x86-64 JIT or AOT. It also provides heatmaps and the Linux RV32 syscall transport.

## Build and run

From the repository root, `python stage0/build.py` builds the release runner
and passes its Python executable to Cargo as `BFR_PYTHON`. A direct Cargo
build defaults to `python` on Windows and `python3` elsewhere. The build
generates the word patterns from the stage1 sources. If the executable is
missing, Cargo warns and `--word` falls back to the interpreter. A failed
generator stops the build. Running the binary requires no Python installation.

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

`bfr [options] program.(bf|bfc) [input-file] [-- guest-argument ...]`

| Option | Meaning |
| --- | --- |
| `--interp` | optimizing interpreter |
| `--word` | recognize complete stage1 word operations in folded BF |
| `--jit`, `--fast` | x86-64 JIT backend |
| `--aot` | AOT backend (build or load native code from cache) |
| `--backend auto\|interp\|word\|jit\|aot` | select a backend (default `auto`, optimizing interpreter) |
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
| `--` | end `bfr` options; with `--linux-syscalls`, following values become guest `argv[1..]` |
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

- **Lexical**: the parser folds repeated commands. The store scan merges
  adjacent moves and combines additions at the same offset, retaining their
  original step weights.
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

The optimizer propagates known values while compacting the folded stream in
place. For example, `[>][-]` exits the scan on a zero cell, so the second loop
costs only its opening bracket. The optimizer repairs bracket links during
compaction and again when emitting IR. Loop classification tracks pointer
displacement on a stack as brackets close. A nested loop that can move the
pointer also makes its enclosing loop's displacement unknown.

The byte-loop classifier groups candidates by operation and scratch layout.
It checks relative jumps and body weights before reusing a pair of iteration
costs and the fallback code. Conditional clears recognize both `[[-]>[-]<]`
and `[>[-]<[-]]`. A zero source skips the second cell in either order.

The loop cache shares results across sites with matching operations, body
weights and input cells. Each site pays its own entry cost, including any
pointer moves folded into the opening bracket. The cached cost covers the
body and closing bracket across all iterations.

## Word execution

Use `--word` or `--backend word` for programs such as the
[Spike simulator](../../examples/linux_kernel/docs/SPIKE.md). The runner
matches the folded BF commands before ordinary optimization. It checks moves,
byte operations and loop boundaries against the generated patterns. No
compiler metadata is needed. This path skips all `.bfr_cache` reads and writes,
including on fallback, so each process pays the cost of matching.

Each 64-byte slot holds one observable little-endian word at offsets 0–3.
The plan can replace a recognized index walk with an array access, checking
the target against the BF tape limit. It can also execute individual byte
operations on those four lanes. The x86-64 emitter handles static operations
and loops. Rust handles I/O, dynamic indexing and remaining operations, or
the entire plan when native code is unavailable.

If any command cannot be accounted for, the entire program runs in the
interpreter from the start. Examples include observing private scratch and
closing a loop on a different address. The interpreter also handles 32-bit
hosts, `--no-opt`, `--no-fold`, `--allow-negative`, `--dump-tape`, a nonzero
`--max-steps` or a `--max-tape` value not divisible by 64. Heatmaps select
the trace backend first. `auto` keeps the optimizing interpreter.

The `backend` line identifies the selected engine. With `word`, the
`word code` line gives the size of the x86-64 code generated for the plan.
JSON keeps the shared `jit_code_bytes` field, which is zero for a Rust-only
plan. Both rates use execution time alone. For example, 1,250,000 word
operations and an estimated 1,500,000,000 BF steps in half a second give

```text
[bfr] word speed: 2.50 M word ops/s
[bfr] speed     : 3.00 G steps/s (estimated BF)
```

In `--stats-json`, `dispatched_ops` counts executed plan operations and
`word_ops_per_second` reports their rate. The runner estimates BF work
from each operation's execution count and original command weights. For
indexed transfers it also uses the distance and byte values moved.
Loops inside fused operations can make `estimated_bf_steps` and
`estimated_bf_steps_per_second` differ substantially from direct BF counts.
Runs shorter than 100 µs show `n/a` for both rates (`-1` in JSON). Raw BF metrics
`steps`, `steps_per_second`, `min_addr`, `max_addr`, `tape_span` and
`tape_capacity` are `null`. Use `--interp` for BF step counts.

## Backends and cache

- **Interpreter** (default): dispatches optimized IR directly. Hot paths use raw
  pointers and closed-form loop fast paths; loop result caching reduces repeated
  dispatch.
- **JIT** (`--jit` / `--fast`) compiles hot regions to position-independent x86-64
  machine code. The interpreter counts dispatched IR operations in aligned
  windows of 1,024 instructions, including entries through branches into the
  middle of a window. A window initially needs 65,536 dispatches to trigger
  compilation. Every 16 MiB of resident machine code multiplies the threshold
  by four, reserving room for frequently executed code reached later in large
  programs. The JIT caps the combined machine code at 96 MiB.

  Within a native region, adjacent additions, clears, conditional clears,
  odd-step linear transfers and byte loops can share a bounds check and a
  single update for fixed step weights. The sequence can end with a pointer
  move and a branch. The emitter tracks known byte values until the sequence
  ends. For example, if a comparison starts with a known source and result,
  only the operand needs to be read. Byte loops require two zero scratch
  cells. An entry guard checks them when earlier writes cannot prove this.

  [Local byte data flow](src/jit/values.rs) can keep intermediate results
  in six scratch registers for runs of 10 to 256 cell operations. In
  `[->+>+<<]>>[-<<+>>]`, for example, an initially empty temporary carries
  the same byte as the source. Both transfers contribute their costs even
  when the source needs no write back. Arithmetic wraps at eight bits.
  The emitter can sum groups of four or eight adjacent initial values with
  SSE2 when only their clearing costs remain. If a conditional access could
  extend the guaranteed address range or the plan runs out of registers,
  the ordinary cell emitter handles the run.

  SSE2 handles groups of four or eight adjacent clears, four conditional
  clears with a common target, and four copies with disjoint source and
  destination words and zeroed destinations and temporaries. The original
  byte values determine the dynamic step count. Short counter loops can
  compute their effect directly. For example, `[->[-]+<]` consumes the
  counter and sets its neighbor to one only if the counter was nonzero.
  A short cached loop that clears its test cell first and cannot refill
  it can execute as a single conditional if every address in the cached
  range is covered by the body on entry. Skipping the loop touches only
  the test cell.
  If a guard fails or execution enters a fused sequence midway, the
  interpreter executes one instruction and checks for native code again.

  The optimizer recognizes marker rewinds such as `[-<<]` and walks with
  nested transfers. A nonzero stride moves the footprint in one direction,
  so only the advancing boundary needs checking after the first iteration.
  Independent transfers can carry the control byte, up to two other bytes
  and a four-byte word in registers when the next iteration reads the same
  cells. After the initial decrement, the control transfer can appear
  anywhere if no other effect touches either endpoint. The native emitter
  moves an arrival marker ahead of independent transfers in a private copy
  of the loop body. This exposes consecutive payload bytes while preserving
  the original instruction order for interpreter retries.
  On exit or retry the emitter writes pending values to the tape and
  charges completed iterations. A retry resumes at the current cell. The
  opening bracket and dispatch count once per walk. Regions inline nonzero
  stride scans starting at the pointer, such as `[>>>>>>]`. Other scans,
  even-step linear loops and walks with transfer weights above `i32::MAX`
  use Rust helpers.

  For fixed-stride rows, the first byte of each row can serve as a marker.
  For example, `[>>[-]>[-]>>>]<<<<<<[<<<<<<]` clears two columns per
  six-byte row. If the preceding marker is zero, the emitter can return
  straight to it and count the rewind without scanning the rows again.
  The [row helpers](src/jit/rows.rs) also recognize row growth and removal,
  comparison, addition, carry propagation and binary multiplication over
  2 to 32 rows. They check the required markers, operands and tape bounds
  before writing. A failed check leaves the original loop to run.

  A jump or fall-through to another native entry keeps the tape pointer,
  counters and address range in registers. The runtime resolves region-relative
  offsets into a table of entry addresses when it installs each region. On
  x86-64 the table uses eight bytes per IR instruction plus one exit slot.

  The JIT loads cached regions at startup and saves newly compiled regions on
  exit. It ignores AOT images. With a nonzero `--max-steps`,
  JIT and AOT use the interpreter to enforce the limit, including on
  cache hits. Use `--stats-json` to inspect `jit_chunks` and `jit_code_bytes`.
- **AOT** (`--aot`): ahead-of-time compilation reusing JIT code generation.
  When the estimated image fits 32 MiB, AOT compiles the whole program.
  Programs with at least 1,024 optimized operations or recognized row loops
  use one indexed region for fusion and interpreter retries. Other small
  programs use a single entry point.

  For larger estimates the [static selector](src/jit/aot.rs) ranks aligned
  windows of 2,048 operations across the entire program. It considers
  the longest back edge with an endpoint in the window, the number of such
  endpoints, loop depth at entry and the count of classified walks, scans,
  byte loops and linear transfers, in that order. Both ends of a large loop
  compete for space even if its body spans many windows. Only emitted bytes,
  including the entry index, count against the 48 MiB region budget.
  If a window does not fit, a smaller one can still use the space. All
  compilation finishes before execution. Missing entries use the interpreter.
  BFR stores the native image with the optimized IR in `.bfr_cache`.
  Later runs load it directly. Region jumps and helper calls use process-local addresses from
  the execution context, so the image can be reused across processes. The stored
  image carries a region table (`start`, `end`, code offset) plus a
  whole-program flag; no separate compile/run-image step is needed.
- **Cache** (`cache.rs`): magic `BFRCACHE`, version 11, 72-byte header holding
  version, flags, a 128-bit content hash plus the 64-bit file length (192 bits
  total), and uncompressed/compressed lengths of IR and native code. Both IR and
  native code are stored with LZ4 block compression. Candidate paths are: next
  to the source, the current directory, and on Windows
  `%USERPROFILE%\AppData\LocalLow\bfr\cache\<hash[0]>.bfr_cache`. A cache
  miss triggers parsing and optimization.

The cache key includes the program content hash and folding and optimization
flags. The embedded `BFRN` version 13 image records the calling convention
and the backend. A version, ABI or backend mismatch allows IR reuse and
requires fresh native code. Each indexed region ends with 32-bit offsets
for valid entries in instruction order, followed by one bit per IR position.
An unset bit marks a fused interior. The loader checks the bitmap and
offsets before publishing any entry in a region. If the check fails,
the region stays uninstalled. `jit_chunks` and `jit_entries` both
report installed regions for indexed images. Dynamic native coverage requires
counting the dispatches completed between entry and return.

## Measuring native execution

After building with `python stage0/build.py`, run the
[benchmark](../../tests/bench_bfr.py) from the repository root with a local
BF file that runs long enough to trigger JIT compilation.

```sh
python tests/bench_bfr.py path/to/mandelbrot.bf --repeat 11
```

The script supplies EOF and disables the cache. It checks output, BF steps,
address range and the final tape against the interpreter before timing.
Each sample starts a fresh process. The medians distinguish execution time
(`run`), the runner's wall time (`wall`) and elapsed time including process
launch and output collection (`process`).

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
- With heatmaps disabled, the runner allocates no heatmap arrays.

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

When a host file descriptor is marked `O_NONBLOCK` with `fcntl(F_SETFL)`,
`read()` returns `-EAGAIN` instead of blocking while a pipe or the console has
no data ready. Console input is read as key events so each keypress is
delivered immediately, while line editing and echo remain the guest tty's
responsibility.

When the program was compiled with `--linux-syscalls`, `bfr` can construct the
initial `argc`/`argv` values for a direct `main_` entry. Put `--` after the
program path to stop parsing runner options. The remaining values are passed
as guest arguments, while the program path is used as `argv[0]`.

```sh
./target/release/bfr --linux-syscalls build/args.bfc -- alpha 'two words'
```

The startup area accepts at most 61 total arguments and 4096 bytes of argument
strings, including their terminating NUL bytes. The same values are available
through the conventional initial stack when the guest provides its own
`_start` entry.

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
| [`word_patterns.py`](word_patterns.py) | build-time patterns from the stage1 lowering macros |
| [`src/word.rs`](src/word.rs), [`src/word/native.rs`](src/word/native.rs) | plan recognition, execution and x86-64 emission |
| [`src/jit.rs`](src/jit.rs) | x86-64 JIT/AOT code generation and execution |
| [`src/jit/aot.rs`](src/jit/aot.rs), [`src/jit/values.rs`](src/jit/values.rs) | static region selection and local byte data flow |
| [`src/jit/`](src/jit/) | counter loop folding, SSE2 operations and register allocation for walks |
| `src/cache.rs` | `.bfr_cache` serialization and validation |
| `src/heat.rs` | heatmap statistics, tracing execution, BMP/TSV output |
| `src/syscall.rs` | Linux syscall interface |
| `src/syscall_impl.rs` | BFSC1/BFSC2 transport and host syscall implementation |
| `src/tape.rs` | growable bidirectional tape |
| `src/io.rs` | input/output buffers |
| `src/stats.rs` | run statistics and human/JSON output |
