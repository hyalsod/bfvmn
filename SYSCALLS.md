# Linux system calls

[简体中文](SYSCALLS.zh.md)

With `--linux-syscalls`, `ecall` follows the Linux RISC-V (asm-generic RV32)
convention: the call number is in `a7`, arguments start at `a0`, and the result
is written back to `a0`. Errors are negative Linux errno values. The compiled
output is still standard Brainfuck; `bfr --linux-syscalls` interprets its
input/output protocol. Without this option, the project's byte I/O convention
is unchanged.

The compiler knows, per syscall, which arguments point at guest buffers. It
sends buffer contents with the request; the host runner performs the real file,
time, random and network operations and returns data in the BF input stream,
which the compiler writes back into guest memory through the ordinary mapped
memory write service. The host never accesses guest memory directly.

## Guest startup arguments

`bfr --linux-syscalls program.bfc -- arg1 arg2` supplies the values expected by
a direct `main_(int argc, char **argv)` entry. The program path becomes
`argv[0]`, the values after `--` become `argv[1]` onward, and a null pointer
terminates both `argv` and the empty `envp` list. Programs with their own
`_start` entry receive the same pointers through the initial stack.

The compiler emits a private startup request before the first guest block. It
uses the frame `RS "BFSC_INIT" LF`, where `RS` is byte `0x1e`. The runner replies
with a binary `BFI1` header, a little-endian `argc`, and one little-endian length
followed by bytes for each argument. This request is consumed by the startup
sequence and is separate from Linux `ecall` numbers.

The runner accepts at most 61 arguments in total and 4096 bytes of argument
strings including their terminating NUL bytes. The startup memory is mapped
alongside the ordinary guest RAM and remains available to later syscalls.

## Usage

```powershell
python compiler.py examples/linux_files.c --entry main_ --linux-syscalls --run
'hello' | python compiler.py examples/linux_echo.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_fs.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_dir.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_pipe.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_sysinfo.c --entry main_ --linux-syscalls --run
```

`--run` enables the runner option automatically. To run a compiled artifact
directly:

```powershell
python compiler.py examples/linux_echo.c --entry main_ --linux-syscalls -o build/echo.bfc
build/bfr.exe --linux-syscalls build/echo.bfc
```

Add `--trace-syscalls` to trace the protocol on stderr:

```powershell
build/bfr.exe --linux-syscalls --trace-syscalls build/echo.bfc
```

Trace lines are written to stderr even with `--quiet`. Each call shows the raw
request (control bytes escaped as `\xNN`), call name and arguments, result and
reply bytes. The `BFSC_INIT` reply line decodes `argc` and quoted `argv` entries
in addition to the reply byte count and hex bytes. Exit calls do not return;
the request is printed before a read that may block. `--trace-syscalls`
requires `--linux-syscalls`.

All wrappers, structures and constants are in
[examples/linux_syscall.h](examples/linux_syscall.h). Compilation is freestanding;
the program provides its own startup and library code. With `--linux-syscalls`,
[vm_stdio.h](examples/vm_stdio.h) implements byte I/O through Linux `read` /
`write`; without it, it uses the VM byte ecalls. When invoking GCC directly, pass
`-DBFVMN_LINUX_SYSCALLS=1` to select the Linux implementation.

## Supported calls

Call numbers, structure layouts and flags follow the Linux `asm-generic` RV32
ABI. A single read/write/copy buffer is capped at 4096 bytes; longer requests
are handled as short reads/writes. Paths are capped at 4095 bytes; virtual file
descriptors range from 0 to 255. Each call carries at most two input buffers
and one output buffer.

### Files and descriptors

| Call | Behavior |
| --- | --- |
| `openat` (56) | `AT_FDCWD` or a valid directory fd; read/write/create/exclusive/truncate/append/directory flags |
| `close` (57) | closes a virtual fd, including 0/1/2; the lowest free fd is reused |
| `read` (63) / `write` (64) | files, pipes and fds 0/1/2; binary-safe; invalid buffers return `-EFAULT` |
| `pread64` (67) / `pwrite64` (68) | positioned read/write with a 64-bit offset; file position unchanged |
| `llseek` (62) | RV32 `_llseek(fd, off_hi, off_lo, &result, whence)`; result written to guest memory |
| `fstat` (80) / `newfstatat` (79) | fill a 104-byte `linux_stat64` (asm-generic 32-bit layout) |
| `faccessat` (48) / `faccessat2` (439) | existence and read/write/execute permission checks |
| `getcwd` (17) / `chdir` (49) / `fchdir` (50) | query/change current directory; `fchdir` uses an open directory fd |
| `mkdirat` (34) / `unlinkat` (35) | create/remove files and directories; `AT_REMOVEDIR` removes an empty directory |
| `renameat` (38) / `renameat2` (276) | rename; `RENAME_NOREPLACE` fails if the target exists |
| `linkat` (37) / `symlinkat` (36) / `readlinkat` (78) | hard/symbolic link creation and reading (host support varies on Windows) |
| `dup` (23) / `dup3` (24) / `fcntl` (25) | duplicate/redirect descriptors; `F_DUPFD`, `F_DUPFD_CLOEXEC`, `F_GETFD`, `F_SETFD`, `F_GETFL`, `F_SETFL` |
| `pipe2` (59) | create a pipe, write two fds to an 8-byte buffer; accepts `O_CLOEXEC`/`O_NONBLOCK` |
| `getdents64` (61) | directory entries in `linux_dirent64` format (including `.` and `..`) |
| `fsync` (82) / `fdatasync` (83) / `sync` (81) | flush host files |
| `ftruncate` (46) / `truncate` (45) | truncate an open file or path to a 64-bit length |
| `fchmod` (52) / `fchmodat` (53) / `fchmodat2` (452) | change mode bits (Windows maps only read-only/read-write attributes) |
| `fchown` (55) / `fchownat` (54) | call host `chown`; `-1` means unchanged; Windows supports only "unchanged" |
| `umask` (166) | per-run umask state, affecting write permission bits on created files |
| `ioctl` (29) | validates the fd and returns `-ENOTTY` |

### Time, random and system information

| Call | Behavior |
| --- | --- |
| `nanosleep` (101) | sleep for `linux_timespec` (RV32 8-byte form: `tv_sec`, `tv_nsec`) |
| `clock_gettime` (113) / `clock_getres` (114) | realtime/monotonic clocks; `clock_getres` accepts a NULL buffer |
| `gettimeofday` (169) | fills an 8-byte `linux_timeval` |
| `getrandom` (278) | fills up to 4096 bytes from the host random source; flags `0..7`; returns `-EIO` if the host source fails |
| `uname` (160) | fills a 390-byte `linux_utsname` (`Linux`, `riscv32`, ...) |
| `getpid` (172) / `getppid` (173) / `getuid` (174) / `geteuid` (175) / `getgid` (176) / `getegid` (177) / `gettid` (178) | host process identity (uid/gid are 0 on Windows) |
| `set_tid_address` (96) / `sched_yield` (124) | single-threaded lightweight implementations |
| `exit` (93) / `exit_group` (94) | end the run; the low 8 bits become the runner exit code |

### Sockets

| Call | Behavior |
| --- | --- |
| `socket` (198) / `socketpair` (199) | create stream/datagram sockets or a local socket pair; supports `SOCK_NONBLOCK`, `SOCK_CLOEXEC` |
| `bind` (200) / `listen` (201) / `accept` (202) / `accept4` (242) / `connect` (203) | bind, listen, accept and connect; `accept4` supports the two flags above |
| `getsockname` (204) / `getpeername` (205) | return the address truncated to the supplied `socklen_t`; writes the actual length back |
| `sendto` (206) / `recvfrom` (207) | datagram or stream transfer; address may be null; socket fds also support `read`, `write`, `close`, `dup`, `dup3` and `fcntl` |
| `setsockopt` (208) / `getsockopt` (209) | common `SOL_SOCKET` options, `TCP_NODELAY` and `IPV6_V6ONLY`; unsupported options return `-ENOPROTOOPT` |
| `shutdown` (210) | shut down receive, send or both |
| `sendmsg` (211) / `recvmsg` (212) | messages with an address and up to 16 `iovec` entries, at most 4096 bytes per call |

IPv4, IPv6 and Unix addresses on POSIX hosts are supported. On Windows,
`socketpair(AF_UNIX, ...)` is emulated with a loopback connection; named Unix
sockets are not supported. Ancillary control data such as `SCM_RIGHTS` is not
transferred: sending non-empty control data returns `-EOPNOTSUPP`, and received
control data is dropped with `MSG_CTRUNC` set according to the host result.
Unsupported flags or options return host errors. Socket operations can block,
depending on the host network stack and permissions. Raw sockets are not
supported. `sendmmsg` and `recvmmsg` are not implemented and return `-ENOSYS`.

### Not implemented (`-ENOSYS`, usually `-38`)

Process creation/execution (`clone`/`fork`/`execve`/`wait4`), dynamic memory
(`mmap`/`brk`/`munmap`/`mprotect`), signals (`rt_sigaction` etc.), System V IPC,
`readv`/`writev`/`sendfile`/`splice`, `poll`/`select`/`epoll`, `futex`,
`memfd_create`, mount/quota calls, and other unimplemented calls. Unknown call
numbers return `-ENOSYS`.

### Limits and host differences

- Each read/write is capped at 4096 bytes; callers must handle short I/O. Paths
  are capped at 4095 bytes and fds range from 0 to 255.
- Syscall buffers must lie in guest data memory: the RAM workspace, writable
  data/BSS, or read-only data sections (such as string constants). Pointers into
  executable code sections are treated as `-EFAULT`; code words are excluded
  from the syscall buffer banks to keep generated code smaller.
- Directory fds duplicated by `dup`/`dup3` work with `fchdir` and relative
  `*at` calls; relative paths resolve against the directory fd's recorded
  absolute path.
- Permissions, symlinks, hard links and file times follow the host file system.
  On Windows, `fchown` returns `-ENOSYS`, `fchmod` maps only read-only/read-write
  attributes, and `symlinkat` may return a negative error without permission.
- Paths are accessed by the host runner with the runner's own permissions and
  working directory.

## BFSC2 transport format

The compiler generates one shared engine for `ecall`: it selects the call
number with a binary decision tree on `a7`, fills a few metadata cells, then
validates/scans input buffers, validates output buffers, sends the request,
reads the result and writes returned data into guest memory. Buffer lookup uses
the same banked mapped-word selection and is generated a fixed number of times;
it does not grow linearly with the number of supported calls.

Request format:

```text
RS "BFSC2 " <nr><a0><a1><a2><a3><a4><a5> ":" [blob0] (":" [blob1]) LF
```

`RS` is byte `0x1e`. Each of the 7 fields is 4 little-endian bytes printed as 8
lowercase hex digits. `blob` is hex-encoded byte data: paths exclude the
terminating NUL, and `write`/`pwrite64` etc. carry input data; with no input
the colon is followed by nothing; multiple inputs (such as the old and new
paths of `renameat`) are separated by an extra `:`. The call number does not
encode the input buffer lengths; the host determines the expected input count
from the call number.

For example, `write(1, "hi\n", 3)` on fd 1 is sent as:

```text
\x1eBFSC2 00000040 00000001 00010000 00000003 00000000 00000000 00000000 :68690a\n
```

The result `00000003` is returned as 8 big-endian hex digits; `read` replies with
a colon and the returned bytes, for example `00000002 :6869`.

Reply format:

```text
<8 hex digits result> [ ":" <output data hex> ]
```

The result is the 32-bit two's-complement value in big-endian hex text. A colon
and output bytes are appended only when the call succeeded (result >= 0) and
returns data to a guest buffer: fixed structures use their declared length
(such as 104 bytes for stat); variable-length results (`read`, `pread64`,
`readlinkat`, `getcwd`, `getdents64`, `getrandom`) use the result byte count;
a zero-length success sends a colon with no bytes. `exit`/`exit_group` send no
reply. With `--linux-syscalls`, `RS` is reserved as the request start byte and
ordinary non-protocol output is forwarded. The runner requires no extension to
the BF instruction set.

Socket calls `accept`, address queries, `recvfrom` and `getsockopt` send a
4-byte input `socklen_t`; the reply first gives the 4-byte actual length, then
the address or option bytes within capacity. `recvfrom` appends data after the
address. `sendmsg` flattens the address and `iovec` data into two input
segments; `recvmsg` replies with the actual address length, message flags,
address and data in order, and the compiler scatters the data back into guest
`iovec` entries. Message frame fields `a3`, `a4` and `a5` carry the data
capacity, address capacity and whether an address is present; the compiler
generates them from the guest `msghdr`.

The runner also accepts the older **BFSC1** frame (`RS "BFSC1 " nr a0 a2 a3 ":" payload LF`;
reply is 8 hex digits, with raw hex data appended only for `read`) for manual
protocol debugging and existing tests. The compiler always emits BFSC2.

## Examples

- [linux_files.c](examples/linux_files.c): `openat`/`write`/`read`/`close` basic file I/O.
- [linux_echo.c](examples/linux_echo.c): echo stdin through `read`/`write` until EOF.
- [linux_fs.c](examples/linux_fs.c): directory, `fstat`/`newfstatat`, `llseek`,
  `pread64`/`pwrite64`, `ftruncate`, `fsync`, `fchmodat`, `linkat`/`renameat2`,
  `symlinkat`/`readlinkat`, `chdir`/`fchdir`/`getcwd` and cleanup.
- [linux_dir.c](examples/linux_dir.c): `mkdirat`, `openat(O_DIRECTORY)`,
  `getdents64`, `unlinkat`, `fchdir` and empty directory removal.
- [linux_pipe.c](examples/linux_pipe.c): `pipe2`, `dup`, `dup3` stdout
  redirection, `fcntl` descriptor flags and `fsync`.
- [linux_sysinfo.c](examples/linux_sysinfo.c): `uname`, process/user IDs,
  `clock_gettime`/`clock_getres`/`gettimeofday`/`nanosleep`, `getrandom`,
  `umask`, `ioctl`, `sched_yield` and `exit_group`.
- [linux_socketpair.c](examples/linux_socketpair.c): local stream, read/write and shutdown.
- [linux_tcp.c](examples/linux_tcp.c): loopback TCP bind, connect, accept and transfer.
- [linux_udp.c](examples/linux_udp.c): loopback UDP datagrams and source address.
- [linux_message.c](examples/linux_message.c): multi-buffer message send/receive.

[linux_demo.h](examples/linux_demo.h) provides minimal output/assertion helpers
without 64-bit division, avoiding libgcc dependencies.

## References

Call numbers and flags follow
[Linux asm-generic syscall table](https://github.com/torvalds/linux/blob/master/include/uapi/asm-generic/unistd.h),
[Linux socket options](https://github.com/torvalds/linux/blob/master/include/uapi/asm-generic/socket.h),
[Linux open flags](https://github.com/torvalds/linux/blob/master/include/uapi/asm-generic/fcntl.h) and
[asm-generic stat layout](https://github.com/torvalds/linux/blob/master/include/uapi/asm-generic/stat.h).
