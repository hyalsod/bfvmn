# Performance measurements

[简体中文](FINDINGS.zh.md)

This document records measured numbers for the current build and explains what
they mean. All numbers come from `build/bfr.exe` in this repository with the
default optimizing interpreter and folded input unless stated otherwise.

## 1. MD5 (`build/md5.bfc`, input `abc`)

Build [the MD5 example](examples/md5.c) in Linux syscall mode with xPack
RISC-V GCC 15.2.0. The Python command sends exactly three bytes. Repeat
that command without `--no-cache` to populate the IR cache and measure hits.

```powershell
python compiler.py examples/md5.c --linux-syscalls -o build/md5.bfc
python -c "import subprocess; subprocess.run(['build/bfr.exe', '--linux-syscalls', '--no-cache', '--quiet', '--stats-json', 'build/md5.bfc'], input=b'abc', check=True)"
```

Times are medians of seven runs per configuration on Windows x86-64 with a
release build. Totals use `wall_seconds` and exclude compilation from C.
The cached series starts after an initial run created the cache.

| Metric | Value |
| --- | --- |
| `.bfc` file size | 70,566 bytes |
| BF commands after decoding | 35,794,739 |
| Folded ops after parsing | 390,357 |
| Optimized ops | 64,436 |
| Ops dispatched at runtime | 1,744,061 |
| BF steps | 5,735,249,213 |
| Output | `900150983cd24fb0d6963f7d28e17f72` (33 bytes with newline) |
| Execution without cache | 0.0079 s |
| Total without cache | 0.0394 s (parse 0.0252 s, optimize 0.0050 s) |
| Total with cache | 0.0094 s (cache load 0.0009 s) |
| IR-only `.bfr_cache` size | 200,733 bytes |

Folding merges repeated commands. A loop can execute many times, so the
number of dispatches depends on the input. With folding and `--no-opt`, the
interpreter dispatched 100,503,744 operations. With optimization it averaged
about 3,288 BF steps per dispatch. The folded reference, optimized interpreter,
JIT and AOT all produced the same digest and step count.

For a longer run, replace `input=b'abc'` with `input=b'abc'*1536` and add
`'--jit'` to the argument list. With `--no-cache`, the median of three runs
was 0.134 s for `run_seconds`. This includes compiling 117 hot regions.

## 2. Local HTTPS client

The Windows x86-64 release build runs a BearSSL 0.6 guest with an EC test
certificate. The first command builds the C client and runs it with a local
server. `--rebuild` recompiles the guest. Check the BFR log for `cache: miss`
to confirm a cold start. Repeat without `--rebuild` and check for `cache: hit`
with nonzero `native_bytes`. The second command measures startup.

```powershell
python examples/run_https.py local --cert-type ec --jit --no-trace-syscalls --rebuild
build/bfr.exe --linux-syscalls --no-cache --max-steps 1 --quiet --stats-json build/https-debug.bfc
```

The test build translated a 98,904-byte RV32 image through 1,837,572 stage1
characters into 549,087,103 BF commands. The 1,900,792-byte BFC yielded
13,589,399 folded operations and 2,308,839 optimized operations. The embedded
root certificate and connection settings affect the exact sizes. Five
uncached starts gave median parse and optimization times of 0.445 s and
0.149 s. The step limit selects the interpreter and stops with `max_steps`.

| Local server and JIT client | BFR execution | Full command |
| --- | ---: | ---: |
| Rebuild from C, cold cache, one run | 16.726 s | 34.762 s |
| Reuse BFC and native cache, median of three | 14.631 s | 15.112 s |

The full command includes building the guest when requested, server startup,
TLS and response verification. BFR execution uses the `run` field. All four
runs verified the localhost chain and returned the same 47 bytes, including
`HTTP/1.0 200 OK` and the body `BF TLS ok`. Warm execution ranged from
13.210 to 14.823 s. The handshake uses fresh random values.

### Warm JIT with an RSA certificate

This measurement uses a separate 2,077,025-byte `build/https_client.bfc`
and the matching local RSA 2048 certificate chain. Build the Windows x86-64
runner and use the [local server](examples/run_guest_https.py) with the
prebuilt guest and its test certificates.

```powershell
cargo build --release --locked --manifest-path stage0/bfr/Cargo.toml
python examples/run_guest_https.py --program build/https_client.bfc --runner stage0/bfr/target/release/bfr.exe --jit --no-trace-syscalls
```

The server and runner shared logical CPU 4. Each series used a separate
copy of the same BFC and an isolated cache. Run once to populate the cache,
then time three consecutive invocations from process launch to script exit.
Check for nonzero `native_bytes` and a positive count of `cached regions`.
The table shows the three wall times in order and the median BFR `run` time.

| Series | First | Second | Third | Median BFR execution |
| --- | ---: | ---: | ---: | ---: |
| 1 | 11.659 s | 12.409 s | 12.397 s | 12.078 s |
| 2 | 12.704 s | 13.391 s | 13.378 s | 13.005 s |

All six runs negotiated TLS 1.2, verified the localhost chain, returned the
expected 47 bytes and exited with status zero. The first run in series 2
compiled one additional region. Cache loading took 0.025–0.039 s. Even the
shortest BFR execution took 11.423 s, exceeding the 10 s end-to-end target.

## 3. Representation and code size

The four byte lanes let `w_add_const` use BF byte arithmetic directly. At
slot 0, `a1#1` emits 442 BF commands, `a1#4` emits 515 and `a1#0x12345678`
emits 1,563. Expansion also depends on the distance between
cells. In the HTTPS build with the EC certificate, each stage1 source character corresponds to
about 299 BF commands on average. Folding reduces long runs of pointer moves
to single operations. See [REPRESENTATION.md](REPRESENTATION.md) and
[LOWERING.md](LOWERING.md) for the layout and cost model.

The compiler streams BF to a single LZMA1 worker (preset 3, 1 MiB dictionary).
It tracks up to eight outstanding chunks in order, so translation can continue
while the worker compresses earlier output. The [BFC tests](tests/test_bfc.py)
compare execution statistics and output for raw and compressed programs.
