# Linux 系统调用

[English](SYSCALLS.md)

使用 `--linux-syscalls` 编译后，`ecall` 遵循 Linux RISC-V（asm-generic RV32）
约定：调用号在 `a7`，参数从 `a0` 开始，结果写回 `a0`，错误返回负的 Linux errno。
编译结果仍是标准 Brainfuck；`bfr --linux-syscalls` 解释它的输入输出协议。不指定
该选项时，原有的项目字节 I/O 约定保持不变。

编译器按调用号知道哪些参数指向客体缓冲区。它把缓冲区内容随请求发给宿主运行器；
运行器执行真正的文件、时间、随机数和网络操作，把返回数据写入 BF 输入流，编译器
再通过普通的映射内存写服务写回客体内存。宿主不直接访问客体内存。

## 客体启动参数

`bfr --linux-syscalls program.bfc -- arg1 arg2` 会为直接进入
`main_(int argc, char **argv)` 的程序提供初始参数。程序路径作为 `argv[0]`，`--`
之后的值依次作为 `argv[1]` 及后续元素，空指针结束 `argv`，同时也结束空的 `envp`
列表。客体自带 `_start` 入口时，同样的指针会通过初始栈提供。

编译器在第一个客体代码块之前发出私有启动请求。请求帧为 `RS "BFSC_INIT" LF`，其中
`RS` 是字节 `0x1e`。运行器回复二进制 `BFI1` 头、一个小端 `argc`，以及每个参数的
小端长度和参数字节。启动序列会消费该请求，它与 Linux `ecall` 调用号相互独立。

运行器最多接受总计 61 个参数，参数字符串（含结尾 NUL）合计最多 4096 字节。启动区
与普通客体 RAM 一起映射，后续系统调用仍可访问这段内存。

## 使用

```powershell
python compiler.py examples/linux_files.c --entry main_ --linux-syscalls --run
'hello' | python compiler.py examples/linux_echo.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_fs.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_dir.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_pipe.c --entry main_ --linux-syscalls --run
python compiler.py examples/linux_sysinfo.c --entry main_ --linux-syscalls --run
```

`--run` 会自动启用运行器选项。单独运行编译产物：

```powershell
python compiler.py examples/linux_echo.c --entry main_ --linux-syscalls -o build/echo.bfc
build/bfr.exe --linux-syscalls build/echo.bfc
```

调试协议时加 `--trace-syscalls`：

```powershell
build/bfr.exe --linux-syscalls --trace-syscalls build/echo.bfc
```

跟踪信息写到 stderr，即使启用 `--quiet` 也输出。每次调用显示原始请求（控制字节
以 `\xNN` 转义）、调用名及参数、返回值和回复字节。`BFSC_INIT` 的回复行除字节数和
回复的十六进制字节外，还会解码出 `argc` 和带引号的 `argv` 各项。退出调用不返回；
请求在可能阻塞的读操作前显示。`--trace-syscalls` 需要同时指定 `--linux-syscalls`。

所有包装函数、结构体和常量都在 [examples/linux_syscall.h](examples/linux_syscall.h)。
本项目使用 freestanding 编译，标准库和启动代码由程序自行提供。使用
`--linux-syscalls` 时，[vm_stdio.h](examples/vm_stdio.h) 自动通过 Linux `read` /
`write` 实现字节输入输出；不加该选项时使用原来的 VM 字节调用。直接调用 GCC 时
可用 `-DBFVMN_LINUX_SYSCALLS=1` 选择 Linux 版本。

## 支持范围

调用号、结构体布局与标志遵循 Linux `asm-generic` RV32 ABI。单个读写 / 复制缓冲区
上限为 4096 字节，超长请求按短读 / 短写处理；路径最长 4095 字节；虚拟文件描述符
范围 0 到 255。每次调用最多携带两个输入缓冲区和一个输出缓冲区。

### 文件与描述符

| 调用 | 行为 |
| --- | --- |
| `openat` (56) | `AT_FDCWD` 或有效目录 fd；读写 / 创建 / 独占 / 截断 / 追加 / 目录等标志 |
| `close` (57) | 关闭虚拟 fd，包括 0/1/2；关闭后最小可用 fd 可复用 |
| `read` (63) / `write` (64) | 文件、管道及 fd 0/1/2；保留二进制数据；非法缓冲区返回 `-EFAULT` |
| `pread64` (67) / `pwrite64` (68) | 带 64 位偏移的定位读写，不改变文件位置 |
| `llseek` (62) | RV32 的 `_llseek(fd, off_hi, off_lo, &result, whence)`，结果写回客体内存 |
| `fstat` (80) / `newfstatat` (79) | 填充 104 字节 `linux_stat64`（asm-generic 32 位布局） |
| `faccessat` (48) / `faccessat2` (439) | 存在性与读写执行权限检查 |
| `getcwd` (17) / `chdir` (49) / `fchdir` (50) | 查询 / 切换当前目录；`fchdir` 使用打开的目录 fd |
| `mkdirat` (34) / `unlinkat` (35) | 创建 / 删除目录和文件；`AT_REMOVEDIR` 删除空目录 |
| `renameat` (38) / `renameat2` (276) | 重命名；`RENAME_NOREPLACE` 检查目标是否存在 |
| `linkat` (37) / `symlinkat` (36) / `readlinkat` (78) | 硬链接 / 符号链接的创建与读取（Windows 上取决于宿主与权限） |
| `dup` (23) / `dup3` (24) / `fcntl` (25) | 复制 / 重定向描述符；`F_DUPFD`、`F_DUPFD_CLOEXEC`、`F_GETFD`、`F_SETFD`、`F_GETFL`、`F_SETFL` |
| `pipe2` (59) | 创建管道，返回两个 fd 到 8 字节缓冲区；接受 `O_CLOEXEC`/`O_NONBLOCK` |
| `getdents64` (61) | 按 `linux_dirent64` 格式返回目录项（含 `.` 与 `..`） |
| `fsync` (82) / `fdatasync` (83) / `sync` (81) | 刷写宿主文件 |
| `ftruncate` (46) / `truncate` (45) | 按 64 位长度截断打开文件或路径对应文件 |
| `fchmod` (52) / `fchmodat` (53) / `fchmodat2` (452) | 修改权限位（Windows 只映射只读 / 读写属性） |
| `fchown` (55) / `fchownat` (54) | 调用宿主 `chown`；`-1` 表示不修改；Windows 只支持“不修改” |
| `umask` (166) | 每次运行独立的 umask 状态，影响创建文件时的写权限位 |
| `ioctl` (29) | 校验 fd 后返回 `-ENOTTY` |

### 时间、随机数与系统信息

| 调用 | 行为 |
| --- | --- |
| `nanosleep` (101) | 睡眠 `linux_timespec`（RV32 旧式 8 字节：`tv_sec`、`tv_nsec`） |
| `clock_gettime` (113) / `clock_getres` (114) | 实时 / 单调等时钟；`clock_getres` 允许 NULL 缓冲区 |
| `gettimeofday` (169) | 返回 8 字节 `linux_timeval` |
| `getrandom` (278) | 从宿主随机源填充最多 4096 字节，标志 `0..7`；宿主随机源失败时返回 `-EIO` |
| `uname` (160) | 填充 390 字节 `linux_utsname`（`Linux` / `riscv32` 等） |
| `getpid` (172) / `getppid` (173) / `getuid` (174) / `geteuid` (175) / `getgid` (176) / `getegid` (177) / `gettid` (178) | 宿主进程身份（Windows 上 uid/gid 为 0） |
| `set_tid_address` (96) / `sched_yield` (124) | 单线程语义的轻量实现 |
| `exit` (93) / `exit_group` (94) | 结束运行，低 8 位作为运行器退出码 |

### Socket

| 调用 | 行为 |
| --- | --- |
| `socket` (198) / `socketpair` (199) | 创建流 / 数据报 socket 或本地 socket 对；支持 `SOCK_NONBLOCK`、`SOCK_CLOEXEC` |
| `bind` (200) / `listen` (201) / `accept` (202) / `accept4` (242) / `connect` (203) | 绑定、监听、接受和连接；`accept4` 支持上述两个标志 |
| `getsockname` (204) / `getpeername` (205) | 返回地址，按传入 `socklen_t` 截断复制；长度写回实际地址长度 |
| `sendto` (206) / `recvfrom` (207) | 数据报或流传输；地址参数可为空。socket fd 也支持 `read`、`write`、`close`、`dup`、`dup3`、`fcntl` |
| `setsockopt` (208) / `getsockopt` (209) | 常用 `SOL_SOCKET` 选项、`TCP_NODELAY`、`IPV6_V6ONLY`；不支持的选项返回 `-ENOPROTOOPT` |
| `shutdown` (210) | 关闭接收、发送或双向传输 |
| `sendmsg` (211) / `recvmsg` (212) | 带地址和多个 `iovec` 的消息，最多 16 个，每次最多 4096 字节 |

支持 IPv4、IPv6 和 POSIX 宿主上的 Unix 地址。Windows 上 `socketpair(AF_UNIX, …)`
使用回环连接模拟；不支持有名称的 Unix socket。辅助控制数据（如 `SCM_RIGHTS`）
不传输：发送非空控制区返回 `-EOPNOTSUPP`，接收时丢弃控制区并按宿主结果设置
`MSG_CTRUNC`。宿主不支持的标志或选项返回错误。socket 操作可能阻塞，与宿主网络栈
及权限有关。不支持原始 socket。`sendmmsg` 和 `recvmmsg` 未实现，返回 `-ENOSYS`。

### 未实现（返回 `-ENOSYS`，通常为 `-38`）

进程创建与执行（`clone`/`fork`/`execve`/`wait4`）、动态内存（`mmap`/`brk`/
`munmap`/`mprotect`）、信号（`rt_sigaction` 等）、System V IPC、
`readv`/`writev`/`sendfile`/`splice`、`poll`/`select`/`epoll`、`futex`、
`memfd_create`、挂载与配额等。未知调用号统一返回 `-ENOSYS`。

### 限制与宿主差异

- 每次读写最多 4096 字节，调用方需要处理短读写。路径最多 4095 字节，fd 范围
  0 到 255。
- 系统调用缓冲区必须位于客体数据内存：RAM 工作区、可写数据 / BSS 或只读数据节
  （如字符串常量）。指向可执行代码节的指针按 `-EFAULT` 处理；代码字不进入系统
  调用缓冲区的 bank，以减小生成代码体积。
- 通过 `dup`/`dup3` 复制的目录 fd 可与 `fchdir` 及相对 `*at` 调用配合使用；
  相对路径基于目录 fd 记录的绝对路径解析。
- 权限、符号链接、硬链接、文件时间等行为遵循宿主文件系统。Windows 上 `fchown`
  返回 `-ENOSYS`，`fchmod` 只映射只读 / 读写属性，`symlinkat` 在无权限时可能返回
  负错误。
- 传入的路径由宿主运行器以自身权限和工作目录访问。

## BFSC2 传输格式

编译器为 `ecall` 生成一段共享引擎：按 `a7` 用二叉判定树选出调用号，填入少量元
数据单元，然后统一完成：校验 / 扫描输入缓冲区、校验输出缓冲区、发出请求、读取
返回值、把返回数据写回客体内存。缓冲区查表复用同一套分 bank 的映射字选择，只生成
固定几份，不随支持的调用数量线性膨胀。

请求格式：

```text
RS "BFSC2 " <nr><a0><a1><a2><a3><a4><a5> ":" [blob0] (":" [blob1]) LF
```

`RS` 是字节 `0x1e`；7 个字段各为 4 字节小端值的 8 个小写十六进制字符；`blob`
是字节数据的十六进制编码：路径不含结尾零，`write`/`pwrite64` 等传输入数据；
没有输入时冒号后为空；多个输入（如 `renameat` 的旧、新路径）用额外的 `:`
分隔。调用号不携带输入缓冲区长度，宿主按调用号确定期望的输入段数。

例如 fd 1 上的 `write(1, "hi\n", 3)` 发送为：

```text
\x1eBFSC2 00000040 00000001 00010000 00000003 00000000 00000000 00000000 :68690a\n
```

返回值 `00000003` 以 8 位大端十六进制文本返回；`read` 会追加冒号和读到的字节，
例如 `00000002 :6869`。

回复格式：

```text
<8 位十六进制结果> [ ":" <输出数据十六进制> ]
```

结果为 32 位二补码的大端十六进制文本。只有调用成功（结果 >= 0）且该调用有返回
缓冲区时才追加冒号和输出字节：固定结构按声明长度发送（如 stat 104 字节）；可变
长度（`read`/`pread64`/`readlinkat`/`getcwd`/`getdents64`/`getrandom`）按结果值
字节数发送；返回 0 时发送冒号但不带字节。`exit`/`exit_group` 不回复。启用
`--linux-syscalls` 时 `RS` 保留为请求起始字节，普通非协议输出直接转发。运行器
不需要扩展 BF 指令集。

Socket 的 `accept`、地址查询、`recvfrom` 和 `getsockopt` 发送 4 字节输入
`socklen_t`；回复先给出 4 字节实际长度，再给出容量内的地址或选项字节。
`recvfrom` 在地址之后附加数据。`sendmsg` 把地址和 `iovec` 数据展平为两个输入段；
`recvmsg` 的回复依次为实际地址长度、消息标志、地址和数据，编译器把数据分散写回
客体的 `iovec`。消息帧中的 `a3`、`a4`、`a5` 分别携带数据容量、地址容量和地址
是否存在；这些字段由编译器根据客体 `msghdr` 生成。

运行器同时接受 **BFSC1** 帧（`RS "BFSC1 " nr a0 a2 a3 ":" payload LF`，回复为
8 位结果，仅 `read` 附带原始十六进制数据），用于手工协议调试和既有测试。编译器
只发出 BFSC2。

## 示例

- [linux_files.c](examples/linux_files.c)：`openat`/`write`/`read`/`close` 基础文件读写。
- [linux_echo.c](examples/linux_echo.c)：`read`/`write` 回显标准输入直到 EOF。
- [linux_fs.c](examples/linux_fs.c)：目录、`fstat`/`newfstatat`、`llseek`、
  `pread64`/`pwrite64`、`ftruncate`、`fsync`、`fchmodat`、`linkat`/`renameat2`、
  `symlinkat`/`readlinkat`、`chdir`/`fchdir`/`getcwd` 与清理。
- [linux_dir.c](examples/linux_dir.c)：`mkdirat`、`openat(O_DIRECTORY)`、
  `getdents64`、`unlinkat`、`fchdir` 与空目录删除。
- [linux_pipe.c](examples/linux_pipe.c)：`pipe2`、`dup`、`dup3` 重定向 stdout、
  `fcntl` 描述符标志与 `fsync`。
- [linux_sysinfo.c](examples/linux_sysinfo.c)：`uname`、进程 / 用户 ID、
  `clock_gettime`/`clock_getres`/`gettimeofday`/`nanosleep`、`getrandom`、
  `umask`、`ioctl`、`sched_yield` 与 `exit_group`。
- [linux_socketpair.c](examples/linux_socketpair.c)：本地流、读写和关闭发送端。
- [linux_tcp.c](examples/linux_tcp.c)：回环 TCP 的绑定、连接、接受和收发。
- [linux_udp.c](examples/linux_udp.c)：回环 UDP 数据报与来源地址。
- [linux_message.c](examples/linux_message.c)：多缓冲区消息的发送和接收。

[linux_demo.h](examples/linux_demo.h) 提供极简输出 / 断言辅助函数，不含 64 位
除法，避免依赖 libgcc。

## 参考

调用号及标志依据
[Linux asm-generic syscall 表](https://github.com/torvalds/linux/blob/master/include/uapi/asm-generic/unistd.h)、
[Linux socket 选项](https://github.com/torvalds/linux/blob/master/include/uapi/asm-generic/socket.h)、
[Linux open 标志](https://github.com/torvalds/linux/blob/master/include/uapi/asm-generic/fcntl.h) 与
[asm-generic stat 布局](https://github.com/torvalds/linux/blob/master/include/uapi/asm-generic/stat.h)。
