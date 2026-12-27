# Examples

[简体中文](README.zh.md)

Run all commands from the repository root. Examples use the byte I/O in
[`vm_stdio.h`](vm_stdio.h) and the bundled RISC-V GCC toolchain. Except for
`md5.c` (entry `_start`), entries are `main_`; `--entry` may be omitted because
the compiler searches `_start`, `main`, `main_` in that order.

Output defaults to compressed `.bfc` using Python's standard `lzma` module.
Append `--no-compress` to produce plain `.bf`.

The examples are grouped by what they demonstrate. Most print a short expected
result; a few intentionally fail under the default configuration to show a
boundary (missing M extension, runtime soft-float, or RAM capacity). Those cases
are marked as expected failures, with the command that makes them pass when one
exists.

| Prefix | Meaning |
| --- | --- |
| `memory_*` | memory model: globals, linked list, cross-word access, large stack buffer |
| `rv32m_*` | RV32M multiply/divide and 64-bit multiply, requires `--arch rv32im` |
| `check_*` | capability checks printing computed or formatted results |
| `float_*` | IEEE 754 layout and compile-time constant folding; runtime soft-float fails explicitly |
| `boundary_*` | capacity boundaries: out-of-range by default, works with larger limits |
| `md5*` | real program and MD5 compression core |
| `linux_*` | Linux RV32 syscall examples, require `--linux-syscalls` |

## Memory model (`memory_*`)

### memory_globals.c

Writable globals: an initialized `.data` array holds stock, a zero-initialized
`.bss` array counts sales. Input `A`–`D` selects an item; other input or EOF
selects `B`.

```powershell
'B' | python compiler.py examples/memory_globals.c --entry main_ --run
# item B, remaining 3, sold 1
```

### memory_list.c

Builds a linked list from a fixed node pool, traverses pointers, then reverses
it in place. Reads up to four characters.

```powershell
'abcd' | python compiler.py examples/memory_list.c --entry main_ --run
# pushed: dcba
# reversed: abcd
```

### memory_bytes.c

Selects byte offset `0`–`3` (default `1`) and reads/writes a 4-byte value in
little-endian order. Offsets `1`–`3` cross a 32-bit word boundary; byte pointers
keep C accesses aligned.

```powershell
'3' | python compiler.py examples/memory_bytes.c --entry main_ --run
# before: 0x12345678
# after:  0x1234aa78
```

### memory_workspace.c

Uses a 512-byte local buffer to read input and upper-cases it. The default
256-byte workspace is too small; pass `--ram-bytes 2048`.

```powershell
'Hello, VM' | python compiler.py examples/memory_workspace.c --entry main_ --ram-bytes 2048 --run
# upper: HELLO, VM
```

Larger RAM produces larger Brainfuck output and longer compile time.

## RV32M (`rv32m_*`)

These require `--arch rv32im`. Under `rv32i`, GCC calls libgcc helpers such as
`__mulsi3` / `__divsi3` / `__muldi3`; the `-nostdlib` link reports undefined
symbols instead of generating wrong code.

### rv32m_extension.c

Inline assembly uses `div/divu/rem/remu/mulh/mulhsu/mulhu` directly, showing
signed/unsigned division, remainder, three high multiplies and division by zero:

```powershell
python compiler.py examples/rv32m_extension.c --entry main_ --arch rv32im --run
# div(-7, 3)       = 0xfffffffe
# divu(0xfffffff9, 3) = 0x55555553
# rem(-7, 3)       = 0xffffffff
# remu(0xfffffff9, 3) = 0x00000000
# mulh(-7, 3)      = 0xffffffff
# mulhsu(-7, 0xffffffff) = 0xfffffff9
# mulhu(0xfffffff9, 3) = 0x00000002
# div(7, 0)        = 0xffffffff
# rem(7, 0)        = 0x00000007
```

### rv32m_gcd.c

Computes quotient, remainder and GCD of two decimal inputs with C `/` and `%`.

```powershell
'84 30' | python compiler.py examples/rv32m_gcd.c --entry main_ --arch rv32im --run
# quotient: 2
# remainder: 24
# gcd: 6
```

### rv32m_div.c / rv32m_mul.c

```powershell
python compiler.py examples/rv32m_div.c --entry main_ --arch rv32im --run
python compiler.py examples/rv32m_mul.c --entry main_ --arch rv32im --run
```

Output: `42 / 6 = 7, 43 % 6 = 1` and `6 * 7 = 42`. Without `--arch rv32im`
both fail at assembly time due to missing libgcc helpers.

### rv32m_wide_mul.c

`long long` variable multiply is expanded by GCC into M instructions without
libgcc:

```powershell
python compiler.py examples/rv32m_wide_mul.c --entry main_ --arch rv32im --run
# 100000 * 100000 = 0x00000002540be400
```

## Capability checks (`check_*`)

### check_core.c — arrays, structs, switch, function pointers

```powershell
python compiler.py examples/check_core.c --entry main_ --run
# sum=36 pick=17 apply=10 pair=42 total=105
```

### check_globals.c — writable `.data` / `.bss` globals

```powershell
python compiler.py examples/check_globals.c --entry main_ --run
# init=42 zero=0 write=99 static=7
```

### check_input.c — input boundary and echo

```powershell
'abc' | python compiler.py examples/check_input.c --entry main_ --run
# ABC
```

### check_printf_basic.c — minimal printf

Supports literal text, `%s`, `%c`, `%%`:

```powershell
python compiler.py examples/check_printf_basic.c --entry main_ --run
# A
# B
# C
# D%E
```

### check_printf_format.c — printf format boundary

`%d` is unsupported: the prefix already written is kept, then `printf` returns
`-1`.

```powershell
python compiler.py examples/check_printf_format.c --entry main_ --run
# num=r1neg=1
# s=hi c=X pct=%
# r2pos=1
```

### check_longlong.c — 64-bit add and small constant multiply

```powershell
python compiler.py examples/check_longlong.c --entry main_ --run
# add=0x0000000100000007
# mul=0x0000000300000015
```

### check_recursion.c — recursive `fib(10)`

This is the heaviest of the small examples: the generated BF is large and the
run takes billions of steps, so it is a good check that the runner's folding and
optimization are working. Use `--max-steps` if you only want to verify that
compilation succeeds.

```powershell
python compiler.py examples/check_recursion.c --entry main_ --run
# fib(10)=55
```

## Floating point (`float_*`)

RV32I / ILP32 is soft-float and the `-nostdlib` link does not include libgcc's
soft-float runtime:

- Compile-time constant expressions (arithmetic, comparison, conversion, `Inf`,
  `NaN`) are folded by GCC `-O2` according to IEEE 754 and use only integer
  instructions; they run end-to-end.
- Runtime `float` / `double` operations call libgcc helpers (`__addsf3`,
  `__nesf2`, `__floatsisf`, ...); assembly fails with an undefined-symbol error
  and a libgcc hint.
- `vm_stdio.h` printf has no `%f`; float examples print bit patterns in hex
  (double low word first, little-endian).

### float_fold.c — compile-time folded floating point

Constant float/double arithmetic, `Inf`/`NaN`, double bit patterns, `(int)`
conversion and comparison; no runtime soft-float calls:

```powershell
python compiler.py examples/float_fold.c --entry main_ --run
# 40700000
# 40580000
# 3eaaaaab
# 40600000
# 7f800000
# ff800000
# 7fc00000
# 00000000
# 3ffc0000
# 33333334
# 3fd33333
# 00000003
# fffffffe
# cmp=111
```

### float_bits.c — IEEE 754 layout and memory access

`float`/`double` positive/negative zero, subnormals, max finite, `Inf`/`NaN`,
`.data` float constants, `volatile` real memory access and runtime negation
(sign-bit flip only, no libgcc):

```powershell
python compiler.py examples/float_bits.c --entry main_ --run
# 22 lines of hex bit patterns; full expected output is in the source comments
```

### float_arith.c / float_compare.c / float_convert.c — runtime soft-float boundary

All three use `volatile` operands to force runtime evaluation and fail at
assembly time (expected):

```powershell
python compiler.py examples/float_arith.c --entry main_ --run
# undefined symbol: __addsf3 (also __subsf3 / __mulsf3 / __divsf3 / __adddf3 ...)

python compiler.py examples/float_compare.c --entry main_ --run
# undefined symbol: __nesf2 (also __eqsf2 / __ltsf2 / __lesf2 / __gtsf2 / __gesf2 ...)

python compiler.py examples/float_convert.c --entry main_ --run
# undefined symbol: __floatsisf (also __fixsfsi / __extendsfdf2 / __truncdfsf2 ...)
```

Each file header records the expected output if a soft-float runtime is added.

## Capacity boundaries (`boundary_*`)

These examples demonstrate what happens when a program exceeds the configured
RAM. A statically known access outside the mapped range is rejected by the
stage2 compiler; a runtime access that reaches unmapped memory reads zero or is
ignored, so recursion can silently produce a wrong result or run until
`--max-steps` stops it. Increase `--ram-bytes` when the program needs more
stack or workspace.

### boundary_bigarray.c — workspace capacity

A local array of 100 `int` occupies 400 bytes. With the default 256-byte
workspace the stage2 compiler reports a static error; `--ram-bytes 1024` makes
it run:

```powershell
python compiler.py examples/boundary_bigarray.c --entry main_ --run
# expected failure: LowerError: write address ... not in accessible mapping

python compiler.py examples/boundary_bigarray.c --entry main_ --ram-bytes 1024 --run
# array_count=100 sum=4950
```

### boundary_stack.c — recursion depth

Each frame is about 32 bytes. With the default 256-byte workspace, depths 1–4
print the depth sum; depth 5+ overflows the stack. Limit steps or enlarge RAM:

```powershell
'4' | python compiler.py examples/boundary_stack.c --entry main_ --run
# depth=4 sum=10 expected=10

# safe observation of overflow (aborted by --max-steps, exit code 3):
'6' | python compiler.py examples/boundary_stack.c --entry main_ --max-steps 1000000000 --run
```

### boundary_stack_deep.c — larger stack frames

Each `sumto` frame is about 80 bytes. With the default workspace depth 1 works
and depth 2 overflows; with `--ram-bytes 1024` depth 3 works:

```powershell
python compiler.py examples/boundary_stack_deep.c --entry main_ --run
# depth=1 sum=1 expected=1 (default depth 1 without input)

'3' | python compiler.py examples/boundary_stack_deep.c --entry main_ --ram-bytes 1024 --run
# depth=3 sum=6 expected=6
```

## Real program and MD5 core (`md5*`)

### md5.c — full MD5

Entry is `_start` (the default entry, no `--entry` needed). Reads one line and
prints the lowercase hex digest:

```powershell
'abc' | python compiler.py examples/md5.c --run
# 900150983cd24fb0d6963f7d28e17f72
```

### md5_core.c — MD5 compression function core

Only the single-block compression function, no I/O, useful for inspecting GCC
output and stack needs; no output at runtime.

```powershell
python compiler.py examples/md5_core.c --entry main_ --run
```

## Linux syscalls (`linux_*`, require `--linux-syscalls`)

These use the raw Linux RV32 wrappers in [linux_syscall.h](linux_syscall.h) and
run with the host runner in `--linux-syscalls` mode. Supported calls and
protocol are documented in [SYSCALLS.md](../SYSCALLS.md).

### linux_files.c — write then read back

Creates/overwrites `bfvmn_syscall_example.txt` in the current directory, writes
a line and reads it to stdout:

```powershell
python compiler.py examples/linux_files.c --entry main_ --linux-syscalls --run
# Hello from Linux syscalls on Brainfuck!
```

### linux_echo.c — stdin echo

```powershell
echo hello | python compiler.py examples/linux_echo.c --entry main_ --linux-syscalls --run
# hello
```

### linux_fs.c — files, stat, positioning, truncation, links and chdir

Demonstrates `getcwd`, `mkdirat`, `chdir`, `openat`, `write`, `fstat`, `llseek`,
`pread64`/`pwrite64`, `ftruncate`, `fsync`, `fchmod`, `newfstatat`,
`faccessat`/`faccessat2`, `fchmodat`/`fchmodat2`, `linkat`,
`renameat`/`renameat2(RENAME_NOREPLACE)`, `symlinkat`/`readlinkat` (prints
unsupported if the host rejects it), `fchdir`, then cleans up all files:

```powershell
python compiler.py examples/linux_fs.c --entry main_ --linux-syscalls --run
# getcwd: C:/Data/code/project
# chdir+getcwd: C:/Data/code/project/bfvmn_fs_demo
# fstat: size=0x0000000e regular=1
# llseek+read: syscalls
# pread+pwrite: HELLO
# fchmod: ret=0x00000000 requested_mode=0600
# stat+access: size=0x00000005 read=1
# link+rename: moved=moved.bin size=0x00000005
# symlink+readlink: target=data.bin      (may be unsupported on Windows)
# fchdir: cwd=C:/Data/code/project/bfvmn_fs_demo
# cleanup: removed=bfvmn_fs_demo
```

### linux_dir.c — directory enumeration

Creates files and a subdirectory in `./bfvmn_dir_demo`, enumerates with
`getdents64` and parses `linux_dirent64`, then demonstrates `fchdir`,
`unlinkat` (including `AT_REMOVEDIR`) and cleanup:

```powershell
python compiler.py examples/linux_dir.c --entry main_ --linux-syscalls --run
# getdents64: dot=1 alpha=1 beta=1 sub=1 dir=1 reg=1
# fchdir: cwd=C:/Data/code/project/bfvmn_dir_demo
# unlinkat: removed=alpha.txt,beta.txt,sub
# cleanup: removed=bfvmn_dir_demo
```

### linux_pipe.c — pipes and descriptor duplication

Demonstrates `pipe2`, `dup`, `dup3` redirecting fd 1 to
`bfvmn_pipe_out.txt` and restoring it, `fcntl` `F_GETFD`/`F_SETFD`/`F_GETFL`,
`fsync`/`fdatasync`:

```powershell
python compiler.py examples/linux_pipe.c --entry main_ --linux-syscalls --run
# pipe2: pipe-data
# dup: duplicated stdout
# dup: saved_fd=3 flags=0x00000000 fd_flags=0x00000001
# dup3: file=redirected
# pipe+dup+fcntl: sync_ret=0x00000000 removed=bfvmn_pipe_out.txt
```

### linux_sysinfo.c — identity, time, random and misc

Demonstrates `uname`, `getpid`/`getppid`/`getuid`/`geteuid`/`getgid`/`getegid`/
`gettid`, `set_tid_address`, `clock_gettime` (realtime/monotonic),
`clock_getres`, `gettimeofday`, `nanosleep`, `getrandom`, `umask`, `ioctl`
(returns `-ENOTTY`), `sched_yield` and `exit_group`:

```powershell
python compiler.py examples/linux_sysinfo.c --entry main_ --linux-syscalls --run
# uname: Linux riscv32
# identity: pid=1234 ppid=1 uid=1000 euid=1000 gid=1000 egid=1000 tid=1234
# time: realtime=1760000000.123456789 resolution_ns=1 monotonic_delta_ns=5000000
# gettimeofday: sec=1760000000 usec=123456
# getrandom: len=16 bytes=0x...
# getrandom edge: zero_len_ret=0x00000000 bad_flags_ret=0xffffffee
# umask: previous=0x00000012 restored_previous=0x0000001f
# ioctl: ret=0xffffffe7 (ENOTTY)
# sched_yield: ret=0x00000000
```

### linux_socketpair.c / linux_tcp.c / linux_udp.c / linux_message.c — sockets

Local stream: `socketpair`, `read`, `write`, `shutdown`. TCP: loopback `bind`,
`listen`, `connect`, `accept4` and transfer. UDP: query port and source address.
Message: two `iovec` entries with `sendmsg` and `recvmsg`. Examples choose a free
port automatically:

```powershell
python compiler.py examples/linux_socketpair.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_tcp.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_udp.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_message.c --entry main_ --linux-syscalls --run
```

Expected outputs: `socketpair: received=ping eof_after_shutdown=1`,
`tcp: port=xxxxx payload=ping family=inet`,
`udp: port=xxxxx payload=data source_family=inet`,
`message: first=ab second=cdef total=6`.

Each transfer is at most 4096 bytes; messages contain up to 16 `iovec` entries
and no ancillary control data. On Windows local socket pairs use loopback
connections. See [SYSCALLS.md](../SYSCALLS.md).

### linux_http.c — local HTTP server

Listens on `127.0.0.1:8080`, accepts requests and returns UTF-8 HTML
`<h1>Hello World！</h1>`. Closes each connection after the response; Ctrl+C
stops the server.

```powershell
python compiler.py examples/linux_http.c --entry main_ --linux-syscalls --run
```

Open [http://127.0.0.1:8080/](http://127.0.0.1:8080/).

### linux_https.c — HTTPS GET inside the Brainfuck guest

`build_linux_https.py` links BearSSL and the client as RV32IM, then lowers them
through the stage1 backend into `.bfc`. The guest uses Linux RV32 `socket`,
`connect`, `sendto` and `read` for TCP and host time/random bytes. TLS
handshake, certificate chain and hostname verification, HTTP request and
response handling all run in the guest.

Prepare BearSSL 0.6 source, the target IPv4 address and the DER root
certificate. The build embeds the DNS name for SNI, verification and the HTTP
`Host` header. This is an HTTP/1.0 GET client with a compile-time target.

```powershell
python stage0/build.py
$address = Resolve-DnsName www.bearssl.org -Type A |
    Where-Object IPAddress | Select-Object -First 1 -ExpandProperty IPAddress
Invoke-WebRequest https://letsencrypt.org/certs/isrgrootx1.der -OutFile build/isrgrootx1.der
python examples/build_linux_https.py path/to/bearssl-0.6 www.bearssl.org $address build/isrgrootx1.der
.\build\bfr.exe --linux-syscalls --quiet build/https.bfc
```

`--port` and `--path` change the port and request path. Output includes status
line, response headers and binary body. The body ends by `Content-Length` or
authenticated TLS close. HTTP redirects are returned as responses. Runtime is
dominated by TLS arithmetic in the guest.

Do not set a short real-time socket timeout in the guest: certificate
verification and key exchange in Brainfuck can take minutes, and a short
`SO_RCVTIMEO` interrupts a correct handshake.

`python tests/test_linux_https.py` checks live output and logging with a
subprocess. Set `BFVMN_BEARSSL` to the BearSSL source path to include the local
end-to-end test, which uses Python `cryptography` to issue temporary certificates.

`examples/run_guest_https.py` starts a local TLS 1.2 test server, runs the guest
and checks the full response. The client reports stages (trust
anchor, certificate chain, RSA/ECDSA verification, EC multiplication,
connection, TLS handshake, request sent, response complete); expensive
cryptographic operations print only start/end lines. It also prints the trust
anchor subject and key, each certificate's subject, key and CA flag, and after
the response a `https: trust chain:` line listing the verified certificates
followed by the trust anchor. Failures also print BearSSL error codes, and the
runner prefixes debug lines with `guest:`. The build option `--rsa-progress N`
prints one line per N RSA exponent windows (default `1`; `0` prints only
start/end). It only applies to builds using BearSSL's default i15 RSA
implementation and adds output overhead.

Rebuild and run with local BearSSL source and test certificates:

```powershell
python examples/run_guest_https.py --rebuild
```

Run an existing artifact without rebuilding:

```powershell
python examples/run_guest_https.py
```

`run_guest_https.py` accepts `--aot` (bfr AOT backend), `--jit` (bfr JIT backend) and
`--trace-syscalls`/`--no-trace-syscalls` (default on). `examples/run_https.py`
wraps local and public requests:

```powershell
python examples/run_https.py local --aot
python examples/run_https.py public https://www.bearssl.org/ --print-body
```

Both modes print guest progress (`guest:`), BFR diagnostics and syscall traces as
lines arrive. Public mode prefixes BFR lines with `runner:`. Use
`--no-trace-syscalls` to suppress per-call traces while keeping the timing summary.
The wrappers pass `--debug-stderr` to [build_linux_https.py](build_linux_https.py)
so TLS diagnostics go to stderr even between pieces of a binary response.
Direct builds default to writing guest progress and HTTP data to stdout.

Each run writes the HTTP status line, headers and binary body to `--output` and
records raw BFR stdout and stderr together in `--log`. Both files are flushed
during execution, so a timeout leaves the data received so far. The defaults are

| Mode | Response | Log |
| --- | --- | --- |
| `local` | `build/guest-https-test/latest-output.bin` | `build/guest-https-test/latest-run.log` |
| `public` | `build/https-public/response-<key>.bin` | `build/https-public/run-<key>.log` |

Public mode uses the same key as `client-<key>.bfc`. Reusing a path overwrites
that file. Use `--print-body` to display the body as UTF-8 after the run.

```powershell
python examples/run_https.py public https://www.bearssl.org/ --log build/site.log --output build/site.bin
```

`run_https.py local` creates or reuses the root CA and `localhost` server
certificate under `build/guest-https-test/`. `--cert-type rsa|ec` selects RSA
(default) or P-256 ECDSA keys, and `--rsa-bits 1024|2048|3072|4096` sets the RSA
key size (default 2048). RSA and EC files use the `rsa-` and `ec-` prefixes.
Because the guest image embeds the root CA, `build/https-debug.bfc` is rebuilt
when the certificate, build inputs, host, port or path change.

### https_client.c — native TCP socket client

Standalone native example. The client resolves the hostname, calls `socket` and
`connect`, and provides a TCP byte stream to BearSSL through `send`/`recv`.
BearSSL performs TLS 1.2, SNI and certificate verification in-process. The BF
runner and syscall protocol need no changes.

Download and unpack [BearSSL 0.6](https://bearssl.org/bearssl-0.6.tar.gz) and
prepare the DER root certificate. In a Visual Studio developer PowerShell:

```powershell
$env:BFVMN_CC = 'cl'
python examples/build_https.py path/to/bearssl-0.6
Invoke-WebRequest https://letsencrypt.org/certs/isrgrootx1.der -OutFile build/isrgrootx1.der
.\build\https_client.exe www.bearssl.org / build/isrgrootx1.der
```

On Linux, the same build command with GCC produces `build/https_client`.
Arguments are hostname, request path starting with `/`, DER root certificate and
optional port (default 443). Convert a PEM root with
`openssl x509 -in root.pem -outform DER -out root.der`.

The client sends HTTP/1.0 GET and writes the status line, headers and binary
body to stdout. Redirects are returned as the raw status code and `Location`.
Body completion is determined by `Content-Length` or authenticated TLS close.
Certificate verification failure, truncated response or transport failure
returns a non-zero exit code.

## Common headers

- [linux_syscall.h](linux_syscall.h): C wrappers for Linux RV32 syscalls,
  structures (`linux_stat64`, `linux_dirent64`, `linux_utsname`,
  `linux_timespec`, socket types) and constants.
- [linux_demo.h](linux_demo.h): minimal output/assertion helpers without 64-bit
  division.
- [vm_stdio.h](vm_stdio.h): `vm_getbyte()` / `vm_putbyte()` through `ecall`,
  and `printf()` supporting literal text, `%%`, `%s`, `%c`. With
  `--linux-syscalls`, it uses Linux `read`/`write` instead.
