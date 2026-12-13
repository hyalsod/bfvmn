# 总体架构

## 1. Stage 划分

四个 stage，逐级下降。上层产物都能在下层运行。

```
  C 源码
    │  gcc -march=rv32i -mabi=ilp32 -O2 -S        （外部工具，本项目不实现 C 前端）
    ▼
  RV32I 汇编
    │  stage2/rvasm.py                            （本项目实现的汇编器 + 链接器）
    ▼
  RV32I 平坦二进制 + 符号表                       ← stage2 视界：RV32I 子集
    │  stage2/rv32i_to_s1.py                      （RV32I → stage1 编译器）
    ▼
  stage1 程序：三磁带 32 位 BF                    ← stage1 视界：字运算 + 字节通道
    │  stage1/s1_to_bf.py                         （polyfill：stage1 → stage0）
    ▼
  标准 Brainfuck                                  ← stage0 视界：8 位 cell
    │  stage0/bf_run.c                            （解释器）
    ▼
  执行
```

| Stage | 语言 | 单元 | 内存模型 | 实现 |
| --- | --- | --- | --- | --- |
| stage0 | 标准 Brainfuck | 8 位 | 单磁带、单指针、向右无限 | `stage0/bf_run.c` |
| stage1 | 三磁带 32 位 BF + 字运算 | 32 位 × 3 条磁带 | 三条独立指针 | `stage1/s1_to_bf.py` 翻译到 stage0 |
| stage2 | RV32I | 32 位寄存器 + 寄存器 | 平坦字节寻址 | `stage2/rv32i_to_s1.py` 编译到 stage1 |
| 前端 | C | — | — | 真实 GCC（rv32i） |

## 2. 各 stage 的内存模型

### stage0：标准 Brainfuck

8 位 cell（模 256 环绕），磁带向右可扩展。这是唯一的真实执行层。
`bf_run.c` 按需增长磁带，默认上限 `1<<26` 字节。EOF 写入 0。

### stage1：三磁带 32 位 BF

规范见 `stage1/SPEC.md`。要点：

- 3 条磁带，各 32 位 cell，各有独立指针；
- 基础指令 `+N -N >N <N [N ]N .N ,N`；
- 字级运算 `q r & | ^ * d e s t` + 一元 `~ g h i n z`；
- **三种操作数形态**：邻接 `qN`（操作数在 `P+1`，运算后清零）、
  立即数 `qN#v`、绝对下标 `qN@k`（不清零，可反复使用同一源单元）；
- 字节通道 `pN=j` / `PN=j`（取 / 插入第 j 字节）。

`@k` 形态是关键：只有邻接形态时 `acc += counter` 这类「两个任意单元」的运算
无法表达。有了绝对下标，编译器能把寄存器、累加器、临时值放在编译期已知的
固定地址上，所有运算都变成静态偏移访问 —— 对 polyfill 是 O(1)，
对上层就是一台寄存器机器。

### stage2：RV32I 子集

- 32 个通用寄存器 `x0..x31`（x0 恒 0）；
- 内存：字节寻址，小端；可写 RAM 为 **64 个 32 位字 = 256 字节**
  （`0x10000..0x100FF`，`sp` 初值 `0x100C0`，栈向下可用 192 字节）；
- 已实现指令：`lui auipc jal jalr`、6 条分支、`lb/lh/lw/lbu/lhu` 与 `sb/sh/sw`、
  全部 OP-IMM 与 OP、`fence`（空操作）、`ecall`（服务 1=exit / 2=putc / 3=getc）、
  `ebreak`、M 扩展的 `mul`；
- 未实现：`div/divu/rem/remu/mulh*`、CSR、异常、中断、F/D/A/C 扩展。

## 3. 为什么把 RV32I 直接编译，而不是写解释器

两条路：

- (a) 用 stage1 写一个 RV32I **解释器**（取指-译码-执行循环）；
- (b) 把 RV32I **直接编译**成 stage1 代码。

选 (b)。理由：

1. **性能**：解释器每执行一条 RV32I 指令，都要在 stage1 里做「按 PC 读指令字 +
   译码 + 分派」，成本约 100+ 条 stage1 指令。直接编译后一条 RV32I 指令只剩
   真实工作量，取指与译码开销被完全消除。
2. **实现难度反而更低**：不需要在 stage1 里手写 32 位除法、译码表、立即数展开 ——
   译码在**生成器（Python）**里用宿主机整数运算完成。所有「编译器该干的活」
   都在编译期做掉了。
3. **有利于覆盖度**：RV32I 的每条指令都在 Python 里逐个实现语义，比在 stage1 里
   实现更容易做到完整、可测。

所以 stage2 就是「把 RV32I 当作高级语言」的那一层。

## 4. 控制流如何实现

RV32I 是任意 CFG，stage1 只有循环、没有 `goto`。做法：

1. 按**跳转目标**把镜像切成基本块；
2. 每个块编成一段 stage1 代码，以「块号 == 本块」为守卫：
   `GUARD = (NEXT == k)`，块体放在 `[1 ... ]1` 里；
3. 最外层是一个 `RUN` 循环，体内按块号顺序生成各块。块体末尾把 `NEXT` 设成
   后继块号，于是下一轮外层循环进入正确的块。`halt`（ecall 退出）把 `RUN` 清零。

每个块只需一次 O(1) 守卫比较，而不是 O(块数) 分派。`jalr` 的目标是运行时值，
用「逐块地址比较 + MATCHED 标志」映射回块号。

## 5. 可行性风险与对策

| 风险 | 对策 |
| --- | --- |
| polyfill 过大，BF 文件爆炸 | 生成器按宏复用；运行期折叠（`bf_run` 把相邻 `+ - > <` 折成计数操作） |
| C 程序用到未实现的 RV32I 指令 | `rv32i_to_s1.py` 对未实现指令**报错并列出**，不静默生成错码 |
| gcc 生成 `__mulsi3` 等 libgcc 调用 | `-nostdlib -ffreestanding`；用 `-march=rv32im` 让乘法内联成 `mul` |
| 执行太慢 | 分阶段可测：先用 stage1 参考解释器（快），再用 stage0；`--max-steps` 限步 |
| 栈 / 堆越界 | RAM 固定 64 字；静态栈地址越界**报错**，动态地址未命中读零、写入无效 |

## 6. 文件清单

```
stage0/bf_run.c              stage0 原生解释器（折叠优化、步数统计）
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
stage2/README_rvasm.md       汇编器完整手册
compiler.py                  端到端 CLI：C → BF
tests/                       测试套件（225 项）
```
