# 示例程序

[English](README.md)

所有命令都在仓库根目录运行。示例使用 [`vm_stdio.h`](vm_stdio.h) 的字节输入
输出，需要项目自带的 RISC-V GCC 工具链。除 `md5.c`（入口 `_start`）外，其余示例
入口都是 `main_`；`--entry` 可以省略，编译器会依次查找 `_start`、`main`、`main_`。

默认输出 `.bfc` 压缩产物，使用 Python 标准库 `lzma`。追加 `--no-compress` 可生成
未压缩 `.bf`。

示例按演示内容分组。大多数会打印简短的期望结果；少数在默认配置下故意失败，用来
展示边界（缺少 M 扩展、运行期软浮点、RAM 容量不足）。这些用例标记为预期失败，
存在可让它们通过的参数时会一并给出命令。

| 前缀 | 含义 |
| --- | --- |
| `memory_*` | 内存模型：全局变量、链表、跨字访问、大栈缓冲区 |
| `rv32m_*` | RV32M 乘除与 64 位乘法，需 `--arch rv32im` |
| `check_*` | 能力自检：打印计算结果或格式化结果 |
| `float_*` | IEEE 754 位布局与编译期常量折叠；运行期软浮点明确报错 |
| `boundary_*` | 容量边界：默认配置下越界是预期行为，放宽参数后可通过 |
| `md5*` | 真实程序与 MD5 压缩内核 |
| `linux_*` | Linux RV32 系统调用示例，需 `--linux-syscalls` |

## 内存模型（`memory_*`）

### memory_globals.c

可写全局变量：`.data` 初始化数组保存库存，`.bss` 零初始化数组记录销量。输入
`A` 到 `D` 选择商品；其他输入或 EOF 选择 `B`。

```powershell
'B' | python compiler.py examples/memory_globals.c --entry main_ --run
# item B, remaining 3, sold 1
```

### memory_list.c

从固定节点池构造链表，沿指针遍历，再原地反转。最多读取四个字符。

```powershell
'abcd' | python compiler.py examples/memory_list.c --entry main_ --run
# pushed: dcba
# reversed: abcd
```

### memory_bytes.c

输入 `0` 到 `3` 选择偏移（默认 `1`），以小端序读写四字节值。偏移 `1` 到 `3`
跨越 32 位字边界，使用字节指针保证 C 访问对齐合法。

```powershell
'3' | python compiler.py examples/memory_bytes.c --entry main_ --run
# before: 0x12345678
# after:  0x1234aa78
```

### memory_workspace.c

使用 512 字节局部缓冲区保存输入，把小写字母转成大写后输出。默认 256 字节工作区
装不下，需要 `--ram-bytes 2048`。

```powershell
'Hello, VM' | python compiler.py examples/memory_workspace.c --entry main_ --ram-bytes 2048 --run
# upper: HELLO, VM
```

RAM 越大，生成的 Brainfuck 越大，编译时间越长。

## RV32M（`rv32m_*`）

以下示例必须带 `--arch rv32im`。不带时 `rv32i` 下 GCC 会调用 `__mulsi3` /
`__divsi3` / `__muldi3` 等 libgcc 辅助函数，`-nostdlib` 链路会明确报未定义符号。

### rv32m_extension.c

内联汇编直接使用 `div/divu/rem/remu/mulh/mulhsu/mulhu`，展示有符号 / 无符号
除法、取余、三种高位乘法以及除零结果：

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

用 C 的 `/` 和 `%` 计算两个十进制输入数的商、余数和最大公约数。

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

输出分别为 `42 / 6 = 7, 43 % 6 = 1` 和 `6 * 7 = 42`。不带 `--arch rv32im`
时二者都会在汇编阶段因缺少 libgcc 辅助函数而失败。

### rv32m_wide_mul.c

`long long` 变量乘法在 RV32M 下由 GCC 展开为 M 指令，不依赖 libgcc：

```powershell
python compiler.py examples/rv32m_wide_mul.c --entry main_ --arch rv32im --run
# 100000 * 100000 = 0x00000002540be400
```

## 能力自检（`check_*`）

### check_core.c —— 数组、结构体、switch、函数指针

```powershell
python compiler.py examples/check_core.c --entry main_ --run
# sum=36 pick=17 apply=10 pair=42 total=105
```

### check_globals.c —— 可写 `.data` / `.bss` 全局

```powershell
python compiler.py examples/check_globals.c --entry main_ --run
# init=42 zero=0 write=99 static=7
```

### check_input.c —— 输入边界与回显

```powershell
'abc' | python compiler.py examples/check_input.c --entry main_ --run
# ABC
```

### check_printf_basic.c —— 精简 printf

支持普通文本、`%s`、`%c`、`%%`：

```powershell
python compiler.py examples/check_printf_basic.c --entry main_ --run
# A
# B
# C
# D%E
```

### check_printf_format.c —— printf 格式边界

`%d` 不受支持：已写出的前缀保留，遇到 `%d` 时 `printf` 返回 `-1`。

```powershell
python compiler.py examples/check_printf_format.c --entry main_ --run
# num=r1neg=1
# s=hi c=X pct=%
# r2pos=1
```

### check_longlong.c —— 64 位加法与小常数乘法

```powershell
python compiler.py examples/check_longlong.c --entry main_ --run
# add=0x0000000100000007
# mul=0x0000000300000015
```

### check_recursion.c —— 递归 `fib(10)`

这是小示例中最重的一个：生成的 BF 很大，运行需要数十亿步，适合用来检查执行器的
折叠与优化是否正常。如果只想确认能编译通过，可以加 `--max-steps`。

```powershell
python compiler.py examples/check_recursion.c --entry main_ --run
# fib(10)=55
```

## 浮点（`float_*`）

RV32I / ILP32 是软浮点目标，`-nostdlib` 链路不链接 libgcc 的软浮点运行时：

- 编译期常量表达式（算术、比较、转换、`Inf`、`NaN`）由 GCC `-O2` 按 IEEE 754
  折叠，只用到整数指令，可以端到端运行。
- 运行期 `float` / `double` 运算会调用 `__addsf3`、`__nesf2`、`__floatsisf`
  等 libgcc 辅助函数，汇编阶段报未定义符号并给出 libgcc 提示。
- `vm_stdio.h` 的 printf 不支持 `%f`；浮点示例用十六进制打印位模式
  （double 按小端序先低字后高字）。

### float_fold.c —— 编译期折叠的浮点运算

常量 float / double 的加减乘除、`Inf` / `NaN`、double 位模式、`(int)` 转换与
比较；运行时不触发软浮点调用：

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

### float_bits.c —— IEEE 754 位布局与内存读写

`float` / `double` 的正负零、次正规数、最大有限值、`Inf` / `NaN`、`.data`
浮点常量，以及 `volatile` 变量的真实访存和运行期取负（只翻转符号位，无需 libgcc）：

```powershell
python compiler.py examples/float_bits.c --entry main_ --run
# 22 行十六进制位模式；完整期望输出见源码注释
```

### float_arith.c / float_compare.c / float_convert.c —— 运行期软浮点边界

三者都用 `volatile` 操作数强制运行期求值，分别在汇编阶段失败（预期行为）：

```powershell
python compiler.py examples/float_arith.c --entry main_ --run
# 未定义符号: __addsf3（另有 __subsf3 / __mulsf3 / __divsf3 / __adddf3 等）

python compiler.py examples/float_compare.c --entry main_ --run
# 未定义符号: __nesf2（另有 __eqsf2 / __ltsf2 / __lesf2 / __gtsf2 / __gesf2 等）

python compiler.py examples/float_convert.c --entry main_ --run
# 未定义符号: __floatsisf（另有 __fixsfsi / __extendsfdf2 / __truncdfsf2 等）
```

每个文件头部记录了若补齐软浮点运行时的期望输出。

## 容量边界（`boundary_*`）

这些示例展示程序超出配置的 RAM 时会发生什么。静态可确定的越界访问会被 stage2
编译器拒绝；运行期访问到未映射内存时读零或写入被忽略，因此递归可能静默得到错误
结果，或一直运行到被 `--max-steps` 中止。程序需要更多栈或工作区时，用
`--ram-bytes` 增大容量。

### boundary_bigarray.c —— 工作区容量

100 个 `int` 的局部数组占 400 字节。默认 256 字节工作区下 stage2 编译器静态
报错；`--ram-bytes 1024` 后可运行：

```powershell
python compiler.py examples/boundary_bigarray.c --entry main_ --run
# 预期失败：LowerError: 写地址 ... 不在可访问的映射中

python compiler.py examples/boundary_bigarray.c --entry main_ --ram-bytes 1024 --run
# array_count=100 sum=4950
```

### boundary_stack.c —— 递归栈深度

每层栈帧约 32 字节。默认 256 字节工作区下深度 1..4 可输出深度和；深度 5 起
越界，请限制步数或增大 RAM：

```powershell
'4' | python compiler.py examples/boundary_stack.c --entry main_ --run
# depth=4 sum=10 expected=10

# 超出容量时的安全观察方式（被 --max-steps 中止，退出码 3）：
'6' | python compiler.py examples/boundary_stack.c --entry main_ --max-steps 1000000000 --run
```

### boundary_stack_deep.c —— 大栈帧边界

每层 `sumto` 栈帧约 80 字节。默认 256 字节工作区下深度 1 可输出深度和，深度 2
起越界；`--ram-bytes 1024` 时深度 3 可运行：

```powershell
python compiler.py examples/boundary_stack_deep.c --entry main_ --run
# depth=1 sum=1 expected=1（无输入默认深度 1）

'3' | python compiler.py examples/boundary_stack_deep.c --entry main_ --ram-bytes 1024 --run
# depth=3 sum=6 expected=6
```

## 真实程序与 MD5 内核（`md5*`）

### md5.c —— 完整 MD5

入口为 `_start`（默认入口，不需要 `--entry`）。输入一行并输出小写十六进制摘要：

```powershell
'abc' | python compiler.py examples/md5.c --run
# 900150983cd24fb0d6963f7d28e17f72
```

### md5_core.c —— MD5 压缩函数内核

只包含单块压缩函数、不做 IO，用于观察 GCC 生成的指令与栈需求；运行无输出。

```powershell
python compiler.py examples/md5_core.c --entry main_ --run
```

## Linux 系统调用（`linux_*`，需 `--linux-syscalls`）

以下示例使用 [linux_syscall.h](linux_syscall.h) 的原始 Linux RV32 系统调用包装，
并在宿主运行器 `--linux-syscalls` 模式下执行。支持范围与协议见
[SYSCALLS.zh.md](../SYSCALLS.zh.md)。

### linux_files.c —— 文件写入后读回

在当前工作目录创建 / 覆盖 `bfvmn_syscall_example.txt`，写入一行文字再读回 stdout：

```powershell
python compiler.py examples/linux_files.c --entry main_ --linux-syscalls --run
# Hello from Linux syscalls on Brainfuck!
```

### linux_echo.c —— 标准输入回显

```powershell
echo hello | python compiler.py examples/linux_echo.c --entry main_ --linux-syscalls --run
# hello
```

### linux_fs.c —— 文件、stat、定位、截断、链接与目录切换

在 `./bfvmn_fs_demo` 中演示 `getcwd`、`mkdirat`、`chdir`、`openat`、`write`、
`fstat`、`llseek`、`pread64`/`pwrite64`、`ftruncate`、`fsync`、`fchmod`、
`newfstatat`、`faccessat`/`faccessat2`、`fchmodat`/`fchmodat2`、`linkat`、
`renameat`/`renameat2(RENAME_NOREPLACE)`、`symlinkat`/`readlinkat`
（宿主不支持时打印 unsupported 并继续）、`fchdir`，最后清理所有创建的文件：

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
# symlink+readlink: target=data.bin      （Windows 无权限时可能是 unsupported on host）
# fchdir: cwd=C:/Data/code/project/bfvmn_fs_demo
# cleanup: removed=bfvmn_fs_demo
```

### linux_dir.c —— 目录枚举

在 `./bfvmn_dir_demo` 中创建文件与子目录，用 `getdents64` 枚举并解析
`linux_dirent64`，再演示 `fchdir`、`unlinkat`（含 `AT_REMOVEDIR`）与清理：

```powershell
python compiler.py examples/linux_dir.c --entry main_ --linux-syscalls --run
# getdents64: dot=1 alpha=1 beta=1 sub=1 dir=1 reg=1
# fchdir: cwd=C:/Data/code/project/bfvmn_dir_demo
# unlinkat: removed=alpha.txt,beta.txt,sub
# cleanup: removed=bfvmn_dir_demo
```

### linux_pipe.c —— 管道与描述符复制

演示 `pipe2`、`dup`、`dup3` 把 fd 1 重定向到 `bfvmn_pipe_out.txt` 后再恢复、
`fcntl` 的 `F_GETFD`/`F_SETFD`/`F_GETFL` 以及 `fsync`/`fdatasync`：

```powershell
python compiler.py examples/linux_pipe.c --entry main_ --linux-syscalls --run
# pipe2: pipe-data
# dup: duplicated stdout
# dup: saved_fd=3 flags=0x00000000 fd_flags=0x00000001
# dup3: file=redirected
# pipe+dup+fcntl: sync_ret=0x00000000 removed=bfvmn_pipe_out.txt
```

### linux_sysinfo.c —— 身份、时间、随机数与杂项

演示 `uname`、`getpid`/`getppid`/`getuid`/`geteuid`/`getgid`/`getegid`/`gettid`、
`set_tid_address`、`clock_gettime`（实时 / 单调）、`clock_getres`、`gettimeofday`、
`nanosleep`、`getrandom`、`umask`、`ioctl`（返回 `-ENOTTY`）、`sched_yield` 与
`exit_group`：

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

### linux_socketpair.c / linux_tcp.c / linux_udp.c / linux_message.c —— Socket

本地流演示 `socketpair`、`read`、`write`、`shutdown`；TCP 示例在回环地址上依次
执行 `bind`、`listen`、`connect`、`accept4` 和收发；UDP 示例查询端口和来源地址；
消息示例使用两个 `iovec` 演示 `sendmsg` 的合并与 `recvmsg` 的分散写入。示例自动
选择空闲端口：

```powershell
python compiler.py examples/linux_socketpair.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_tcp.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_udp.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_message.c --entry main_ --linux-syscalls --run
```

输出示例：`socketpair: received=ping eof_after_shutdown=1`、
`tcp: port=xxxxx payload=ping family=inet`、
`udp: port=xxxxx payload=data source_family=inet`、
`message: first=ab second=cdef total=6`。

每次传输最多 4096 字节；消息最多 16 个 `iovec`，不支持辅助控制数据。Windows 上
本地 socket 对通过回环连接模拟。详见 [SYSCALLS.zh.md](../SYSCALLS.zh.md)。

### linux_http.c —— 本地 HTTP 服务

监听 `127.0.0.1:8080`，接受请求并返回 UTF-8 HTML：`<h1>Hello World！</h1>`。
每个响应后关闭连接；Ctrl+C 停止服务。

```powershell
python compiler.py examples/linux_http.c --entry main_ --linux-syscalls --run
```

浏览器访问 [http://127.0.0.1:8080/](http://127.0.0.1:8080/)。

### linux_https.c —— 在 Brainfuck 客体中发起 HTTPS GET

`build_linux_https.py` 把 BearSSL 和客户端链接为 RV32IM，再沿 stage1 后端生成
`.bfc`。客体通过 Linux RV32 `socket`、`connect`、`sendto` 和 `read` 访问 TCP，
并使用宿主提供的系统时间和随机字节。TLS 握手、证书链和域名校验、HTTP 请求与
响应处理都在客体执行。

准备 BearSSL 0.6 源码、目标 IPv4 地址和对应的 DER 根证书。构建时嵌入 DNS 名称，
用于 SNI、证书校验和 HTTP `Host` 头。这是编译期指定目标的 HTTP/1.0 GET 客户端。

```powershell
python stage0/build.py
$address = Resolve-DnsName www.bearssl.org -Type A |
    Where-Object IPAddress | Select-Object -First 1 -ExpandProperty IPAddress
Invoke-WebRequest https://letsencrypt.org/certs/isrgrootx1.der -OutFile build/isrgrootx1.der
python examples/build_linux_https.py path/to/bearssl-0.6 www.bearssl.org $address build/isrgrootx1.der
.\build\bfr.exe --linux-syscalls --quiet build/https.bfc
```

可用 `--port` 和 `--path` 指定端口和请求路径。输出包含状态行、响应头和二进制
正文。正文通过 `Content-Length` 或经过 TLS 认证的关闭定界。HTTP 重定向作为响应
返回。运行耗时主要取决于客体执行 TLS 运算。

不要在客体里给这类连接设置很短的真实时间 socket 超时：Brainfuck 中的证书验证和
密钥交换可能需要数分钟，过短的 `SO_RCVTIMEO` 会在协议仍然正确时中断握手。

`python tests/test_linux_https.py` 使用子进程检查实时输出和日志。将
`BFVMN_BEARSSL` 设为 BearSSL 源码路径后还会运行本地端到端测试，使用 Python
`cryptography` 临时签发证书。

`examples/run_guest_https.py` 启动本地 TLS 1.2 测试服务器、运行客体并核对完整
响应。客户端报告信任锚、证书链、RSA/ECDSA 验签、EC 点乘、连接、
TLS 握手、请求发送和响应完成等阶段；耗时密码运算只在开始和结束各输出一行。
客户端还输出信任锚的主题与密钥、每张证书的主题、密钥和 CA 标志，并在响应结束后
输出一行 `https: trust chain:`，按顺序列出已验证证书及信任锚。失败时打印 BearSSL
错误码，运行脚本把这些调试行加 `guest:` 前缀显示。构建选项 `--rsa-progress N`
控制 RSA 验签内部进度：每完成 N 个指数窗口输出一行（默认 `1`；`0` 只保留开始 /
结束）。该选项只适用于使用 BearSSL 默认 i15 RSA 实现的构建，会增加输出开销。

使用本地 BearSSL 源码和测试证书一键重建并运行：

```powershell
python examples/run_guest_https.py --rebuild
```

运行已有产物而不重建：

```powershell
python examples/run_guest_https.py
```

`run_guest_https.py` 支持 `--aot`（bfr AOT 后端）、`--jit`（bfr JIT 后端）以及
`--trace-syscalls`/`--no-trace-syscalls`（默认开启）。`examples/run_https.py`
封装本地与公网请求：

```powershell
python examples/run_https.py local --aot
python examples/run_https.py public https://www.bearssl.org/ --print-body
```

两种模式都逐行实时显示客体进度（`guest:`）、BFR 诊断信息和系统调用跟踪。
公网模式为 BFR 输出加上 `runner:` 前缀。用 `--no-trace-syscalls` 可以关闭逐次
系统调用跟踪，同时保留耗时汇总。两个脚本构建客体时都向
[build_linux_https.py](build_linux_https.py) 传入 `--debug-stderr`，分段接收二进制
响应期间的 TLS 诊断也会写入 stderr。直接运行构建脚本时，客体默认将进度和 HTTP
数据一起写入 stdout。

每次运行都把 HTTP 状态行、响应头和二进制正文写入 `--output` 指定的文件，并把
BFR 的 stdout 和 stderr 原始字节合并写入 `--log` 指定的日志。两个文件在运行中
持续刷新，超时后保留已收到的内容。默认路径如下。

| 模式 | 响应 | 日志 |
| --- | --- | --- |
| `local` | `build/guest-https-test/latest-output.bin` | `build/guest-https-test/latest-run.log` |
| `public` | `build/https-public/response-<key>.bin` | `build/https-public/run-<key>.log` |

公网模式使用与 `client-<key>.bfc` 相同的键。重复使用同一路径会覆盖该文件。
加上 `--print-body` 可以在运行结束后按 UTF-8 显示正文。

```powershell
python examples/run_https.py public https://www.bearssl.org/ --log build/site.log --output build/site.bin
```

`run_https.py local` 在 `build/guest-https-test/` 下生成或复用本地根 CA 和
`localhost` 服务器证书。`--cert-type rsa|ec` 选择 RSA（默认）或 P-256 ECDSA
密钥，`--rsa-bits 1024|2048|3072|4096` 设置 RSA 密钥位数（默认 2048）。RSA 与
EC 文件分别使用 `rsa-` 和 `ec-` 前缀。客体镜像内嵌根 CA，因此证书、构建输入、
主机、端口或路径变化时会重建 `build/https-debug.bfc`。

### https_client.c —— 原生 TCP socket 客户端

独立的原生示例。客户端解析域名，调用 `socket` 和 `connect`，通过 `send`/`recv`
给 BearSSL 提供 TCP 字节流。BearSSL 在进程内完成 TLS 1.2、SNI 和证书验证。
BF 运行器及其系统调用协议无需改动。

下载并解包 [BearSSL 0.6](https://bearssl.org/bearssl-0.6.tar.gz)，准备 DER 根证书。
在 Visual Studio 开发者 PowerShell 中运行：

```powershell
$env:BFVMN_CC = 'cl'
python examples/build_https.py path/to/bearssl-0.6
Invoke-WebRequest https://letsencrypt.org/certs/isrgrootx1.der -OutFile build/isrgrootx1.der
.\build\https_client.exe www.bearssl.org / build/isrgrootx1.der
```

Linux 上用 GCC 运行同一构建命令，生成 `build/https_client`。参数依次为域名、以
`/` 开头的请求路径、DER 根证书和可选端口（默认 443）。PEM 根证书可用
`openssl x509 -in root.pem -outform DER -out root.der` 转换。

客户端发送 HTTP/1.0 GET，把状态行、头部和二进制正文写入 stdout。重定向通过原始
状态码和 `Location` 返回。正文读取完毕由 `Content-Length` 或经过 TLS 认证的关闭
确认。证书验证失败、响应截断或传输失败均返回非零退出码。

## 公共头文件

- [linux_syscall.h](linux_syscall.h)：Linux RV32 系统调用的 C 包装、结构体
  （`linux_stat64`、`linux_dirent64`、`linux_utsname`、`linux_timespec`、socket
  类型）与常量。
- [linux_demo.h](linux_demo.h)：极简输出 / 断言辅助函数，不含 64 位除法。
- [vm_stdio.h](vm_stdio.h)：`vm_getbyte()` / `vm_putbyte()` 通过 `ecall` 实现，
  `printf()` 支持普通文本、`%%`、`%s`、`%c`。使用 `--linux-syscalls` 时改用
  Linux `read`/`write`。
