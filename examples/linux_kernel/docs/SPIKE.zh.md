# spike_rv32sim 原生运行与 BF 耗时实测

[English](SPIKE.md)

[RV32IMA 模拟器](../sim/spike_rv32sim.c) 的原生构建和 Brainfuck 构建使用相同的
内核镜像与 DTB。原生运行提供启动里程碑。BF 运行核对前 22,300,000 条客体指令的
控制台输出和机器状态，覆盖 `uname -a` 的输出。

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

执行 120,000,000 条客体指令的输出包含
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

模拟器编译得到 1,043,289 字节的 `.bfc`，包含 5,141,217,182 条 BF 指令。编译器把
字面量安排在靠近磁带起点的位置，用五级步长处理客体 RAM 的 24 位字下标。
详见[降低成本模型](../../../LOWERING.zh.md)。

模拟器在取指循环中用局部变量保存当前 PC，按下一次定时器状态变化、进度报告和
执行上限中最早的时点设置倒计时。到达边界时，将经过的时钟周期累加到 `mtime` 和
启用的 CPU 计数器。MMIO 和 SYSTEM 指令在访问设备或 CSR 状态前先结算已执行的
指令，并在下一次取指前重新检查中断。例如，写 CSR 禁用 `mcycle` 时，该设置从
本条指令开始生效，之前执行的指令按原来的设置计数。

## BF 启动耗时

以下为 Windows x86-64 release 构建的一次实测，使用 JIT 并禁用磁盘缓存。宿主在
启动 `bfr` 前开始计时，按从标准输出读到完整行的时刻记录耗时。编译单独耗时
20.68 秒。模拟器加载时每 64 KiB 报告一次，进入客体后每 10,000 条指令报告一次。
一个客体步对应 Spike 执行的一条 RV32 指令。运行器的 `--max-steps` 按 BF 指令
计数，并会选择解释器。

| 观察到的输出 | 从启动起的耗时（秒） |
| --- | ---: |
| 内核和 DTB 加载完成后的 `spike: starting guest` | 9.190 |
| `spike: guest steps=100000` | 10.077 |
| 第 430,000 条指令的进度报告所在行出现 `Linux version 6.12.0` | 12.704 |
| `spike: guest steps=500000` | 13.333 |
| `Run /init as init process` | 183.645 |
| `Linux (none) 6.12.0 ... riscv32` | 192.616 |
| PID 1 退出后触发 panic | 192.712 |
| `spike: guest steps=22300000` | 192.829 |

默认构建与一个限步构建在同一台机器上并行复测。表中记录默认构建，计时在收到第
22,300,000 步报告时停止。从 `starting guest` 开始算，平均速度为
`22,300,000 / (192.8292 - 9.1903)`，即**每秒 121,434 条客体指令**。默认执行预算
为 120,000,000 条指令，包含 PID 1 退出后的空闲循环。

在独立的限步构建中，将 `MAX_GUEST_STEPS` 设为 `22300000u` 后重新编译，运行时
加 `--stats-json`。模拟器报告停止状态后正常返回 0。运行器记录的速度为每秒约
`2.835e+15` 个等效 BF 步，包含文件加载期间执行的 BF 指令。

对照运行时，把原生构建的 `SPIKE_PROGRESS_STEPS` 设为 `10000u`，执行预算设为
`22300000`。两端 2,230 次报告的步数、PC、特权级和 `mtime` 全部一致，末次状态为
`pc=800ca558 priv=3 mtime=000000000154c64d`。进度报告可能插入 UART 行中间。
移除 `spike:` 报告及其行尾，再还原 Windows C 运行库对原生标准输出的换行转换后，
两端 UART 的 3,003 字节逐字节一致。
