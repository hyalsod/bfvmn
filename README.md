# bfvmn —— C → Brainfuck 四级编译链

把 C 语言编译成标准 Brainfuck。四个 stage 逐级下降，任一级都能单独运行和测试。

## 流水线

```
  C 源码
    │  riscv-none-elf-gcc 15.2.0  -march=rv32i -mabi=ilp32 -O2 -S
    ▼
  RV32I 汇编
    │  stage2/rvasm.py                  汇编器 + 链接器
    ▼
  RV32I 平坦镜像 + 符号表
    │  stage2/rv32i_to_s1.py            RV32I → stage1 编译器
    ▼
  stage1 程序：三磁带 32 位 BF
    │  stage1/s1_to_bf.py               stage1 → stage0 polyfill
    ▼
  标准 Brainfuck
    │  stage0/bf_run.c                  解释器
    ▼
  执行
```

## 目录结构

```
compiler.py                  端到端 CLI：C → BF
demo.c                       示例：循环 + 函数调用 + printf
examples/                    md5.c（真实程序）、vm_stdio.h（精简 I/O）

stage0/                      标准 Brainfuck（8 位 cell，唯一真实执行层）
  bf_run.c                   解释器：折叠优化、步数统计、磁带转储

stage1/                      三磁带 32 位 BF + 字级运算
  SPEC.md                    语言规范（权威）
  ref_s1.py                  参考解释器（实现全部 SPEC 指令）
  s1_to_bf.py                → stage0 的 polyfill
  bfcore.py                  BF 代码缓冲 + 绝对磁头位置追踪（各宏库的基类）
  bytebf.py                  4×8bit 字节通道宏库
  wordops.py                 32 位运行时字运算
  runtimeops.py              运行时位运算 / 移位 / 比较

stage2/                      RV32I（倒数第二层）
  rvasm.py                   RV32I 汇编器 + 链接器
  rv32i_to_s1.py             RV32I → stage1 编译器
  rv32i_sim.py               RV32I 参考模拟器（对拍基准）
  README_rvasm.md            汇编器完整手册

tests/                       测试套件（216 项）
```

## 实测结果

下表每项都由 `tests/test_e2e.py` 自动验证：stage1 参考解释器与 BF 真实执行
两条路的寄存器/输出必须一致，且等于人工计算的期望值。

| C 程序 | 期望 |
| --- | --- |
| 算术 + 位运算组合式 | 60 |
| 单层 for 循环 `Σi, i<10` | 45 |
| 比较 / 条件（含三目） | 13 |
| 双层嵌套 for | 12 |
| 函数调用 `add3(1,2,3)*2` | 12 |
| `mul_(6,7)`（rv32im） | 42 |
| `fib(10)`（递归） | 55 |
| `vm_putbyte('H','i','!','\n')` | 输出 `Hi!` |

另有独立用例：数组 + 栈帧 + 子字访存（`test_array.py`）、
递归与真实程序 MD5（`test_md5.py`）。

## 用法

需要 Python 3、宿主机 GCC 和 RISC-V GCC。编译器优先查找 `build/tc/x/` 下的
xPack 15.2.0，也可从 PATH 找到 `riscv-none-elf-gcc` 或 `riscv64-unknown-elf-gcc`。

```powershell
# 编译并直接运行
python compiler.py demo.c --entry main_ --run

# 只生成 .bf
python compiler.py examples/md5.c -o build/md5.bf

# 管道输入
'abc' | python compiler.py examples/md5.c --run
# 900150983cd24fb0d6963f7d28e17f72
```

`--keep` 保留中间文件（`.s` / `.bin` / `.sym.json` / `.s1`），便于逐层验证。
编译日志和运行统计走 stderr。`--max-steps` 限制 BF 步数，默认 0 不限。

### 解释器

`--run` 会在 `build/bf_run.exe` 缺失或早于 `stage0/bf_run.c` 时自动构建。
也可手动构建后复用同一个 BF：

```powershell
gcc -std=c99 -O3 -o build/bf_run.exe stage0/bf_run.c
python compiler.py examples/md5.c -o build/md5.bf
'abc' | .\build\bf_run.exe --quiet build/md5.bf
```

`bf_run` 把相邻的 `+ - > <` 折叠成计数操作以提速，但步数计数始终按原始字符数
统计，因此 `--no-fold` 与折叠模式的步数逐位相同。

### 逐层验证

```powershell
python compiler.py examples/md5.c --keep -o build/md5.bf

# stage2：RV32I 模拟器
'abc' | python stage2/rv32i_sim.py examples/md5_build/prog.bin `
            --sym examples/md5_build/prog.sym.json --entry _start

# stage1：参考解释器
'abc' | python stage1/ref_s1.py examples/md5_build/prog.s1
```

## 回归测试

```powershell
python tests/run_all.py       # 216 项（含 rvasm 38 项、端到端 16 项）

# MD5 的完整 BF 用例（生成 264 MB BF，较慢，默认跳过）
$env:BFVMN_MD5_BF = '1'
python tests/run_all.py
```

## 设计要点

| 主题 | 文档 |
| --- | --- |
| 总体架构、stage 划分、可行性论证 | [DESIGN.md](DESIGN.md) |
| 32 位 cell 的表示选择（4×8bit 字节通道） | [REPRESENTATION.md](REPRESENTATION.md) |
| polyfill 的布局、成本模型、指令覆盖 | [LOWERING.md](LOWERING.md) |
| 已实现 / 未实现清单 | [LIMITATIONS.md](LIMITATIONS.md) |
| 性能实测数据 | [FINDINGS.md](FINDINGS.md) |
| 项目状态与代码规模 | [STATUS.md](STATUS.md) |

## 当前边界

可写 RAM 为 64 个 32 位字（256 字节，`0x10000..0x100FF`），栈向下可用 192 字节。
已知地址直接访问，动态地址按字逐槽比较；未命中时读零、写入无效。只读数据使用
`.rodata*` / `.srodata*` 节。程序应避免越界或跨字非对齐访问。

[精简 I/O](examples/vm_stdio.h) 使用 ecall 实现 `getc` / `putc`；`printf` 支持普通
文本、`%%`、`%s`、`%c`。VM 中 EOF 和 NUL 的返回值均为零。

M 扩展仅实现 `mul`；`div/divu/rem/remu/mulh*` 未实现。完整清单见
[LIMITATIONS.md](LIMITATIONS.md)。
