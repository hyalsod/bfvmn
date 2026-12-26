# spike_rv32sim 原生运行与 BF 耗时估算

[English](SPIKE.md)

本文记录 `examples/linux_kernel/sim/spike_rv32sim.c` 使用 4 MiB Linux 镜像和
DTB 的原生运行结果、启动过程中的 guest 指令里程碑，以及 BF 编译的
`--linux-syscalls` 版本的粗略耗时估算。BF 编译的模拟器是目前启动 Linux
镜像的可行方案，直接降低内核仍处于实验阶段。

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

./stage0/bfr/target/release/bfr.exe --linux-syscalls \
  --max-tape 134217728 examples/linux_kernel/build/phase0/spike_rv32sim_linux.bfc
```

生成的 `.bfc` 约 3.1 MB。加载阶段每 64 KiB 输出一条进度日志，guest 执行阶段
每 10,000 条 guest 指令输出一条带 `spike:` 前缀的进度日志。BF 局部运行中，
加载 131,072 字节内核处于 `2e15` BF 步以内（运行 5.5 秒，bfr 解析约
32 秒）。按此推算加载完整内核加 DTB 约需 `2e16` BF 步，进入 guest 执行前
约需一分钟 BF 运行时间。

## BF 耗时估算

本次估算时，BF 运行已经执行了 150,000 条 guest 指令，距离启动约 6 分钟，
对应约 400 条 guest 指令/秒；下表按 400 条 guest 指令/秒这一保守速率计算。
如果持续速率接近 500 条 guest 指令/秒，把时间乘以 0.8 即可。

| 里程碑 | 从 guest 开始的总时间 | 从 150,000 步起的剩余时间 |
| --- | ---: | ---: |
| 第一条内核控制台输出（427,332） | 约 18 分钟 | 约 12 分钟 |
| `Run /init as init process`（21,376,269） | 约 14.8 小时 | 约 14.7 小时 |
| `uname` 输出（22,270,640） | 约 15.5 小时 | 约 15.4 小时 |
| 内核 panic（22,284,533） | 约 15.5 小时 | 约 15.4 小时 |
| 120,000,000 条指令预算 | 约 83 小时（3.5 天） | 约 83 小时 |

这些是估算值：guest 速率会随实际执行的内核路径变化，并且 BF 构建在第一条
guest 指令之前还有约 1.5 分钟的解析和加载时间。原生版本的 guest 指令数是
该内核镜像和 DTB 下的精确值。
