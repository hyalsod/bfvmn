# bfvmn —— C → Brainfuck 多级编译链

把 C 语言编译成标准 Brainfuck，每一级都能在下一级上运行。

## 端到端**已跑通**

```
  C 源码
    │  riscv-none-elf-gcc 15.2.0  -march=rv32i -mabi=ilp32 -O2 -S
    ▼
  RV32I 汇编
    │  tools/rvasm.py                        （自研汇编器/链接器）
    ▼
  RV32I 平坦镜像 + 符号表
    │  stage3/rv32i_to_s1.py                 （RV32I → stage1 编译器）
    ▼
  stage1 程序：三磁带 32 位 BF
    │  stage1/s1_to_bf.py                    （polyfill：stage1 → stage0）
    ▼
  标准 Brainfuck  ←  可在任何 BF 解释器上运行
```

### 实测结果

| C 程序 | 结果 |
| --- | --- |
| `fib(10)`（递归，gcc 生成尾调用） | **55** ✅ |
| `putc('H','i','!','\n')` | 输出 **`Hi!`** ✅ |
| 算术 + 位运算组合式 | 60 ✅ |
| 单层 / 嵌套 for 循环 | 45 / 12 ✅ |
| 函数调用 `add3(1,2,3)*2` | 12 ✅ |

## 快速开始

```powershell
# 1. 编译 stage0 解释器
gcc -std=c99 -O2 -o build\bf_run.exe tools\bf_run.c

# 2. 跑全部测试（202 项，含端到端）
python tests\run_all.py

# 3. 编译一个 C 程序
python compiler.py hello.c -o hello.bf --entry main_
build\bf_run.exe hello.bf
```

## 交付物

| 组件 | 文件 | 验证 |
| --- | --- | --- |
| stage1 语言规范 v2 | [stage1/SPEC.md](stage1/SPEC.md) | — |
| stage0 高速 BF 解释器 | [tools/bf_run.c](tools/bf_run.c) | 360 项检查，含折叠等价性 |
| RV32I 汇编器 + 链接器 | [tools/rvasm.py](tools/rvasm.py) | **39 项，与真实工具链逐字节比对** |
| stage1 参考解释器 | [stage1/ref_s1.py](stage1/ref_s1.py) | 对角基准 |
| 4×8bit 字节通道宏库 | [tools/bytebf.py](tools/bytebf.py) | 67 项 |
| 运行时 32 位运算 | [tools/wordops.py](tools/wordops.py) · [tools/runtimeops.py](tools/runtimeops.py) | 35 项 |
| **stage1 → stage0 polyfill** | [stage1/s1_to_bf.py](stage1/s1_to_bf.py) | 41 项差分测试 |
| **RV32I → stage1 编译器** | [stage3/rv32i_to_s1.py](stage3/rv32i_to_s1.py) | 覆盖全部 RV32I（除 load/store） |
| 端到端 CLI | [compiler.py](compiler.py) | 8 项端到端 |

## 三个决定性设计决策

### 1. 原 polyfill 必须重写
`stage1/transpiler.py`（v1）用「HomeFlag 回家」在运行期定位，代价 O(磁带位置²)。
实测 `+1` 在 cell 500 处要 **3200 万步**。
新实现利用「stage1 指针是编译期常量」，整份翻译**纯静态**，与位置无关。

### 2. 表示层：4 × 8bit，不是位切片（**自我推翻**）
我最初用位切片（32 个 0/1 格）实现，确实做到 O(1)，但常数爆炸：

| 32 位加 | 代码 | 步数 |
| --- | --- | --- |
| 位切片（我最初的方案） | 256 558 字符 | 207 061 步 |
| **4×8bit 字节通道（最终采用）** | **4 468 字符** | **约 16 000 步** |

小 57 倍、快 13 倍。这正是**用户最初提出的方案** —— 我错了，用户的直觉是对的。
详见 [REPRESENTATION.md](REPRESENTATION.md)。

### 3. 控制流：静态块 + 守卫分派
RV32I 是任意 CFG，而 stage1 只有循环。做法：按跳转目标切基本块，
每块一个守卫 `flag = (NEXT == k)`，外层套一个 `RUN` 循环。
`jalr` 的目标是运行时值，用「逐块地址比较 + MATCHED 标志」映射回块号。

## 当前边界（重要）

**load/store 未实现。** 原因：stage1 的静态布局需要磁头位置在编译期已知，
而 `lw/sw` 的地址是运行时值。技术上可以做（BF 的「行走计数器」能实现动态寻址，
本项目已验证），但需要重新设计 stage1 的内存模型（`stage2/SPEC.md` 已设计
`seekr`/`seekz`，未实现）。

**好消息**：`gcc -O2` 对不含数组/取地址的程序**只用寄存器**，所以上表所有
用例都完整跑通。用到访存时会**明确报错**，不会静默生成错码。

完整清单见 [LIMITATIONS.md](LIMITATIONS.md)。

## 文档

| 文档 | 内容 |
| --- | --- |
| [DESIGN.md](DESIGN.md) | 总体架构、stage 划分、可行性论证 |
| [REPRESENTATION.md](REPRESENTATION.md) | 为什么用 4×8bit（含我的错误方案与实测对比） |
| [LOWERING.md](LOWERING.md) | 控制流如何变成结构化 BF |
| [LIMITATIONS.md](LIMITATIONS.md) | **如实的已实现/未实现清单** |
| [FINDINGS.md](FINDINGS.md) | 实测数字 |
| [STATUS.md](STATUS.md) | 项目状态 |
