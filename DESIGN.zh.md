# 总体架构

[English](DESIGN.md)

本文说明四个 stage 如何衔接、边界为什么这样划分，以及每一层如何表示内存和
控制流。stage1 的语言细节见 [stage1/SPEC.zh.md](stage1/SPEC.zh.md)，成本模型见
[LOWERING.zh.md](LOWERING.zh.md)。

## 1. Stage 划分

四个 stage，逐级下降。上层产物都能在下层运行，并且每一级都有独立的运行器或
解释器，因此同一个程序可以在每层边界上分别检查。

```
  C 源码
    │  gcc -march=rv32i|rv32im -mabi=ilp32 -O2 -S   （外部工具，本项目不实现 C 前端）
    ▼
  RV32I 汇编
    │  stage2/rvasm.py                              （汇编器 + 链接器）
    ▼
  RV32I 平坦二进制 + 符号表                         ← stage2 视界：RV32I 子集
    │  stage2/rv32i_to_s1.py                        （RV32I → stage1 编译器）
    ▼
  stage1 程序：三磁带 32 位 BF                      ← stage1 视界：字运算 + 字节通道
    │  stage1/s1_to_bf.py                           （polyfill：stage1 → stage0）
    ▼
  标准 Brainfuck                                    ← stage0 视界：8 位 cell
    │  stage0/bfr                                   （执行器）
    ▼
  执行
```

| Stage | 语言 | 单元 | 内存模型 | 实现 |
| --- | --- | --- | --- | --- |
| stage0 | 标准 Brainfuck | 8 位 cell | 单磁带、单指针、向右无限 | `stage0/bfr` |
| stage1 | 三磁带 32 位 BF + 字运算 | 32 位 × 3 条磁带 | 三条独立指针 | `stage1/s1_to_bf.py` 翻译到 stage0 |
| stage2 | RV32I | 32 位寄存器 + 内存 | 平坦字节寻址 | `stage2/rv32i_to_s1.py` 编译到 stage1 |
| 前端 | C | — | — | 真实 GCC（rv32i/rv32im） |

C 前端不在本项目内实现。GCC 已经能生成定义明确的 RV32I 汇编，因此项目从汇编
边界开始，专注于下面的翻译层。这也让支持的 C 子集容易界定：它正好是
`rv32i_to_s1.py` 实现的 RV32I 指令集合（使用 `--arch rv32im` 时再加上 M 扩展）。

## 2. 各 stage 的内存模型

### 2.1 stage0：标准 Brainfuck

8 位 cell（模 256 环绕），磁带向右按需增长。这是唯一的真实执行层。`bfr` 按需
增长磁带，默认跨度上限 `1<<26` 字节。EOF 写入 0。

### 2.2 stage1：三磁带 32 位 BF

规范见 [stage1/SPEC.zh.md](stage1/SPEC.zh.md)。这个语言存在的目的，是给上层
编译器提供一台仍然接近 Brainfuck（让 polyfill 保持较小）、又具备 RV32I 所需
运算的机器：

- 3 条磁带，各 32 位 cell，各有独立指针；
- 基础指令 `+N -N >N <N [N ]N .N ,N`，带格数的移动 `>N#k` / `<N#k`，以及
  按低字节判定的 `{N` / `}N`；
- 字级运算 `q r & | ^ * u d e s t` 与一元 `~ g h i n z`；
- 三种操作数形态：邻接 `qN`（操作数在 `P+1`，运算后清零）、立即数 `qN#v`、
  绝对下标 `qN@k`（不清零）；
- 间接字访存 `fN@k` / `FN@k`（16 位下标）与 `fN%k` / `FN%k`（24 位下标）；
- 字节通道 `pN=j` / `PN=j`（取 / 插入第 j 字节）；
- `YN@k:hex` 写入连续的小端 32 位字。

绝对下标形态让这一层变得实用。只有邻接操作数时，像 `acc += counter` 这样的
表达式无法直接表达，除非两个值在运行时正好相邻。`@k` 形态让编译器能把寄存器、
累加器和临时值放在编译期已知的固定地址上，所有运算都变成静态偏移访问——对
polyfill 是 O(1)，对上层就是一台寄存器机器。

### 2.3 stage2：RV32I 子集

- 32 个通用寄存器 `x0..x31`（`x0` 恒 0）；
- 内存按字节寻址、小端；镜像节按属性映射，栈和工作区默认 256 字节，可配置。
  初始 `sp` 在工作区顶部下方 64 字节，按 16 字节对齐。RAM 和映射的镜像字占用
  连续的 stage1 单元，并按最多 `1 << 24` 字一组分块，供动态索引访问；超过
  65536 字的 bank 使用 24 位 `f`/`F` 形式；
- 已实现指令：`lui auipc jal jalr`、6 条分支、`lb/lh/lw/lbu/lhu` 与 `sb/sh/sw`、
  全部 OP-IMM 与 OP、`fence`（空操作）、`ecall`（服务 1=exit / 2=putc / 3=getc）、
  `ebreak`，以及 RV32M 的全部乘除指令；
- 未实现：CSR、异常、中断、F/D/A/C 扩展。

`ecall` 服务 1–3 是项目自己的退出与字节 I/O 接口，不是 Linux 系统调用。Linux
系统调用模式由 `--linux-syscalls` 单独选择，见 [SYSCALLS.zh.md](SYSCALLS.zh.md)。

## 3. 为什么直接编译 RV32I，而不是写解释器

在 stage1 上运行 RV32I 有两条路：

- (a) 用 stage1 写一个 RV32I 解释器（取指-译码-执行循环）；
- (b) 把 RV32I 直接编译成 stage1 代码。

采用 (b)，理由有三点：

1. **性能**：解释器每执行一条 RV32I 指令都要在运行期取指、译码、分派，成本约
   100+ 条 stage1 指令。直接编译后只剩真实工作量，取指与译码开销完全消失。
2. **实现成本更低**：译码、立即数展开、32 位除法等编译器工作都在 Python 生成器
   里用宿主机整数完成，不需要在 stage1 里实现。真正需要跑在 Brainfuck 上的只有
   生成后的程序。
3. **覆盖度与测试更容易保证**：每条 RV32I 指令都在 Python 里实现并与参考模拟器
   对拍，比手写 stage1 解释器更容易做到完整、可测。

因此 stage2 把 RV32I 当作高级语言，目标是 stage1。

## 4. 控制流

RV32I 是任意 CFG，stage1 只有循环、没有 `goto`。做法：

1. 按跳转目标、动态读写和 ecall 把镜像切成基本块；
2. 每个块编成一段带守卫的 stage1 代码：`GUARD = (NEXT == k)`，块体放在条件标志块
   `{1 ... }1` 中；
3. 最外层是 `RUN` 循环，体内按顺序生成各块。每个块把后继块号写入 `NEXT`，下一轮
   外层循环就会进入正确的块。`halt`（ecall 退出）把 `RUN` 清零。

例如块 `A` 分支到块 `B` 时，块 `A` 只把 `B` 写入 `NEXT` 然后退出自己的守卫；
下一轮 `RUN` 依次测试各守卫并进入 `B`。每个块只需一次 O(1) 守卫比较，而不是
O(块数) 分派。`NEXT`、`GUARD`、`MATCHFLAG` 放在相邻单元，使守卫和分区判断更
便宜。`jalr` 的目标是运行时值，通过逐块比较目标地址并设置匹配标志映射回块号。

动态访存调用共享读写服务：bank 选择和 `f`/`F` 展开只生成一次，控制未压缩 BF
体积；块树负责把服务返回到继续块。32 位 lowering 在 `rd` 与源操作数重合时直接
写目的寄存器，折叠 `x0` 和立即数边界情况，并用条件标志块减少临时复制。

## 5. 风险与对策

| 风险 | 对策 |
| --- | --- |
| polyfill 过大，BF 文件膨胀 | 生成器复用宏；运行期折叠（`bfr` 把相邻 `+ - > <` 折成计数操作） |
| C 程序用到未实现的 RV32I 指令 | `rv32i_to_s1.py` 报错并列出该指令，不静默生成错码 |
| gcc 生成 `__mulsi3` 等 libgcc 调用 | `-nostdlib -ffreestanding`；`--arch rv32im` 把 32 位乘除内联为 M 指令 |
| 执行过慢 | 分层可测：先用 stage1 参考解释器，再用 stage0；`--max-steps` 限制步数 |
| 栈 / 堆越界 | RAM 容量可配置；静态可确定的非法访问在编译时报错；动态地址未映射时读零、写入忽略 |

## 6. 文件清单

```
stage0/bfr/                  stage0 原生执行器（优化解释器、JIT/AOT、热力图、系统调用）
stage1/SPEC.md               stage1 语言规范（权威）
stage1/ref_s1.py             stage1 Python 参考解释器
stage1/s1_to_bf.py           stage1 → stage0 polyfill
stage1/bfcore.py             BF 代码缓冲 + 绝对磁头位置追踪
stage1/bytebf.py             4×8bit 字节通道宏库
stage1/wordops.py            32 位运行时字运算
stage1/runtimeops.py         运行时位运算 / 移位 / 比较
stage2/rvasm.py              RV32I 汇编器 + 链接器
stage2/rv32i_to_s1.py        RV32I → stage1 编译器
stage2/rv32i_sim.py          RV32I 参考模拟器
stage2/linux_syscalls.py     Linux RV32 系统调用降级
stage2/README_rvasm.md       汇编器手册
compiler.py                  端到端 CLI：C → BF
tests/                       测试套件
```
