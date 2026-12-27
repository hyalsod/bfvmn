# Linux 内核移植（`examples/linux_kernel`）

[English](README.md)

本目录记录把真实 Linux 内核运行在 bfvmn 上的预研与接入工作。它先把 Linux 6.12
裁剪成 32 位 `!MMU` M 模式镜像，构建一个极小的软浮点 busybox 用户态，再用一个
小型 RV32IMA 机器模型启动它。

直接把整个内核降低为 Brainfuck 目前技术上难以做到：4 MiB 镜像会生成很大的
原生/BF 程序（约 19.0 MB 的 `.bfc`、61.6 亿条 BF 命令），优化器内存、运行时间以及
缺失的 trap/中断/特权级/用户态语义都阻碍完整启动。目前最可行的方案是使用
编译到 BF 的 RV32IMA 模拟器
（[`sim/spike_rv32sim.c`](sim/spike_rv32sim.c)），由它在 BF 目标上解释执行内核
镜像；同一模拟器的原生宿主构建用于在编译到 Brainfuck 前验证内核、DTB 和
console 模型。

initramfs 会把 BusyBox `ash` 作为 PID 1 启动。spike 模拟器把模拟的 8250
console 连接到宿主终端，看到第一个提示符后即可输入命令，也支持短脚本文件。
BusyBox 启用了 `CONFIG_FEATURE_SH_NOFORK` 并把启用的 applet 标记为 NOFORK，
因此 `ls`、`uname`、`whoami`、`echo`、`cat`、`sleep` 等命令都在 shell 进程内
执行，不创建子进程。默认运行会在 guest 写入结构化的 panic、关机、重启或 halt
事件时结束。当前冒烟测试运行 `pwd` 和 `true` applet，然后退出 shell：

```
Run /init as init process
BusyBox v1.36.1 (...) built-in shell (ash)
# pwd
true
/
exit
```

## 快速启动

以下命令都在仓库根目录执行。预构建的内核镜像和 DTB 位于
`examples/linux_kernel/build/phase0/vmlinux.sim.bin` 和
`examples/linux_kernel/build/phase0/virt4m.dtb`。如果这些文件不存在，请先用
[构建流程（WSL）](#构建流程wsl) 中的脚本重新生成。

### 1. 原生 spike 模拟器（快速）

宿主构建约一秒即可启动内核。它使用 4 MiB DTB，检查 ash 提示符、`pwd` 和
`true`，然后等待 PID 1 退出所产生的内核 panic：

```bash
bash examples/linux_kernel/scripts/test/test_spike.sh
```

也可以直接编译并运行：

```bash
gcc -O2 -Wall -Wextra -DSPIKE_HOST \
  examples/linux_kernel/sim/spike_rv32sim.c -o /tmp/spike_rv32sim_host
/tmp/spike_rv32sim_host examples/linux_kernel/build/phase0/vmlinux.sim.bin \
  examples/linux_kernel/build/phase0/virt4m.dtb \
  --input examples/linux_kernel/scripts/test/shell.input
```

要让模拟器连接实时终端，请省略 `--input`。可选的 `--max-steps N` 只用于
诊断限制，默认无限运行。`--progress-steps N` 设置 `spike: guest steps=...`
的输出间隔，`--no-progress` 关闭这些输出；BF 构建通过 `--` 之后的客体参数
接收这两个选项。

### spike 结构化退出协议

当前 `virt4m.dtb` 在 `0x00100000` 提供 `test@100000`。syscon 关机和重启驱动
分别在偏移 0 写入 `0x5555` 与 `0x7777`。模拟器还接受
`0x00100004` 处的 `0x42465001` panic mailbox 值，以及表示显式 halt 的
`0x42465002`。第一个匹配写入会停止 guest。宿主和 BF 报告都包含停止的
`reason`、`code`、`mmio` 地址、`pc`、特权级和 `mtime`。

UART 文本继续显示为日志，不会改变协议停止状态。console 和 simulator 内核
配置都会打开 `CONFIG_BFVMN_SPIKE_EXIT`，panic 通知器只执行一次 32 位写入，
不依赖 UART 输出或用户进程。

`test_spike_poweroff.sh` 和 `test_spike_reboot.sh` 验证 syscon mailbox 值。由于
该 nommu 内核中 fork 出的子进程与父进程共享内存，BusyBox 启用了
`CONFIG_FEATURE_SH_NOFORK` 并把启用的 applet 标记为 NOFORK，使 shell 在自身
进程内运行它们。构建脚本还会修改 `halt.c`，让 `poweroff`/`reboot` 直接调用
`reboot()`，因为 PID 1 是 shell 而不是 BusyBox init，所以带不带 `-f` 都能
关机或重启。输入脚本使用 `exec poweroff -f` 和 `exec reboot -f`，让 applet
替换 PID 1。

### 2. BF 编译的 spike 模拟器（当前可行的 BF 路线）

先把 freestanding 模拟器编译为 `.bfc`：

```bash
python compiler.py examples/linux_kernel/sim/spike_rv32sim.c \
  -o examples/linux_kernel/build/phase0/spike_rv32sim_linux.bfc \
  --arch rv32im --ram-bytes 4096 --linux-syscalls
```

BF 运行器可以通过 `--input` 接收同一份 console 脚本（Windows 使用
`build/bfr.exe`，WSL/Linux 使用 `stage0/bfr/target/release/bfr`）：

```bash
build/bfr.exe --linux-syscalls --jit --no-cache --quiet --max-tape 134217728 \
  --input examples/linux_kernel/scripts/test/shell.input \
  examples/linux_kernel/build/phase0/spike_rv32sim_linux.bfc
```

`--linux-syscalls` 让模拟器直接打开并读取内核和 DTB 文件，`spike:` 进度日志
会显示文件加载和 guest 执行进度。由于模拟器按当前工作目录解析内核和 DTB 路径，
所有命令都需要在仓库根目录执行。

在当前内核镜像、Windows 宿主和冷 JIT（`--jit --no-cache`，默认每 10,000 条
指令输出一次进度）条件下，使用包含 `uname` 和 `exit` 的输入文件实测：

| 事件 | 进程启动后耗时 | guest 指令数 |
|---|---:|---:|
| bfr 解析与优化 | 17.71s | - |
| 通过 Linux syscall 加载内核和 DTB | 20.60s | - |
| 内核第一条消息（`Linux version ...`） | 24.29s | 约 0.43M |
| shell 提示符 `# ` | 220.61s | 22.45M |
| `uname` 输出 `Linux` | 221.13s | 该命令约 20k |
| panic 并停止模拟器 | 221.46s | 22.53M |

本次运行执行了 `592,868,410,074,709,343` 条 BF 步骤，`run_seconds=203.68s`，
生成 `752` 个 JIT region 和 `8,379,049` 字节机器码；端到端 wall time 为
`221.47s`。guest 执行阶段平均约 11.2 万条 guest 指令/秒（约 8.9 µs/条），
另有约 20.6s 启动开销（bfr 解析 17.7s，内核/DTB 加载 2.8s）。`uname` 命令从
回显输入到输出约 0.27s，从提示符到输出约 0.52s。相同输入在原生宿主模拟器中
约需 0.13-0.19s。

## 目录结构

| 路径 | 用途 |
| --- | --- |
| [`docs/PLAN.zh.md`](docs/PLAN.zh.md) | 路线决策、约束与工作项 |
| [`docs/SPIKE.zh.md`](docs/SPIKE.zh.md) | spike 原生运行、启动里程碑与 BF 实测 |
| [`docs/reports/`](docs/reports) | Phase 0 ELF 统计、stage2 试跑与 spike 测量结果 |
| [`configs/minimal-nommu-rv32.config`](configs/minimal-nommu-rv32.config) | 最小内核配置，无 console/printk |
| [`configs/minimal-console-nommu-rv32.config`](configs/minimal-console-nommu-rv32.config) | 增加 8250 console、printk、TTY、initrd 与 flat/script 加载器 |
| [`configs/sim-nommu-rv32.config`](configs/sim-nommu-rv32.config) | console 配置加上内建命令行和内嵌 initramfs |
| [`patches/`](patches) | 静态 PIE 用户态需要的两处 `binfmt_flat` 修正 |
| [`scripts/build/`](scripts/build) | 内核、musl、busybox、initramfs 与 sim 镜像构建脚本 |
| [`scripts/tools/`](scripts/tools) | ELF/flat/输入辅助工具与 `libgcc_min.c` |
| [`scripts/experimental/`](scripts/experimental) | 直接内核降低与 stage2 试跑脚本（非当前路线） |
| [`scripts/test/`](scripts/test) | 模拟器与 QEMU 验证脚本 |
| [`sim/spike_rv32sim.c`](sim/spike_rv32sim.c) | 原生与 BF 编译路径共用的 freestanding 模拟器 |
| [`build/`](build) | 生成的镜像、`.bfc` 与缓存（已 gitignore） |

## 内核裁剪

内核基于 Linux 6.12 的 `tinyconfig`，只打开当前里程碑需要的 RISC-V 选项：

- 32 位（`CONFIG_32BIT`）、无 MMU（`!MMU`）、无 SBI，内核运行在 M 模式；
- 打开 `CONFIG_LD_DEAD_CODE_DATA_ELIMINATION=y`，关闭 SMP、FPU、C 扩展以及
  可选的位操作/向量扩展；
- 打开 `CONFIG_BINFMT_FLAT=y` 和 `CONFIG_BINFMT_SCRIPT=y`，不启用 ELF 加载器；
- console 变体只通过 `SERIAL_OF_PLATFORM` 启用 8250 UART，再加上 printk 和
  TTY，不启用其他驱动。

来自 [`docs/reports/report.min.txt`](docs/reports/report.min.txt) 与
[`docs/reports/report.console.txt`](docs/reports/report.console.txt) 的测量结果：

| 变体 | 可执行字节 | 指令数 | 静态基本块 | 说明 |
| --- | ---: | ---: | ---: | --- |
| `min` | 731,612 | 182,888 | 48,250 | 无 console/printk |
| `console` | 917,268 | 229,302 | 60,559 | 8250 console、TTY、flat 加载器 |
| `sim` 镜像 | 1,324,540 原始字节 | - | - | `vmlinux.sim.bin`，包含 225,280 字节 initramfs |

最终的 `vmlinux.sim.bin` 比 console 代码更大，是因为内嵌了 busybox rootfs
（`221,884` 字节的 flat busybox 加 `/init`、`/etc/passwd` 和设备节点）。在
console 配置中，内核代码与 initramfs 是分开的构建输入。

## nommu flat 加载器补丁

RISC-V nommu Linux 主线没有 `elf2flt`，因此用户态由
[`scripts/tools/elf_to_flat.py`](scripts/tools/elf_to_flat.py) 从静态 PIE ELF 转成 bFLT。
需要两处加载器修改：

- [`0001-riscv-flat-data-align.patch`](patches/0001-riscv-flat-data-align.patch)
  把 RISC-V 上的 `FLAT_DATA_ALIGN` 设为 4 字节。通用的 0x20 对齐会把数据段
  相对代码段移动，破坏静态 PIE 的 PC 相对寻址。
- [`0002-riscv-flat-minimal-auxv.patch`](patches/0002-riscv-flat-minimal-auxv.patch)
  在 `envp` 之后压入 `AT_BASE`、`AT_ENTRY`、`AT_PAGESZ` 和 `AT_NULL`。
  musl 的 `rcrt1.o` 用 `AT_BASE` 作为 `R_RISCV_RELATIVE` 自重定位循环的加载
  偏移；没有 auxv 时偏移为 0，程序会在链接地址上触发访存异常。

`build_kernel.sh` 和 `build_sim_kernel.sh` 会应用内核源码中尚未出现的补丁。

## 用户态

musl.cc 交叉编译器默认是带 C 扩展的 `ilp32d`。由于最小内核没有 FPU，参考
模拟器也只实现 32 位指令，用户态按 `rv32ima` + `ilp32` 重新构建：

1. `build_musl_soft.sh` 使用 `-march=rv32ima -mabi=ilp32` 重建 musl
   `libc.a` 和 CRT 目标文件到 `/root/phase0/musl32-soft`。
2. 预编译工具链只有硬浮点 `libgcc.a`。`libgcc_min.c` 提供整数助手，以及
   满足链接的无操作浮点/long double 占位函数；shell 路径不会执行浮点运算。
3. busybox 启用 `CONFIG_ASH=y`、`CONFIG_BASH_IS_ASH=y`、
   `CONFIG_FEATURE_SH_STANDALONE=y`、`CONFIG_FEATURE_PREFER_APPLETS=y`、
   `CONFIG_FEATURE_SH_NOFORK=y`、`CONFIG_BUSYBOX_EXEC_PATH="/bin/busybox"`
   （系统没有 `/proc`），并只保留少量 applet（`pwd`、`true`、`false`、
   `uname`、`whoami`、`echo`、`printf`、`cat`、`ls`、`sleep` 等）。构建脚本
   会把 `cat`、`ls`、`sleep`、`poweroff`、`reboot` 的 `//applet:` 行改为
   NOFORK，使 shell 在这个 nommu 内核上不创建子进程，并修改 `halt.c` 直接调用
   `reboot()`，因为 PID 1 是 ash 而不是 BusyBox init。
4. 静态 PIE 使用 `-static -pie` 而不是 `-static-pie` 链接：工具链的
   `-static-pie` 会链接到 `libc.so` 并留下未解析的 `R_RISCV_JUMP_SLOT`；
   `-static -pie` 链接静态库，只产生 `R_RISCV_RELATIVE` 重定位。
5. `/init` 内容为 `exec /bin/sh -i`。`/bin/sh` 是 BusyBox ash applet，shell
   继承内核 console 作为标准输入、输出和错误。原生冒烟测试会验证 `pwd` 和
   `true` applet，然后退出 shell，让内核报告结束运行的 panic。

## 构建流程（WSL）

脚本假设源码、工具链和中间产物位于 `/root/phase0`（`WORK=/root/phase0`），
仓库挂载在 `/mnt/c/Data/code/bfvmn`（`REPO`）。依赖包括 `gcc`、`make`、
`bison`、`flex`、`bc`、`libssl-dev`、`libelf-dev`、`cpio`、
`riscv64-linux-gnu-gcc`、`qemu-system-riscv32`，以及 musl.cc 的
`riscv32-linux-musl-cross` 工具链和 musl、busybox 源码树。

在仓库根目录的 WSL shell 中：

```bash
bash examples/linux_kernel/scripts/build/build_kernel.sh --variant console
bash examples/linux_kernel/scripts/build/build_musl_soft.sh
bash examples/linux_kernel/scripts/build/build_busybox.sh
bash examples/linux_kernel/scripts/build/make_initramfs.sh /root/phase0/rootfs.cpio
bash examples/linux_kernel/scripts/build/build_sim_kernel.sh
bash examples/linux_kernel/scripts/test/test_spike.sh
```

`build_kernel.sh` 会把 `min`/`console` ELF 镜像留在
`examples/linux_kernel/build/phase0/`。`build_sim_kernel.sh` 把
`vmlinux.sim.bin` 复制到 `/root/phase0`；`test_spike.sh` 使用
`examples/linux_kernel/build/phase0/` 下的本地副本。`test_bash_qemu.sh` 会构建
外部 cpio 并在 QEMU 下运行同一用户态作为对照。

两个内核构建脚本都会设置 `KBUILD_BUILD_USER=kernel` 和
`KBUILD_BUILD_HOST=bfvmn.hyalsod.com`，内核 Makefile 补丁设置
`EXTRAVERSION=-bfvmn`。配置启用 `CONFIG_LOCALVERSION_AUTO=y`；由于内核源码树
不是 git 仓库，构建脚本读取父仓库 12 位提交号，并以 `LOCALVERSION`
（`-g<commit>`）传入。最终 release 字符串为 `6.12.0-bfvmn-g<commit>`，例如
`6.12.0-bfvmn-g46eecb048b17`。

## 已知限制与后续步骤

- 直接把内核降低为 Brainfuck 目前技术上难以做到。4 MiB 镜像会生成约 19.0 MB
  的 `.bfc` 和 61.6 亿条 BF 命令，trap/中断/特权级/用户态语义与优化器内存
  仍是完整启动的阻碍。相关实验脚本保留在
  [`scripts/experimental/`](scripts/experimental)；当前最可行的路线是编译到
  BF 的 spike 模拟器。
- 模拟器只实现 32 位指令和软浮点，不包含压缩指令和 F/D 浮点运算。
- shell 通过 `CONFIG_FEATURE_SH_NOFORK` 在自身进程内运行启用的 BusyBox applet
  （`ls`、`uname`、`whoami`、`echo`、`cat`、`sleep` 等），不创建第二个进程。
  `sleep`、`cat` 这类长时间运行的 applet 会阻塞 shell；需要 fork/exec 的任意
  外部二进制在当前 nommu 内核上不受支持。
- long double 以及单/双精度浮点 libgcc 助手都是占位实现，不能被执行；它们
  只用于满足 musl printf/strtod 代码的静态链接。
- 没有 MMU、SMP、块层、网络栈和通用驱动支持；定时器模型按指令数确定性
  推进。
