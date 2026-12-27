# spike_rv32sim 原生运行与 BF 编译

[English](SPIKE.md)

[`sim/spike_rv32sim.c`](../sim/spike_rv32sim.c) 是 BF 路线使用的
freestanding RV32IMA 模拟器。先构建宿主程序，可以在把同一份源码编译为
Brainfuck 前检查内核、DTB 和 console 模型。

## 原生 shell 运行

宿主构建使用 `fread` 读取内核和 DTB。不提供 `--input` 时，模拟器会把模拟
UART 连接到宿主终端。终端会切换到逐字节模式，由 ash 负责回显和行编辑。在
Windows 上，来自宿主终端或 BF Linux syscall console 输入的 Backspace（`0x08`）
会在模拟器内部转换为 DEL（`0x7f`），以匹配 guest tty 的默认 `VERASE`：

```bash
gcc -O2 -Wall -Wextra -DSPIKE_HOST \
  examples/linux_kernel/sim/spike_rv32sim.c -o /tmp/spike_rv32sim_host

/tmp/spike_rv32sim_host \
  examples/linux_kernel/build/phase0/vmlinux.sim.bin \
  examples/linux_kernel/build/phase0/virt4m.dtb \
  --interactive
```

`spike_rv32sim` 使用 4 MiB 的 `virt4m.dtb`。可以用 `--input FILE` 提供脚本
输入。脚本或终端输入都会等到模拟器看到 BusyBox ash 写出第一个 `# ` 提示符后
才发送。原生输出随后包含 `Run /init as init process`、ash banner、命令回显
以及 `pwd` 输出的 `/`。

默认运行没有指令超时。guest 写入结构化退出 mailbox 后模拟器返回。需要诊断
限制时使用 `--max-steps N`，值为零保持默认的无限运行。

`spike: guest steps=...` 行每隔 `SPIKE_PROGRESS_STEPS` 条 guest 指令输出一次
（宿主构建为 10,000,000，BF 构建为 10,000）。`--progress-steps N` 设置间隔，
`--no-progress`（或 `--progress-steps 0`）关闭周期输出；加载日志和最终停止
报告不受影响。

当前 `virt4m.dtb` 把测试设备映射在 `0x00100000`。Linux syscon 关机会在偏移
0 写入 `0x5555`，重启会在同一偏移写入 `0x7777`。panic 通知器会在偏移 4
写入 `0x42465001`。模拟器记录第一个匹配写入，并报告 PC、特权级和 mtime。
宿主报告格式如下：

```text
[spike_rv32sim] stopped after N instructions
reason=kernel panic
code=42465001
mmio=00100004
pc=...
priv=...
mtime=...
```

UART 输出仍然显示在 stdout，不会改变协议停止状态。BF 构建在 `spike: stopped`
行中输出相同字段。`--max-steps` 仍是诊断限制，并报告为
`reason=instruction limit`。没有启用 `CONFIG_BFVMN_SPIKE_EXIT` 的内核不会生成
panic mailbox 写入。

该模拟器的完整原生冒烟测试为：

```bash
bash examples/linux_kernel/scripts/test/test_spike.sh
```

脚本使用 `-DSPIKE_HOST` 编译，启动 shell 镜像，检查 `pwd` 和 `true`，然后发送
`exit`。PID 1 退出会调用 panic 通知器并写入 mailbox，测试在此结束，不依赖
指令超时。`test_spike_poweroff.sh` 和 `test_spike_reboot.sh` 分别验证关机与
重启写入，它们的输入使用 `exec poweroff -f` 和 `exec reboot -f`：该 nommu 内核
中 fork 子进程与父进程共享内存，BusyBox applet 已构建为 NOFORK，因此都在 shell
进程内执行。构建脚本还修改了 `halt.c`，让 `poweroff`/`reboot` 直接调用 reboot
系统调用，因为 PID 1 是 shell 而不是 BusyBox init，所以带不带 `-f` 都能触发
syscon 驱动完成 mailbox 写入。三个封装脚本都用 `timeout` 运行模拟器，退出路径
失效时会失败而不是挂起。

## BF 编译

使用 Linux syscall transport 编译模拟器：

```bash
python compiler.py examples/linux_kernel/sim/spike_rv32sim.c \
  -o examples/linux_kernel/build/phase0/spike_rv32sim_linux.bfc \
  --arch rv32im --ram-bytes 4096 --linux-syscalls
```

`--linux-syscalls` 让 BF 程序通过 `openat`、`read` 和 `close` 加载内核与
DTB。启动 transport 还会提供模拟器使用的 guest `argv` 区域。需要运行测量
时，可以用 `--input` 把 console 输入文件传给运行器：

```bash
build/bfr.exe --linux-syscalls --jit --no-cache --quiet \
  --max-tape 134217728 \
  --input examples/linux_kernel/scripts/test/shell.input \
  examples/linux_kernel/build/phase0/spike_rv32sim_linux.bfc
```

BF 构建通过 `--` 之后的客体参数接收相同的进度选项，例如
`... spike_rv32sim_linux.bfc -- --no-progress` 或
`-- --progress-steps 1000000`。

本里程碑只执行 `.bfc` 编译作为 BF 侧检查，不用 BF 运行来验证 shell。提示符、
`pwd` 和 `true` 路径的验收使用原生运行。

## 输入与机器模型边界

宿主程序接受 `kernel.bin dtb` 或 `--hex input.hex`。`--input FILE` 提供脚本
console 字节，省略它时使用宿主终端。`--max-steps N` 是可选的诊断限制，默认
无限运行。`--progress-steps N` 和 `--no-progress` 控制周期 guest 进度报告；
BF 构建通过 `--` 之后的客体参数接收这两个选项。BF 构建从
`SPIKE_KERNEL_PATH` 和 `SPIKE_DTB_PATH` 指定的路径加载
内核和 DTB，再从 Linux syscall transport 读取 console 字节。模拟器把 fd 0 设为
非阻塞模式；宿主标准输入没有数据时运行器返回 `-EAGAIN`，因此 `--input FILE`
和交互式宿主标准输入都可以使用。

console 和 simulator 内核配置都打开了 `CONFIG_BFVMN_SPIKE_EXIT`。关闭该选项
时内核不会生成 panic mailbox 写入。

模型实现了该 nommu 镜像需要的 RV32IMA、M/U trap、CLINT、PLIC 和 8250 UART。
它不实现压缩指令、浮点执行、MMU、SMP、存储或网络。BusyBox 启用了
`CONFIG_FEATURE_SH_NOFORK` 并把启用的 applet 标记为 NOFORK，因此 `ls`、
`uname`、`whoami`、`echo`、`cat`、`sleep` 等命令都在 shell 进程内执行，不
创建子进程。需要 fork/exec 的外部二进制在当前 nommu 内核上不受支持。
