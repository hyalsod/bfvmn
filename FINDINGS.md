# Performance measurements

[简体中文](FINDINGS.zh.md)

This document records measured numbers for the current build and explains what
they mean. All numbers come from `build/bfr.exe` in this repository with the
default optimizing interpreter and folded input unless stated otherwise.

## 1. MD5 (`examples/md5.bfc`, input `abc`)

`examples/md5.bfc` is a Linux-syscall-mode build of `examples/md5.c`, produced
with `python compiler.py examples/md5.c --linux-syscalls -o examples/md5.bfc`.
Reproduce the measurement with:

```powershell
printf 'abc' | .\build\bfr.exe --linux-syscalls examples/md5.bfc
```

| Metric | Value |
| --- | --- |
| `.bfc` file size | 113,339 bytes |
| BF commands after decoding | 53,060,220 |
| Folded ops after parsing | 1,165,449 |
| Optimized ops | 211,048 |
| Ops dispatched at runtime | 5,261,752 |
| BF steps | 8,144,836,292 |
| Output | `900150983cd24fb0d6963f7d28e17f72` (33 bytes with newline) |
| Run time | 0.022–0.024 s |
| Total without cache | 0.11–0.13 s (parse 0.049 s, optimize 0.040 s) |
| Total with cache | 0.027–0.028 s (cache load 0.0034 s) |
| `.bfr_cache` size | 535,648 bytes |
| Throughput (`steps / run_seconds`) | about 340–360 G steps/s |

The columns trace the same program through successive forms: the decoded text
has 53M BF commands; folding merges runs into 1.17M ops; optimization reduces
the executed IR to 211,048 ops; at runtime 5.26M optimized ops are dispatched
because some ops are revisited by loops. Step counts always use original BF
character weights, so they stay comparable across folding and optimization.

The `.bfr_cache` file stores the optimized IR and loop side tables with LZ4
block compression. Loading it skips parsing and optimization, which dominate
total startup time when the cache is absent. The cache is 536 KB for this
program; the compressed `.bfc` input is 113 KB.

## 2. Folding and optimization

- Folding merges adjacent `+ - > <` into count operations. Step counts always
  use original character counts, so folded and `--no-fold` runs report identical
  `steps` and produce identical heatmap data.
- Without folding, every BF command is dispatched individually: 53,060,220
  dispatches for the MD5 input above. With folding and optimization, 5,261,752
  ops are dispatched while executing 8.14 billion BF steps, i.e. about 1550
  steps per dispatch. This is why throughput in steps per second is high even
  though the number of dispatches is only reduced by a few times: each dispatch
  does a whole run of work.
- Optimization reduces the executed IR to 211,048 ops while preserving step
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
counts. The small compressed size (113 KB here) is what makes it practical to
store and distribute programs that expand to tens of megabytes of BF text.
