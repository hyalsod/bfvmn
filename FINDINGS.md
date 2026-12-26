# Performance measurements

[简体中文](FINDINGS.zh.md)

This document records measured numbers for the current build and explains what
they mean. All numbers come from `build/bfr.exe` in this repository with the
default optimizing interpreter and folded input unless stated otherwise.

## 1. MD5 (`examples/md5.bfc`, input `abc`)

`examples/md5.bfc` is a Linux-syscall-mode build of `examples/md5.c`. Reproduce
with:

```powershell
printf 'abc' | .\build\bfr.exe --linux-syscalls examples/md5.bfc
```

| Metric | Value |
| --- | --- |
| `.bfc` file size | 322,959 bytes |
| BF commands after decoding | 143,244,062 |
| Folded ops after parsing | 30,289,155 |
| Optimized ops | 7,018,445 |
| Ops dispatched at runtime | 58,125,989 |
| BF steps | 82,453,992,498 |
| Output | `900150983cd24fb0d6963f7d28e17f72` (33 bytes with newline) |
| Run time, interpreter | 0.22–0.24 s |
| Run time, `--aot` with LLVM kernels | 0.20–0.25 s |
| Total without cache, interpreter | 1.45 s (parse 0.38 s, optimize 0.81 s) |
| Total without cache, `--aot` | 2.12 s (adds about 0.7 s for LLVM kernel compilation) |
| Total with cache, interpreter | 0.28–0.29 s (cache load 0.056 s) |
| Total with cache, `--aot` | 0.26–0.30 s (cache load 0.054 s) |
| `.bfr_cache` size | 11,267,876 bytes (includes 28,823 bytes of LLVM kernel code) |
| Throughput (`steps / run_seconds`) | about 370–400 G steps/s |

The columns trace the same program through successive forms: the decoded text
has 143M BF commands; folding merges runs into 30M ops; optimization reduces
the executed IR to 7M ops; at runtime 58M optimized ops are dispatched because
some ops are revisited by loops. Step counts always use original BF character
weights, so they stay comparable across folding and optimization.

The `.bfr_cache` file stores the optimized IR, loop side tables and the native
kernel blob with LZ4 block compression. Loading it skips parsing and
optimization, which dominate total startup time when the cache is absent. The
first `--aot` run also invokes `clang` once to compile 68 supported cache-loop
shapes (28,823 bytes of machine code) and takes about 2.5 s including the cache
write; later runs load the blob and use it directly. The cache is 11.3 MB for
this program; the compressed `.bfc` input is 323 KB.

In `--aot` mode the interpreter still probes the loop cache and handles hits;
native kernels run the loop iterations on cache misses, so the reported
`dispatched_ops` count remains the same 58,125,989 optimized operations.

## 2. Folding and optimization

- Folding merges adjacent `+ - > <` into count operations. Step counts always
  use original character counts, so folded and `--no-fold` runs report identical
  `steps` and produce identical heatmap data.
- Without folding, every BF command is dispatched individually: 143,244,062
  dispatches for the MD5 input above. With folding and optimization, 58,125,989
  ops are dispatched while executing 82.45 billion BF steps, i.e. about 1418
  steps per dispatch. This is why throughput in steps per second is high even
  though the number of dispatches is only reduced by a few times: each dispatch
  does a whole run of work.
- Optimization reduces the executed IR to 7,018,445 ops while preserving step
  counts and output. Loop classification (Clear, Linear/Even, IfClear, Scan,
  Byte, Walk, Cache) lets hot loops execute in closed form or reuse cached
  results.

## 3. Representation and code size

The 32-bit byte-lane representation was chosen over bit-slicing because code
size would otherwise be unmanageable. In the design comparison, a bit-sliced
32-bit add with a constant was about 256,000 BF characters / 207,000 steps,
while the current byte-lane `w_add_const` for a 32-bit constant generates a few
thousand BF characters (for example 3,631 characters for `0x12345678`). The
byte-lane version is roughly two orders of magnitude smaller.

Even so, each stage1 instruction expands into tens to hundreds of BF
characters, so generated BF is roughly two orders of magnitude larger than the
stage1 source. This amplification is why `bfr`'s runtime folding is required,
not optional. See [REPRESENTATION.md](REPRESENTATION.md) and
[LOWERING.md](LOWERING.md) for the layout and cost model.

`.bfc` compression uses LZMA1 (preset 3, 1 MiB dictionary) on the raw BF text.
Compression is streaming and does not change execution semantics or step
counts. The small compressed size (323 KB here) is what makes it practical to
store and distribute programs that expand to tens of megabytes of BF text.
