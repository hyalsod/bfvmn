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

## 4. Code generation with a fixed runner

The [benchmark](tests/bench_codegen.py) assembles four small programs and
two that write and read the last word of a 4 MiB range. With `--runner`,
it checks the output and all 32 registers against the RV32 simulator in
both the stage1 interpreter and uncached BF execution. This comparison
used the Windows x86-64 release runner from `dd721b6` for both compilers.
Point `--runner` at a copy of that executable.

```powershell
python tests/bench_codegen.py --large-mib 4 --repeat 3 --runner build/codegen-dd721b6/bfr.exe
```

All six programs agreed across the three execution paths. The table
compares the decoded command count and compressed file size for each
large range. The baseline compiler is from `dd721b6`.

| Range | Baseline BF commands | BF commands | Baseline BFC bytes | BFC bytes |
| --- | ---: | ---: | ---: | ---: |
| 4 MiB BSS | 782,963,040 | 7,011,240 | 123,883 | 12,341 |
| 4 MiB RAM | 8,336,484,344 | 5,361,685 | 1,189,579 | 10,385 |

After one warm-up, median stage2 generation and stage1 translation times
over three runs were 0.980 and 12.943 ms for BSS, and 0.740 and 11.158 ms
for RAM. Translating stage1 directly to BFC took 36.565 and 28.660 ms
respectively. This separate measurement includes translation, compression
and file output. Sparse allocation reduces generated code, but execution
still needs enough tape to reach the last word.

### HTTPS on the same RV32 image

Both compilers used the same 99,168-byte [HTTPS client](examples/linux_https.c)
image, 8 KiB of RAM and a loopback server with an EC certificate. The
baseline produced 1,341,965,791 BF commands and 2,075,942 BFC bytes. The
current compiler produced 441,543,136 commands and 1,928,991 bytes.

Each series alternated the two builds in both orders on logical CPU 6
with `--linux-syscalls --stats-json --jit`. Each entry is the median of
eight cache hits. All runs verified the GET request, the complete 47-byte
response and guest exit status zero.

| Series | Baseline `run_seconds` | Current `run_seconds` | Baseline process CPU (s) | Current process CPU (s) |
| --- | ---: | ---: | ---: | ---: |
| 1 | 16.061 | 16.020 | 15.000 | 15.125 |
| 2 | 14.887 | 15.066 | 14.438 | 14.672 |

The median changed direction between series. In the second series,
execution ranged from 14.557 to 15.899 s for the baseline and 14.349 to
16.416 s for the current compiler. These samples establish the size
reduction but cannot rule out a small runtime regression.
