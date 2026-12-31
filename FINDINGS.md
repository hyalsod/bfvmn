[简体中文](FINDINGS.zh.md)

# Performance measurements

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
cells. In the 98,904-byte HTTPS image in section 2, each stage1 source character corresponds to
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
used the Windows x86-64 release runner from `c5e362c` for the current compiler.
Point `--runner` at a copy of that executable.

```powershell
python tests/bench_codegen.py --large-mib 4 --repeat 3 --runner build/bfr-v10.exe
```

All six programs agreed across the three execution paths. The table
compares the decoded command count and compressed file size for each
large range. The baseline compiler is from `dd721b6`.

| Range | Baseline BF commands | BF commands | Baseline BFC bytes | BFC bytes |
| --- | ---: | ---: | ---: | ---: |
| 4 MiB BSS | 782,963,040 | 7,496,748 | 123,883 | 11,982 |
| 4 MiB RAM | 8,336,484,344 | 5,458,225 | 1,189,579 | 9,773 |

After one warm-up, median stage2 generation and stage1 translation times
over three runs were 1.691 and 26.799 ms for BSS, and 1.314 and 22.667 ms
for RAM. Translating stage1 directly to BFC took 65.991 and 50.176 ms
respectively. This separate measurement includes translation, compression
and file output. Sparse allocation reduces generated code, but execution
still needs enough tape to reach the last word.

### HTTPS with a fixed JIT

Each compiler translated the same linked [HTTPS client](examples/linux_https.c)
within each certificate series. The RV32 image was 99,568 bytes for RSA and
99,168 bytes for EC. Both used 8 KiB of RAM. The table gives medians of six
interleaved RSA builds on logical CPUs 0, 2 and 8, from stage2 generation
through writing the compressed BFC. C compilation and linking are excluded.

| Compiler | RSA build | RSA BF commands | RSA BFC bytes | EC BF commands | EC BFC bytes |
| --- | ---: | ---: | ---: | ---: | ---: |
| `dd721b6` | 6.926 s | 1,342,161,949 | 2,077,025 | 1,341,965,791 | 2,075,942 |
| `38c5d6c` | 3.739 s | 441,540,428 | 1,929,886 | 441,543,136 | 1,928,991 |
| Current | 3.560 s | 421,410,158 | 1,894,469 | 421,258,499 | 1,893,562 |

With the process restricted to CPUs 12 and 13, the corresponding
medians were 10.998, 6.069 and 6.268 s. Both series show a large reduction
against `dd721b6`. The smaller difference against `38c5d6c` changed direction.

The Windows x86-64 release runner from `c5e362c` used
`--linux-syscalls --stats-json --jit` throughout. Each BFC had a separate
native cache. After one cold run per file, the test alternated the four
builds in both orders. RSA ran on logical CPU 4 and EC on CPU 6. The two
series overlapped, with other tests on separate CPUs. Every run verified
the TLS 1.2 certificate chain, the GET request, all 47 response bytes and
guest exit status zero.

The table shows median `run_seconds` across six RSA and twelve EC cache
hits per build. These times cover guest execution. Some hits compiled
additional regions. The control build differs from the current compiler only in
how the [Linux dispatcher](stage2/linux_syscalls.py) checks two equality
results. It tests all four byte lanes for a nonzero value. The current
compiler tests the low byte because each result is either zero or one.

| Compiler | RSA execution | EC execution | EC dispatched operations (billions) |
| --- | ---: | ---: | ---: |
| `dd721b6` | 12.992 s | 12.849 s | 21.885 |
| `38c5d6c` | 13.686 s | 13.664 s | 21.789 |
| Current with four-byte tests | 10.249 s | 12.428 s | 21.993 |
| Current | 9.597 s | 12.266 s | 21.556 |

Relative to `dd721b6`, median execution fell by 26.1% for RSA and 4.5%
for EC in this series. The single-byte tests reduced the EC dispatch count
by 1.98% and median execution by 1.3% compared with the four-byte
tests. The single-byte build was faster in 10 of 12 paired EC rounds.
Individual times overlapped, so the size of the effect can vary.

Inspection of the RSA native caches found register reuse for the control
byte in 75 of 75 forward WALK loops for `dd721b6`, 0 of 92 for `38c5d6c`
and 83 of 83 for the current compiler. The [indexed access sequence](LOWERING.md)
places the control transfer last, which lets the fixed JIT recognize it.
The [current runner](stage0/bfr/README.md) recognizes more loop layouts.
These timings use only the fixed runner.

## 5. Spike running Linux on bfr

The [benchmark](tests/bench_spike.py) times the same RV32IM simulator BFC
on Windows x86-64 with an Intel Core i5-12500H, a release build of `bfr`,
xPack RISC-V GCC 15.2.0 and the ext2 images from the
[Linux example](examples/linux_kernel/README.md). The BFC was 1,220,656
bytes. The SHA-256 prefixes of the kernel, DTB and root disk were
`93c93dfee0bc`, `2e4ca519a732` and `1981015e22f0` respectively.

After preparing the images, run these commands from the repository root
with host GCC available. The first JIT run populates the cache. Word
execution parses and matches the program on every run.

```powershell
$dir = "examples/linux_kernel/build"
$out = "build/spike-word-check"
New-Item -ItemType Directory -Force $out | Out-Null
python stage0/build.py
gcc -O2 -Wall -Wextra -DSPIKE_HOST examples/linux_kernel/sim/spike_rv32sim.c -o "$out/host.exe"
python compiler.py examples/linux_kernel/sim/spike_rv32sim.c --arch rv32im --linux-syscalls --ram-bytes 4096 -o "$out/spike-linux.bfc"
python tests/bench_spike.py "$out/host.exe" "$out/spike-linux.bfc" $dir --backend jit --steps 3000000 --progress 100000
python tests/bench_spike.py "$out/host.exe" "$out/spike-linux.bfc" $dir --backend jit --steps 3000000 --progress 100000
python tests/bench_spike.py "$out/host.exe" "$out/spike-linux.bfc" $dir --steps 3000000 --progress 100000 --repeat 3
python tests/bench_spike.py "$out/host.exe" "$out/spike-linux.bfc" $dir --repeat 3
```

`guest_ips` divides the simulated instruction count by the time between
the start and stop reports. Startup includes process creation, loading and
translation. Wall time runs through process exit. The native reference is
outside all three intervals. Each word column shows the median of three
runs. The warm JIT row is one run. Other tests ran concurrently, so these
figures depend on host load.

| Backend and stop | Guest instructions | Startup (s) | Guest (s) | Wall (s) | Guest instructions/s |
| --- | ---: | ---: | ---: | ---: | ---: |
| Warm JIT, limit | 3,000,000 | 0.175 | 38.646 | 38.842 | 77,628 |
| Word, limit | 3,000,000 | 5.634 | 1.898 | 7.537 | 1,580,331 |
| Word, poweroff | 52,126,798 | 6.353 | 26.120 | 32.479 | 1,995,656 |

The limited runs fetched pages on demand. Both backends matched 30 native
checkpoints and 2,146 UART bytes. The full runs preloaded the images,
matched all 52 checkpoints and 3,541 UART bytes, and stopped with
`reason=power down code=00005555 mmio=00100000`. Each checkpoint includes
the step count, PC, privilege level and timer. UART comparisons remove
carriage returns. Full-run guest rates ranged from 1,598,559 to 2,073,423
instructions/s. Image contents affect the instruction count and output.
