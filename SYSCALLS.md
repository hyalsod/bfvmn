# Linux 系统调用

使用 `--linux-syscalls` 编译后，`ecall` 使用 Linux RISC-V 约定：调用号放在
`a7`，参数放在 `a0` 起的寄存器中，结果写回 `a0`。错误返回负的 Linux errno。
编译结果仍是标准 Brainfuck；`bf_run --linux-syscalls` 解释它的输入输出协议。
不指定此选项时，原有的项目字节 I/O 约定保持不变。

## 使用

```powershell
python compiler.py examples/linux_files.c --entry main_ --linux-syscalls --run
'hello' | python compiler.py examples/linux_echo.c --entry main_ --linux-syscalls --run
```

第一个示例会在**当前工作目录**创建或覆盖 `bfvmn_syscall_example.txt`。
`--run` 自动启用运行器选项。单独运行编译产物时：

```powershell
python compiler.py examples/linux_echo.c --entry main_ --linux-syscalls -o build/echo.bfc
build/bf_run.exe --linux-syscalls build/echo.bfc
```

调试协议时添加 `--trace-syscalls`：

```powershell
build/bf_run.exe --linux-syscalls --trace-syscalls build/echo.bfc
```

跟踪信息写到标准错误，即使启用 `--quiet` 也会输出。每次调用显示原始 BFSC1
请求（控制字节以 `\xNN` 转义）、调用名及参数、返回值和回复的十六进制内容。
退出调用不会返回；请求在可能阻塞的读操作前就会显示。可用 `2>trace.log` 保存。

若只想查看协议，运行时省略 `--linux-syscalls`：

```powershell
build/bf_run.exe build/echo.bfc
```

运行器会先显示 BFSC1 请求，再等待输入。以回显示例为例，可输入
`00000000` 并回车，模拟 `read` 返回 EOF；随后会看到退出请求。
真实运行请启用 `--linux-syscalls`，由运行器生成应答。

可包含 [examples/linux_syscall.h](examples/linux_syscall.h) 使用原始调用包装函数。
本项目使用 freestanding 编译；标准库和启动代码需由程序自行提供。
使用 `--linux-syscalls` 时，[vm_stdio.h](examples/vm_stdio.h) 会自动通过 Linux
`read` / `write` 实现字节输入输出；不加该选项时使用原来的 VM 字节调用。
如绕过 `compiler.py` 单独调用 GCC，可用 `-DBFVMN_LINUX_SYSCALLS=1` 选择 Linux 版本。

## 支持范围

| Linux RV32 调用 | 行为 |
| --- | --- |
| `openat` (56) | 支持 `AT_FDCWD`，UTF-8 路径，读写、创建、独占、截断、追加标志 |
| `close` (57) | 关闭虚拟文件描述符 |
| `read` (63)、`write` (64) | 支持文件及描述符 0、1、2；保留二进制数据 |
| `exit` (93)、`exit_group` (94) | 结束运行，低 8 位作为运行器退出码 |
| `getpid` (172) | 返回宿主运行器的进程号 |

每次读写最多 4096 字节，调用方应处理短读写。路径最多 4095 字节，
文件描述符范围为 0 到 255。未知调用返回 `-ENOSYS`，无效的缓冲区返回
`-EFAULT`。Windows 上通过宿主文件 API 转换支持的标志和 errno；权限及文件
系统行为遵循宿主系统。目录文件描述符、进程创建和其他 Linux 调用尚未实现。
传入的文件路径由宿主运行器访问，使用宿主进程的权限和工作目录。

## BFSC1 传输

编译器将一次 `ecall` 切分为共享服务：先检查并复制客体内存，再用 `.` 输出
请求，用 `,` 读取结果。请求格式如下：

```text
RS BFSC1<空格><nr><a0><a2><a3>:<payload><LF>
```

`RS` 是字节 `0x1e`；四个字段各为 4 字节小端值的 8 个小写十六进制字符。
`payload` 为字节数据的十六进制编码：`write` 传数据，`openat` 传不含结尾零的
路径，其他调用为空。客体地址不传给宿主。返回值经 BF 输入通道传入：8 个大端
十六进制数字，随后仅 `read` 成功时附上数据的十六进制编码。`exit` 不返回。
启用该模式时 `RS` 保留为请求起始字节；普通非协议输出会直接转发。
运行器不需要扩展 BF 指令集。未启用该模式的普通 BF 程序仍按原样输出协议文本。

调用号及标志依据 [Linux asm-generic syscall 表](https://github.com/torvalds/linux/blob/master/include/uapi/asm-generic/unistd.h)
和 [Linux open 标志](https://github.com/torvalds/linux/blob/master/include/uapi/asm-generic/fcntl.h)。
