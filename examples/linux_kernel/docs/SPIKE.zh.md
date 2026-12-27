# spike_rv32sim 原生运行与 BF 耗时实测

[English](SPIKE.md)

[RV32IMA 模拟器](../sim/spike_rv32sim.c) 的原生构建和 Brainfuck 构建使用相同的
内核镜像与 DTB。原生运行提供启动里程碑。BF 实测覆盖文件加载和最初的
500,000 条 guest 指令。

## 原生构建与运行

原生构建使用 host 文件加载（`fread`）和参考 RV32IMA 机器模型：

```bash
gcc -O2 -Wall -Wextra -DSPIKE_HOST \
  examples/linux_kernel/sim/spike_rv32sim.c -o /tmp/spike_rv32sim_host.exe

/tmp/spike_rv32sim_host.exe \
  examples/linux_kernel/build/phase0/vmlinux.sim.bin \
  examples/linux_kernel/build/phase0/virt4m.dtb 120000000
```

输入大小：

- 内核镜像 `vmlinux.sim.bin`：1,316,284 字节；
- DTB `virt4m.dtb`：5,036 字节。

运行 120,000,000 条 guest 指令耗时约 1.06 秒，输出包含完整启动日志、
`Run /init as init process`、`uname` 行（`Linux (none) 6.12.0 ... riscv32`），
以及 PID 1 退出后的预期
`Kernel panic - not syncing: Attempted to kill init!`。

## 加载开销与启动里程碑

原生版本在进入 `run_guest()` 之前通过 host `fread` 加载内核和 DTB，
因此加载本身消耗 **0 条 guest/spike 指令**，guest 直接从 `0x80000000`
开始执行。

实测 guest 指令里程碑（对该镜像和 DTB 是确定值）：

| 里程碑 | guest 指令数 |
| --- | ---: |
| 第一条内核控制台输出（`Linux version ...`） | 427,332 |
| `Run /init as init process` | 21,376,269 |
| `Linux (none) 6.12.0 ... riscv32`（`uname` 输出） | 22,270,640 |
| `Kernel panic - not syncing: Attempted to kill init!` | 22,284,533 |
| 固定预算停止（空闲循环，`pc=800ca0d0`） | 120,000,000 |

在 120,000,000 条指令上限停止时，状态为
`pc=800ca0d0 priv=3 mtime=0000000007278eed`。

## BF `--linux-syscalls` 构建

BF 构建可以通过 Linux 系统调用（`openat`/`read`/`close`）直接读取这两个
文件，而不需要 ASCII 十六进制输入流：

```bash
python compiler.py examples/linux_kernel/sim/spike_rv32sim.c \
  -o examples/linux_kernel/build/phase0/spike_rv32sim_linux.bfc \
  --arch rv32im --ram-bytes 4096 --linux-syscalls

./build/bfr.exe --linux-syscalls --jit --no-cache --quiet --max-tape 134217728 examples/linux_kernel/build/phase0/spike_rv32sim_linux.bfc
```

模拟器编译得到 3,230,049 字节的 `.bfc`，包含 20,927,105,562 条 BF 指令。
连续的长距离指针移动占了解压后文本的很大一部分。模拟器每加载 64 KiB 输出一条
进度日志，进入 guest 后每执行 10,000 条指令输出一条进度日志。后者统计模拟器
执行的 RV32 指令。

## BF 启动和内核早期执行

以下为 Windows x86-64 release 构建的一次实测。C 编译完成后，宿主程序在启动
`bfr` 前开始计时，按从输出管道读到各行的时刻记录耗时。运行时使用 JIT，禁用磁盘
缓存，读到第 500,000 条指令的进度日志后停止。

| 首次观察到的输出 | 从启动起的耗时（秒） |
| --- | ---: |
| 内核和 DTB 加载完成后的 `spike: starting guest` | 37.870 |
| `spike: guest steps=100000` | 42.241 |
| 第 430,000 条指令的进度日志所在行出现 `Linux version 6.12.0` | 66.209 |
| `spike: guest steps=500000` | 71.409 |

从 guest 开始执行计，前 500,000 条指令用时 33.539 秒。执行速率随内核路径变化。
`/init`、`uname` 等后续里程碑对应的指令数见上面的原生运行表。
