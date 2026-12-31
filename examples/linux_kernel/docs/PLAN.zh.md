# Linux on Brainfuck 规划

[English](PLAN.md)

本文记录 `examples/linux_kernel` 的工作规划：用 bfvmn 工具链把真实的
最小 Linux 内核启动到 Brainfuck 目标上。路线变化时更新本文。

## 目标与约束

目标是真实的 Linux 内核，而不是一个 Linux-ABI 替代品。当前机器模型是
单核 RV32IMA，支持 M/S/U 特权级、Zicsr、CLINT、PLIC、8250 UART 和
virtio-mmio 块设备，运行带 ext2 或 ext4 根盘的 Sv32 RV32 Linux 6.12 内核。机器模型由
[`sim/spike_rv32sim.c`](../sim/spike_rv32sim.c) 实现，它的原生宿主构建可以把
镜像启动到交互式 BusyBox ash shell。

Brainfuck 目标有以下约束：

- 只能使用 [`compiler.py`](../../../compiler.py) 接受的 freestanding C 子集：
  没有 libc、`malloc`、文件 I/O、64 位整数和浮点；
- 内存静态映射：每个映射字占一个 stage1 单元，BF 程序大小与当前单元到
  被访问单元的距离有关；
- BF 输入把字节 0 保留为 EOF，因此二进制镜像必须通过 `vm_getbyte`
  以文本（十六进制）形式输入；
- BF 执行比原生执行慢很多；本里程碑优先保证正确性。

## 路线

当前最可行的路线是用 bfvmn C 子集编写完整模拟器并编译为 Brainfuck
（`../sim/spike_rv32sim.c`）。模拟器解释内核镜像，因此不需要把内核本身
降低到 BF；它速度很慢，但保留了镜像所需的完整 RV32IMA 机器模型。

直接把内核降低为 Brainfuck 目前技术上难以做到。stage2 已能降低内核使用
的特权指令子集，但生成程序体积很大，缺少完整的 trap/中断/特权级/用户态
语义，并且受优化器内存和运行时间限制。相关直接降低脚本保留在
`../scripts/experimental/` 作为实验和后续工作。

内核到 C 再到 BF 仍是未来可能的方向，但尚未实现。当前最可行的方案是
模拟器路线，它也是验证内核/DTB 输入和 UART 行为的参考实现。

## 工作项

### 1. 最小 BF 兼容模拟器

`../sim/spike_rv32sim.c` 用受限 C 子集实现该机器模型：

- 客体 RAM 从 `0x80000000` 开始，共 16 MiB。DTB 位于 `0x80e00000`，距离
  RAM 末尾 2 MiB。Linux 启动头将 S 态内核放在 `0x80400000`；
- 未使用 `--linux-syscalls` 时，内核和 DTB 从 BF 输入流以 ASCII 十六进制
  读取：前 8 个十六进制字符是小端内核长度，随后是内核字节，最后是 DTB
  字节直到 EOF；
- 使用 `--linux-syscalls` 时，BF 构建通过 `openat`/`read` 直接读取
  `SPIKE_KERNEL_PATH`、`SPIKE_DTB_PATH` 和 `SPIKE_DISK_PATH`。内核、DTB 与根盘
  的默认路径分别为 `examples/linux_kernel/build/phase0/vmlinux.sim.bin`、
  `examples/linux_kernel/build/phase0/virt16m.dtb` 和
  `examples/linux_kernel/build/phase0/rootfs.ext2`，均相对仓库根目录。每次读取
  上限为 4096 字节，磁盘缓冲区最多容纳 4 MiB；
- 加载进度和周期性 guest 进度日志以 `spike:` 前缀写到 BF 输出流；
  `--progress-steps N` 和 `--no-progress` 在宿主运行以及 BF 运行（`--` 之后）
  中控制周期 guest 报告；
- UART THR 写入调用 `vm_putbyte`，因此 guest 控制台输出就是 BF stdout；
- 原生和 BF 构建会等 ash 写出第一个 `# ` 提示符后再启用 UART 输入，避免
   `/sbin/init` 初始化阶段消费命令字节；原生版本轮询宿主终端，BF 版本通过 syscall
   transport 接收字节；
- 根盘包含普通的 static-PIE BusyBox ELF，`/sbin/init` 先挂载
  procfs、sysfs、devpts 和 tmpfs，再启动 `/bin/sh -i`；
- 64 位 CLINT/mcycle 状态用两个 32 位字表示；
- 默认不设置 guest 指令超时，在 guest 写入结构化退出 mailbox 时从 `main_`
   返回；仍可用显式 `--max-steps` 做诊断限制；
- 当前 spike DTB 在 `0x00100000` 提供 `test@100000`。偏移 0 保留 syscon
   的 `0x5555` 关机值和 `0x7777` 重启值。偏移 4 是 panic mailbox，使用
   `0x42465001` 表示 panic，`0x42465002` 表示显式 halt；
- UART 文本继续作为 console 输出，不改变协议停止状态；
- 宿主和 BF 停止报告都包含 `reason`、`code`、`mmio`、`pc`、`priv` 和
   `mtime` 字段，第一个匹配的退出写入优先。

### 2. 编译器大内存支持

16 MiB 客体 RAM 有 4,194,304 个字。模拟器可以通过 24 位的 `fN%k` 和 `FN%k`
把整段 RAM 作为一个 bank 寻址。bank 大于 65,536 字时，stage2 选择这种形式，
把基址放在第 65,536 槽或更高的位置，保证回退地址非负。每个 bank 最多容纳
`1 << 24` 个字。

间接访存依次使用 65,536、4,096、256、16 和 1 槽的步长。低两个字节分成四个
半字节，每级最多步进 15 次。即使实际步进次数较少，第一级的大步长仍会生成很长的
指针移动游程。详见[降低成本模型](../../../LOWERING.zh.md)。

### 3. 验证

[原生测试](../README.zh.md#运行与验证)在 ash 第一个提示符后输入命令，检查运行时挂载、
Sv32 访问保护与写时复制、磁盘持久化，以及关机和重启的 syscon 值。`exit` 结束 PID 1
后，`CONFIG_BFVMN_SPIKE_EXIT` 的 panic 通知器写入 mailbox 并结束运行。
[fastfetch 测试](../README.zh.md#运行-fastfetch)验证独立的上游 RV32 ELF。Sv32
测试套件在原生 Spike 上运行。

### 4. 实验性直接内核降低

直接降低不是当前路线。stage2 已支持内核镜像需要的特权子集：CSR 读写、
RV32A 原子指令、`mret`、`wfi`、`ebreak`、`fence`、内核模式入口状态以及
CLINT/UART 的 MMIO 钩子，但生成程序体积过大、不实用，并且模型缺少完整的
trap、中断、特权级和用户态执行语义。[实验脚本](../scripts/experimental/build_kernel_bf.py)
接收基址为 `0x80000000` 的无 MMU 内核 ELF 和适配 4 MiB RAM 布局的 DTB。脚本把
DTB 放在 `0x80200000`。

4 MiB 镜像中有 229,311 条 RISC-V 指令。在 Windows x86-64 的一次构建中，stage2
生成 26,829,738 个 stage1 字符，用时 11.9 秒（`stage2 gen`）。流式翻译与压缩
（`stage1->BF`）用时 53.6 秒，生成 6,161,798,947 条 BF 指令，压缩后 `.bfc` 为
19,009,857 字节。计时范围对应脚本报告的两个生成阶段。不同基本块会共享部分代码。

- `NEXT` 保存块地址，直接跳转和间接跳转共用分派树。
- 分派树每次用一个地址字节划分区间，每个叶节点最多检查四个完整的块地址。
- 内核构建把客体 RAM 和编译器 RAM 映射为一个连续可写的 bank，访存服务只需
  处理一个 `%` bank。
- 块内常量跟踪让附近单元使用静态读写，远处单元走共享 bank walk。
- 间接访存的拷贝使用低位临时单元，减少长距离指针移动。stage1 单元拷贝把临时
  单元放在源附近。
- 所有 RV32A 读改写操作共用一次 bank 写入展开。

### 5. 执行后端状态

BF 执行后端、机器码预算和缓存选项见[运行器手册](../../../stage0/bfr/README.zh.md)。
宿主运行方式和客体指令上限见[原生模拟器手册](SPIKE.zh.md)。

直接降低内核时，优化器仍需在运行前处理整个内核的 IR。模拟器的 RV32 程序较小，
并实现了客体启动所需的陷阱和中断。

## 文件

- [`../sim/spike_rv32sim.c`](../sim/spike_rv32sim.c)：原生与 BF 兼容模拟器；
- [`SPIKE.zh.md`](SPIKE.zh.md)：原生模拟器用法、磁盘模式和退出协议；
- [`reports/sim_bf_spike.txt`](reports/sim_bf_spike.txt)：spike 测量结果；
- [`../scripts/tools/make_spike_input.py`](../scripts/tools/make_spike_input.py)：
  把内核和 DTB 打包成模拟器使用的十六进制输入流；
- [`../scripts/experimental/build_kernel_bf.py`](../scripts/experimental/build_kernel_bf.py)：
  实验性的内核 ELF 与 DTB 直接降低为 stage1 与 `.bfc`；
- [`../scripts/build/build_sim_kernel.sh`](../scripts/build/build_sim_kernel.sh)：
  内核构建入口；
- [`../configs/sim-mmu-rv32.config`](../configs/sim-mmu-rv32.config)：内核配置。
