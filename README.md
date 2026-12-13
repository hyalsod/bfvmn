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

## 从标准输入计算 MD5

需要 Python、宿主机 GCC 和 RISC-V GCC。编译器优先查找 `build/tc/x/` 下的 xPack 15.2.0，也可从 PATH 找到 `riscv-none-elf-gcc` 或 `riscv64-unknown-elf-gcc`。

```powershell
# 编译到标准 BF，运行并等待读入一行
python compiler.py examples/md5.c --run -o build/md5.bf

# 一次性管道输入
'abc' | python compiler.py examples/md5.c --run
# 900150983cd24fb0d6963f7d28e17f72
```

[MD5 程序](examples/md5.c) 按原始输入字节流式处理 64 字节块。遇到第一个 LF、CR、NUL 或 EOF 时结束，终止符不参与哈希。中文请使用 UTF-8 输入。空行对应 `d41d8cd98f00b204e9800998ecf8427e`。程序复用块缓冲区保存 32 位小写十六进制字符串，再调用 `printf("%s\n", hex)`。编译日志和运行统计走 stderr。`--max-steps` 可限制 BF 步数，默认 0 表示不限。

同一个 BF 可重复使用。Windows 下运行以下命令可构建解释器，重复运行时只需最后一行。

```powershell
New-Item -ItemType Directory -Force build | Out-Null
gcc -std=c99 -O3 -o build/bf_run.exe tools/bf_run.c
python compiler.py examples/md5.c -o build/md5.bf
'abc' | .\build\bf_run.exe --quiet build/md5.bf
```

使用本项目的 GCC 15.2.0 生成的 BF 约 277 MB。运行器需支持 8 位回绕单元和 EOF 写 0。`--run` 在解释器缺失或早于源码时用宿主机 GCC 在编译目录构建。`--keep` 可保留中间文件，便于用相同输入逐层验证。

```powershell
python compiler.py examples/md5.c --keep -o build/md5.bf
'abc' | python tools/rv32i_sim.py examples/md5_build/prog.bin --sym examples/md5_build/prog.sym.json --entry _start
'abc' | python stage1/ref_s1.py examples/md5_build/prog.s1
```

## 回归测试

先按上面的命令构建 `build/bf_run.exe`。设置环境变量可启用占用较多空间的完整 MD5 BF 用例。

```powershell
$env:PYTHONUTF8 = '1'
$env:BFVMN_MD5_BF = '1'
python tests/run_all.py
python tools/test_rvasm.py
```

## 交付物

| 组件 | 文件 | 验证 |
| --- | --- | --- |
| stage1 语言规范 v2 | [stage1/SPEC.md](stage1/SPEC.md) | — |
| stage0 高速 BF 解释器 | [tools/bf_run.c](tools/bf_run.c) | 360 项检查，含折叠等价性 |
| RV32I 汇编器 + 链接器 | [tools/rvasm.py](tools/rvasm.py) | 38 项，含真实工具链字节比对 |
| stage1 参考解释器 | [stage1/ref_s1.py](stage1/ref_s1.py) | 对角基准 |
| 4×8bit 字节通道宏库 | [tools/bytebf.py](tools/bytebf.py) | 67 项 |
| 运行时 32 位运算 | [tools/wordops.py](tools/wordops.py) · [tools/runtimeops.py](tools/runtimeops.py) | 35 项 |
| **stage1 → stage0 polyfill** | [stage1/s1_to_bf.py](stage1/s1_to_bf.py) | 41 项差分测试 |
| **RV32I → stage1 编译器** | [stage3/rv32i_to_s1.py](stage3/rv32i_to_s1.py) | 含栈、数组、子字读写和只读常量 |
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

可写 RAM 为 64 个 32 位字，栈向下可用 192 字节。已知栈地址直接访问，动态地址按字下标逐槽比较。只读数据使用 `.rodata*` / `.srodata*` 节。程序应避免越界或跨字非对齐访问。动态地址未命中时读零、写入无效。

[精简标准 I/O](examples/vm_stdio.h) 使用原有 getc/putc ecall。`printf` 支持普通文本、`%%`、`%s`、`%c`。VM 中 EOF 和 NUL 的返回值均为零。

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
