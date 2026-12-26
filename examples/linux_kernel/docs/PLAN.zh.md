# Linux on Brainfuck 规划

[English](PLAN.md)

本文记录 `examples/linux_kernel` 的工作规划：用 bfvmn 工具链把真实的
最小 Linux 内核启动到 Brainfuck 目标上。路线变化时更新本文。

## 目标与约束

目标是真实的 Linux 内核，而不是一个 Linux-ABI 替代品。当前机器模型是
单核 RV32IMA，支持 M/S/U 特权级、Zicsr、CLINT、PLIC 和 8250 UART，
运行带内置 initramfs 的 nommu RV32 Linux 6.12 内核。参考模型是
[`sim/rv32sim.c`](../sim/rv32sim.c)，它可以把镜像启动到
`/bin/bash -c 'uname -a'`。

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

`../sim/spike_rv32sim.c` 把参考模型移植到受限 C 子集：

- guest RAM：`0x80000000` 起 4 MiB，DTB 放在 `0x80200000`（顶部减 2 MiB）；
- 未使用 `--linux-syscalls` 时，内核和 DTB 从 BF 输入流以 ASCII 十六进制
  读取：前 8 个十六进制字符是小端内核长度，随后是内核字节，最后是 DTB
  字节直到 EOF；
- 使用 `--linux-syscalls` 时，BF 构建通过 `openat`/`read` 直接打开
  `SPIKE_KERNEL_PATH` 和 `SPIKE_DTB_PATH`（默认是仓库根目录相对的
  `examples/linux_kernel/build/phase0/vmlinux.sim.bin` 和
  `examples/linux_kernel/build/phase0/virt4m.dtb`），每次读取上限为
  4096 字节；
- 加载进度和周期性 guest 进度日志以 `spike:` 前缀写到 BF 输出流；
- UART THR 写入调用 `vm_putbyte`，因此 guest 控制台输出就是 BF stdout；
- 64 位 CLINT/mcycle 状态用两个 32 位字表示；
- 执行固定 guest 指令预算（当前镜像为 1.2 亿条）后从 `main_` 返回。

### 2. 编译器大内存支持

4 MiB guest RAM 有 1,048,576 个 32 位字。原来的 `f`/`F` 间接访存只支持
16 位偏移（每个 bank 最多 65536 字），大 RAM 会被拆成很多 bank，bank
基址相距很远，生成巨大的 BF 程序。编译器现在支持 24 位间接形式：

- stage1 `fN%k` / `FN%k` 使用 24 位索引掩码（0xFFFFFF），并增加第三层
  步进，步长为 `65536 * SLOT`；现有 `fN@k` / `FN@k` 保持 16 位掩码和
  原有代码形态；
- stage2 把 `MEM_BANK_WORDS` 提高到 `1 << 24`，对大于 65536 字的 bank
  生成 `%`；大 bank 从单元 65536 开始，保证顶层回退地址非负；
- 实测 4 MiB 测试数组约 15 秒编译出 455 KB 的 `.bfc`，运行时 tape span
  约 71 MB（需要 `--max-tape 134217728`）。

### 3. 验证

1. 原生编译 `spike_rv32sim.c`，用 4 MiB DTB 启动镜像，输出
   `Run /init as init process` 和 `uname -a` 行；
2. BF 编译版本先用较小的 host 步数预算检查早期内核输出；完整 BF 启动
   预计很慢，不作为该 spike 的硬性门槛；
3. 把体积、编译时间和实测吞吐记录到
   [`reports/sim_bf_spike.txt`](reports/sim_bf_spike.txt) 或后续报告。

当前状态：原生构建在 1.2 亿条 guest 指令内启动到 `uname -a`。使用
`--linux-syscalls` 编译的 BF 构建直接加载内核和 DTB，输出加载与 guest
进度日志，进入 guest 执行前约需 1.5 分钟解析和加载时间。实测里程碑与
耗时估算见 [`SPIKE.zh.md`](SPIKE.zh.md)。完整 BF 启动预计需要数小时，
仍是长时间后台实验；BF 路径目前验证了编译、文件加载、进度日志和 toy
guest 的 UART 输出。

### 4. 实验性直接内核降低

直接降低不是当前路线。stage2 已支持内核镜像需要的特权子集：CSR 读写、
RV32A 原子指令、`mret`、`wfi`、`ebreak`、`fence`、内核模式入口状态以及
CLINT/UART 的 MMIO 钩子，但生成程序体积过大、不实用，并且模型缺少完整的
trap、中断、特权级和用户态执行语义。实验入口是
`../scripts/experimental/build_kernel_bf.py`：

```text
python examples/linux_kernel/scripts/experimental/build_kernel_bf.py \
  examples/linux_kernel/build/phase0/vmlinux.sim.elf \
  examples/linux_kernel/build/phase0/virt4m.dtb \
  examples/linux_kernel/build/phase0/kernel.s1 \
  examples/linux_kernel/build/phase0/kernel.bfc
```

4 MiB 镜像当前降低为 229,311 条 RISC-V 指令、23.1 MB 的 stage1 文件和
24.0 MB 的 `.bfc`（6,738,289,882 条 BF 命令、242,716,533 个折叠操作）。
stage2 生成约 8 秒，stage1 到 BF 的流式翻译约 72 秒。主要体积缩减包括：

- `NEXT` 直接保存块地址，直接跳转和间接跳转共用分发树，移除了独立的
  间接跳转树；
- 分发树叶子最多线性扫描 16 个块守卫，去掉了大部分二叉树划分节点；
- 内核构建把客户机 RAM 和编译器 RAM 映射为一个连续可写 bank，使访存
  服务只有一个 `%` bank，而不是多个高基址 bank；
- 块内常量跟踪只把附近单元放入静态读写快路径，远处单元走共享 bank walk；
- 间接访存的拷贝使用低位临时单元，避免生成的 BF 源码中反复跨越高低地址；
- stage1 单元拷贝先清零全部目标字节，并把拷贝临时单元放在源附近，减少
  高低地址之间的指针往返；
- 所有 RV32A 读改写操作共用一次 bank 写入展开。

### 5. 执行后端状态

`bfr` 的 JIT/AOT 原生后端目前无法加速这个程序：

- `--max-steps N` 中 `N != 0` 会直接禁用原生编译；
- AOT 只有在整程序估计镜像不超过 32 MB 时才做整程序原生编译；更大的程序在
  48 MB 预算内静态地把显式循环（回跳 `JZ`/`JNZ`）、缓存循环及附近衔接代码
  编译为热点区域，其余部分由解释器执行；
- JIT 从解释器开始执行，候选热点区域起点被进入 512 次后才编译为原生代码，
  因此只有本次运行真正用到的区域才会生成机器码；编译出的热点区域会写入
  `.bfr_cache`，供后续 JIT 运行复用；
- 内核程序仍有 242,716,533 个折叠操作，其优化阶段内存仍是实际限制；
- 因此直接内核运行目前尚未产生内核控制台输出。

下一步需要降低优化阶段内存和 IR 体积，才可能尝试完整直接内核启动。
BF 编译的模拟器 spike 仍是当前最可行的路径，用于验证内核/DTB 输入和 UART
行为。

## 文件

- [`../sim/rv32sim.c`](../sim/rv32sim.c)：原生参考模型；
- [`../sim/spike_rv32sim.c`](../sim/spike_rv32sim.c)：BF 兼容模拟器；
- [`SPIKE.zh.md`](SPIKE.zh.md)：原生运行里程碑与 BF 耗时估算；
- [`reports/sim_bf_spike.txt`](reports/sim_bf_spike.txt)：spike 测量结果；
- [`../scripts/tools/make_spike_input.py`](../scripts/tools/make_spike_input.py)：
  把内核和 DTB 打包成模拟器使用的十六进制输入流；
- [`../scripts/experimental/build_kernel_bf.py`](../scripts/experimental/build_kernel_bf.py)：
  实验性的内核 ELF 与 DTB 直接降低为 stage1 与 `.bfc`；
- [`../scripts/build/build_sim_kernel.sh`](../scripts/build/build_sim_kernel.sh)：
  内核构建入口；
- [`../configs/sim-nommu-rv32.config`](../configs/sim-nommu-rv32.config)：内核配置。
