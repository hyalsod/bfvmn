# 示例程序

所有命令均在项目根目录运行；示例使用 [`vm_stdio.h`](vm_stdio.h) 的字节输入
输出，需要项目自带的 RISC-V GCC 工具链。除 `md5.c`（入口 `_start`）外，其余
示例入口都是 `main_`。可省略 `--entry` 自动查找，也可显式写成 `--entry main_`。

默认输出 `.bfc` 压缩产物使用 Python 标准库 `lzma`（7-Zip LZMA 算法），无需
安装第三方模块；不想压缩时可在命令中追加 `--no-compress` 生成未压缩 `.bf`
（体积大几十到上百倍）。

命名约定：

| 前缀 | 含义 |
| --- | --- |
| `memory_*` | 内存模型示例：全局变量、链表指针、跨字访问、大栈缓冲区 |
| `rv32m_*` | RV32M 乘除 / 64 位乘法示例，需 `--arch rv32im` |
| `check_*` | 能力自检：运行成功并打印计算结果或格式化结果 |
| `float_*` | 浮点示例：IEEE 754 位布局与编译期常量折叠可运行；运行期软浮点运算明确报错 |
| `boundary_*` | 容量边界：默认配置下越界是预期行为，放宽参数后可通过 |
| `md5*` | 真实程序与 MD5 压缩内核 |
| `linux_*` | Linux RV32 系统调用示例（需 `--linux-syscalls`） |

## 内存模型（`memory_*`）

### memory_globals.c —— 可写全局变量

`.data` 初始化数组保存库存，`.bss` 零初始化数组记录销量。输入 `A` 到 `D`
选择商品；其他输入或 EOF 选择 `B`。

```powershell
'B' | python compiler.py examples/memory_globals.c --entry main_ --run
# item B, remaining 3, sold 1
```

### memory_list.c —— 链表与指针

从固定节点池构造链表，沿指针遍历，再原地反转。最多读取四个字符。

```powershell
'abcd' | python compiler.py examples/memory_list.c --entry main_ --run
# pushed: dcba
# reversed: abcd
```

### memory_bytes.c —— 跨 32 位字边界的字节缓冲区

输入 `0` 到 `3` 选择偏移（默认 `1`），以小端序读写四字节值；偏移 `1` 到 `3`
会跨越 32 位字边界，使用字节指针保证 C 访问对齐合法。

```powershell
'3' | python compiler.py examples/memory_bytes.c --entry main_ --run
# before: 0x12345678
# after:  0x1234aa78
```

### memory_workspace.c —— 大栈缓冲区

使用 512 字节的局部缓冲区保存输入，把其中的小写字母转成大写后输出。默认
256 字节工作区装不下，编译时需设置 `--ram-bytes 2048`。

```powershell
'Hello, VM' | python compiler.py examples/memory_workspace.c --entry main_ --ram-bytes 2048 --run
# upper: HELLO, VM
```

RAM 越大会生成越庞大的 Brainfuck 并增加编译时间。

## RV32M 乘除与 64 位乘法（`rv32m_*`）

以下示例必须带 `--arch rv32im`。不带时 `rv32i` 下 gcc 会调用
`__mulsi3` / `__divsi3` / `__muldi3` 等 libgcc 辅助函数，本项目的 `-nostdlib`
链路会明确报错而不是静默生成错码——这也是区分 rv32i / rv32im 的边界示例。

### rv32m_extension.c —— 全部 M 指令与除零定义

内联汇编直接使用 `div/divu/rem/remu/mulh/mulhsu/mulhu`，展示有符号/无符号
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

### rv32m_gcd.c —— 商、余数与最大公约数

用 C 的 `/` 和 `%` 计算两个十进制输入数的商、余数和最大公约数。

```powershell
'84 30' | python compiler.py examples/rv32m_gcd.c --entry main_ --arch rv32im --run
# quotient: 2
# remainder: 24
# gcd: 6
```

### rv32m_div.c / rv32m_mul.c —— 变量除法与乘法

```powershell
python compiler.py examples/rv32m_div.c --entry main_ --arch rv32im --run
python compiler.py examples/rv32m_mul.c --entry main_ --arch rv32im --run
```

输出分别为 `42 / 6 = 7, 43 % 6 = 1` 和 `6 * 7 = 42`。

不带 `--arch rv32im` 时二者都会在汇编阶段明确报错（缺少 libgcc 辅助函数）。

### rv32m_wide_mul.c —— 64 位变量乘法

`long long` 变量乘法在 RV32M 下由 GCC 展开为 M 指令序列，不依赖 libgcc。

```powershell
python compiler.py examples/rv32m_wide_mul.c --entry main_ --arch rv32im --run
# 100000 * 100000 = 0x00000002540be400
```

## 能力自检（`check_*`）

### check_core.c —— 数组 / 结构体 / switch / 函数指针

```powershell
python compiler.py examples/check_core.c --entry main_ --run
# sum=36 pick=17 apply=10 pair=42 total=105
```

### check_globals.c —— `.data` / `.bss` 可写全局

```powershell
python compiler.py examples/check_globals.c --entry main_ --run
# init=42 zero=0 write=99 static=7
```

### check_input.c —— 输入边界与回显大写

```powershell
'abc' | python compiler.py examples/check_input.c --entry main_ --run
# ABC
```

### check_printf_basic.c —— 精简 printf 基础格式

支持普通文本、`%s`、`%c`、`%%`：

```powershell
python compiler.py examples/check_printf_basic.c --entry main_ --run
# A
# B
# C
# D%E
```

### check_printf_format.c —— 精简 printf 格式边界

`%d` 不受支持：已写出的前缀字面量保留，遇到 `%d` 时 `printf` 返回 `-1`。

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

生成约 106 MB BF 文本（压缩后约 1.3 MB），运行约 562 亿步，本机约 2–3 秒：

```powershell
python compiler.py examples/check_recursion.c --entry main_ --run
# fib(10)=55
```

## 浮点（`float_*`）

RV32I / ILP32 是软浮点目标，当前链路 `-nostdlib`，不链接 libgcc 的软浮点运行时：

- 编译期常量表达式（算术、比较、转换、`Inf`/`NaN` 等）由 gcc -O2 按 IEEE 754
  直接折叠，只用到整数指令，可以端到端运行。
- 运行期 `float` / `double` 运算会生成 `__addsf3` / `__nesf2` / `__floatsisf`
  等 libgcc 辅助函数调用，汇编阶段明确报「未定义的符号」并附 libgcc 提示——
  与 `rv32i` 下使用 RV32M 乘除属于同类边界。
- `vm_stdio.h` 的精简 `printf` 不支持 `%f`；浮点示例统一用十六进制打印位模式
  （double 按小端序先低字后高字）。

### float_fold.c —— 编译期折叠的浮点运算

常量 float / double 的加减乘除、`Inf` / `NaN`、double 位模式、`(int)` 转换与比较；
运行时不触发任何软浮点调用：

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
# 3fc00000 ... 00000000 bff80000（共 22 行，完整期望见源码注释）
```

### float_arith.c / float_compare.c / float_convert.c —— 运行期软浮点边界

三者都用 `volatile` 操作数强制运行期求值，因此分别在汇编阶段失败（预期行为）：

```powershell
python compiler.py examples/float_arith.c --entry main_ --run
# 未定义的符号: __addsf3（另有 __subsf3 / __mulsf3 / __divsf3 / __adddf3 等）

python compiler.py examples/float_compare.c --entry main_ --run
# 未定义的符号: __nesf2（另有 __eqsf2 / __ltsf2 / __lesf2 / __gtsf2 / __gesf2 等）

python compiler.py examples/float_convert.c --entry main_ --run
# 未定义的符号: __floatsisf（另有 __fixsfsi / __extendsfdf2 / __truncdfsf2 等）
```

每个文件头部都记录了「若补齐软浮点运行时」的完整期望输出，便于将来接入后直接验收。

## 容量边界（`boundary_*`）

### boundary_bigarray.c —— 工作区容量

100 个 `int` 的局部数组占 400 字节。默认 256 字节工作区下编译器会在 stage2
静态报错（这是预期行为，不会静默生成错码）；放宽到 1024 字节后可运行：

```powershell
python compiler.py examples/boundary_bigarray.c --entry main_ --run
# 预期失败：LowerError: 写地址 ... 不在可访问的映射中

python compiler.py examples/boundary_bigarray.c --entry main_ --ram-bytes 1024 --run
# array_count=100 sum=4950
```

### boundary_stack.c —— 递归栈深度

栈帧约 32 字节。默认 256 字节工作区下深度 1..4 可输出深度和；深度 5 起
会超出栈容量破坏运行状态，此时请限制步数或增大 RAM：

```powershell
'4' | python compiler.py examples/boundary_stack.c --entry main_ --run
# depth=4 sum=10 expected=10

# 超出容量时的安全观察方式（被 --max-steps 中止，退出码 3）：
'6' | python compiler.py examples/boundary_stack.c --entry main_ --max-steps 1000000000 --run
```

### boundary_stack_deep.c —— 大栈帧边界

每层 `sumto` 栈帧约 80 字节。默认 256 字节工作区下深度 1 可输出深度和，
深度 2 起越界；用 `--ram-bytes 1024` 时深度 3 可运行：

```powershell
python compiler.py examples/boundary_stack_deep.c --entry main_ --run
# depth=1 sum=1 expected=1（无输入默认深度 1）

'3' | python compiler.py examples/boundary_stack_deep.c --entry main_ --ram-bytes 1024 --run
# depth=3 sum=6 expected=6
```

## 真实程序与 MD5 内核（`md5*`）

### md5.c —— 完整 MD5

入口为 `_start`（默认入口，不需要 `--entry main_`），输入一行并输出小写十六进制
摘要：

```powershell
'abc' | python compiler.py examples/md5.c --run
# 900150983cd24fb0d6963f7d28e17f72
```

压缩后 `.bfc` 约 161 KB，对应 BF 文本约 76 MB、输入 `abc` 约 558 亿步。

### md5_core.c —— MD5 压缩函数内核

只包含单块压缩函数、不做 IO，用于观察 gcc 生成的指令与栈需求；运行无输出。

```powershell
python compiler.py examples/md5_core.c --entry main_ --run
```

## Linux 系统调用（`linux_*`，需 `--linux-syscalls`）

以下示例使用 [linux_syscall.h](linux_syscall.h) 的原始 Linux RV32 系统调用
包装，并在宿主运行器 `--linux-syscalls` 模式下执行。支持范围与协议见
[SYSCALLS.md](../SYSCALLS.md)。

### linux_files.c —— 文件写入后读回

在当前工作目录创建/覆盖 `bfvmn_syscall_example.txt`，写入一行文字再读回 stdout：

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
`set_tid_address`、`clock_gettime`（实时/单调）、`clock_getres`、`gettimeofday`、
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
执行 `bind`、`listen`、`connect`、`accept4` 和收发；UDP 示例查询端口和来源地址。
消息示例使用两个 `iovec` 演示 `sendmsg` 的合并与 `recvmsg` 的分散写入。
示例自动选择空闲端口，可直接运行：

```powershell
python compiler.py examples/linux_socketpair.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_tcp.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_udp.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_message.c --entry main_ --linux-syscalls --run
```

输出示例为 `socketpair: received=ping eof_after_shutdown=1`、
`tcp: port=xxxxx payload=ping family=inet`、
`udp: port=xxxxx payload=data source_family=inet` 和
`message: first=ab second=cdef total=6`。

每次传输最多 4096 字节；消息最多包含 16 个 `iovec`，不支持辅助控制数据。
Windows 上本地 socket 对通过回环连接模拟。详见 [SYSCALLS.md](../SYSCALLS.md)。

### linux_http.c —— 本地 HTTP 服务

监听 `127.0.0.1:8080`，逐个接受请求并返回 UTF-8 HTML：`<h1>Hello World！</h1>`。
每个响应后关闭连接；按 Ctrl+C 停止服务。

```powershell
python compiler.py examples/linux_http.c --entry main_ --linux-syscalls --run
```

浏览器访问 [http://127.0.0.1:8080/](http://127.0.0.1:8080/)。

### linux_https.c —— 在 Brainfuck 客体中发起 HTTPS GET

构建脚本把 BearSSL 和客户端链接为 RV32IM，然后沿项目的 stage1 后端生成 `.bfc`。
客体通过现有 Linux RV32 `socket`、`connect`、`sendto` 和 `read` 调用访问 TCP，
并使用宿主提供的系统时间和随机字节。TLS 握手、证书链和域名校验、HTTP 请求和响应处理均在客体执行。

准备 BearSSL 0.6 源码、目标 IPv4 地址及对应的 DER 根证书。构建时填写 DNS 名称，
程序用它发送 SNI、验证证书及设置 HTTP `Host`。这是编译时指定目标的 HTTP/1.0 GET 客户端。

```powershell
python stage0/build.py
$address = Resolve-DnsName www.bearssl.org -Type A |
    Where-Object IPAddress | Select-Object -First 1 -ExpandProperty IPAddress
Invoke-WebRequest https://letsencrypt.org/certs/isrgrootx1.der -OutFile build/isrgrootx1.der
python examples/build_linux_https.py path/to/bearssl-0.6 www.bearssl.org $address build/isrgrootx1.der
.\build\bf_run.exe --linux-syscalls --quiet build/https.bfc
```

可用 `--port` 和 `--path` 指定端口和请求路径。输出包含状态行、响应头和二进制正文。
响应通过 `Content-Length` 或 TLS 的认证关闭定界。HTTP 重定向作为响应返回。
示例运行耗时主要取决于客体执行 TLS 所需的运算。
建议使用当前源码构建 runner，较大的 `.bfc` 会分块解压并解析。
不要在客体里给这类连接设置很短的真实时间 socket 超时：Brainfuck 中的证书验证和
密钥交换可能需要数分钟，过短的 `SO_RCVTIMEO` 会在协议本身仍然正确时中断握手。

本地端到端测试使用 Python `cryptography` 临时签发证书。将 `BFVMN_BEARSSL` 设为
BearSSL 源码路径后运行 `python tests/test_linux_https.py`。

`examples/run_guest_https.py` 启动本地 TLS 1.2 测试服务器、运行客体并核对完整响应。
客户端通过 stdout 报告信任锚、证书链、RSA/ECDSA 验签、EC 点乘、连接、TLS 握手、
请求发送和响应完成等阶段；每个耗时密码运算只在开始和结束各输出一行，避免逐轮输出
拖慢客体。失败时还会打印 BearSSL 错误码，运行脚本会把这些调试行加 `guest:` 前缀显示。
构建时可用 `--rsa-progress N` 控制 RSA 验签内部进度：每完成 N 个 RSA 指数窗口输出
一行，默认 `1` 为每个窗口都输出；设为 `0` 则只保留验签开始/结束。该选项只适用于使用
BearSSL 默认 i15 RSA 实现的构建，会增加相应输出开销。
使用本地已经准备好的 BearSSL 源码和测试证书可一键重建并运行：

```powershell
python examples/run_guest_https.py --rebuild
```

运行已有的成功产物而不重建：

```powershell
python examples/run_guest_https.py
```

### https_client.c —— 原生 TCP socket 客户端

这是独立的原生示例。客户端解析域名后调用 `socket` 和 `connect`，通过 `send` 和
`recv` 给 BearSSL 提供 TCP 字节流。BearSSL 在进程内完成 TLS 1.2、SNI 和证书验证。
BF 运行器及其系统调用协议无需改动。

下载并解包 [BearSSL 0.6 源码](https://bearssl.org/bearssl-0.6.tar.gz)，准备目标网站
信任链对应的 DER 根证书。在 Windows 的 Visual Studio 开发者 PowerShell 里运行：

```powershell
$env:BFVMN_CC = 'cl'
python examples/build_https.py path/to/bearssl-0.6
Invoke-WebRequest https://letsencrypt.org/certs/isrgrootx1.der -OutFile build/isrgrootx1.der
.\build\https_client.exe www.bearssl.org / build/isrgrootx1.der
```

Linux 上用 GCC 运行同一构建命令，生成 `build/https_client`。参数依次为域名、以 `/`
开头的请求路径、DER 根证书文件和可选端口，端口默认 443。若手上是 PEM 根证书，可用
`openssl x509 -in root.pem -outform DER -out root.der` 转换。

客户端发送 HTTP/1.0 GET，将响应状态行、头部和二进制正文写入 stdout。HTTP 重定向
通过原始状态码和 `Location` 返回。客户端根据 `Content-Length` 或经过 TLS 认证的关闭
确认正文读取完毕。证书验证失败、响应截断或传输失败均返回非零退出码。

## 公共头文件

Linux 系统调用示例见上面的 `linux_*.c`；编译方法、支持范围与协议见
[SYSCALLS.md](../SYSCALLS.md)。

`linux_syscall.h` 提供 Linux RV32 系统调用的 C 包装、结构体（`linux_stat64`、
`linux_dirent64`、`linux_utsname`、`linux_timespec` 等）与常量；`linux_demo.h`
是示例使用的极简输出/校验辅助头文件。

`vm_stdio.h` 提供精简的字节输入输出：`vm_getbyte()` / `vm_putbyte()` 通过
`ecall` 实现，`printf()` 支持普通文本、`%%`、`%s`、`%c`（不支持数值格式化）。
使用 `--linux-syscalls` 编译时，头文件自动改用 Linux `read` / `write`。
