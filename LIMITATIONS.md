# 已实现 / 未实现（如实清单）

本文件列出当前代码**真正支持**什么、**不支持**什么，以及原因。
所有「已实现」项都有对应测试（见 `tests/`）。

## 一、端到端：C → Brainfuck（**已跑通**）

```
C 源码 --gcc(riscv-none-elf-gcc 15.2.0, -march=rv32i)--> .s
       --tools/rvasm.py--> 平坦镜像 + 符号表
       --stage3/rv32i_to_s1.py--> stage1 程序
       --stage1/s1_to_bf.py--> 标准 Brainfuck
       --tools/bf_run.c--> 真实执行
```

### 已验证为正确的 C 程序（`tests/test_e2e.py`）

| 用例 | 内容 | 期望 | 结果 |
| --- | --- | --- | --- |
| 算术/位运算 | `+ - & \| ^ << >>` 与取负 | 60 | ✅ 参考解释器与 BF 双向一致 |
| 单层 for 循环 | `Σi, i<10` | 45 | ✅ |
| 比较/条件 | `< > == != <=` >= 与三目 | 13 | ✅ |
| 嵌套循环 | 双层 for 计数 | 12 | ✅ |
| 函数调用 | `add3(1,2,3)*2` | 12 | ✅ |
| M 扩展乘法 | `mul_(6,7)`（rv32im） | 42 | ✅ |
| 递归（fib） | `fib(10)` | 55 | ✅ |
| ecall 输出 | `putc('H','i','!','\n')` | `Hi!\n` | ✅ 真实输出 4 字节 |

数组、子字写入和 MD5 多块输入另见 `tests/test_array.py`、`tests/test_md5.py`。

## 二、RV32I 指令覆盖（stage3）

### 已实现

| 类别 | 指令 |
| --- | --- |
| 上立即数 | `lui` `auipc` |
| 跳转 | `jal` `jalr` |
| 分支 | `beq` `bne` `blt` `bge` `bltu` `bgeu` |
| OP-IMM | `addi` `slti` `sltiu` `xori` `ori` `andi` `slli` `srli` `srai` |
| OP | `add` `sub` `sll` `slt` `sltu` `xor` `srl` `sra` `or` `and` |
| 系统 | `ecall`（服务 1=exit / 2=putc / 3=getc）、`ebreak` |
| **M 扩展** | `mul`（32 位低乘；已在 `tools/rvasm.py` 与 stage3 实现并端到端验证） |
| 其它 | `fence`（空操作） |

支持 `lb/lh/lw/lbu/lhu` 和 `sb/sh/sw`，地址范围见下节。

### 未实现

| 项 | 原因 |
| --- | --- |
| M 扩展的 `div/divu/rem/remu/mulh*` | `mul` 已实现；其余需要除法宏（可用移位减法），未做 |
| `fence.i`、CSR、异常、中断 | 不在 RV32I 基本整数子集内 |

## 三、内存和输入输出

- RAM 为 `0x10000..0x100ff`，初始 sp 为 `0x100c0`。静态栈地址越界会报错。动态寻址展开为逐槽比较，未命中时读零或忽略写入。只支持自然对齐的访问。
- 通过节区元数据识别 `.text*`、`.rodata*` 和 `.srodata*`。字符串和常量表使用只读映射，尚未实现可写全局节与堆分配。
- ecall 3 按需读入一个字节，EOF 返回 0。示例的 `printf` 在 C 层用 ecall 2 输出，支持文本、`%%`、`%s`、`%c`，不含完整 libc 的数值和宽度格式化。

## 四、stage1 指令覆盖（`s1_to_bf.py`）

| 类别 | 已实现 |
| --- | --- |
| 基础 | `+ - > < [ ] . , z ~` |
| 立即数 | `k a b A O X q r & \| ^ G H I L J` + `#imm` |
| 绝对下标 | `c w q r & \| ^ * s t` + `@k` |
| 双操作数 | `q r & \| ^ * s t c w x`（操作数在 P+1） |
| 未实现 | `M D E`（乘除）、`p P`（字节通道指令） |

其中 `s`/`t`（32 位运行时比较）是分派与分支的关键，代价 O(256²) 常数。

## 五、性能实测

| 项 | 数值 |
| --- | --- |
| fib(10) C 程序 | stage1 6938 步 |
| 同上 BF 文件 | 1.63 MB |
| 同上 BF 执行 | 约 4600 万 BF 步，0.08 秒 |
| Hello（4 字节输出） | 874 KB BF，4350 万步，0.08 秒 |
| 每条 32 位 stage1 加法 | 约 4.5 KB BF / 约 16000 步 |

BF 解释器速度约 5~11 亿步/秒（`tools/bf_run.c`，折叠优化）。

## 六、与原始目标对照

| 目标 | 状态 |
| --- | --- |
| stage0 = 标准 BF | ✅ |
| stage1 = 三磁带 32 位 BF + **4×8bit 字节通道** | ✅ 字节通道是内部表示；`p/P` 语义保留在规范里 |
| 中间 stage | ✅ stage3（RV32I→stage1）承担 |
| 倒数第二层接近完整 RV32I | ✅ 含固定 RAM 和只读常量访问 |
| 前端用真 gcc | ✅ riscv-none-elf-gcc 15.2.0，rv32i |
| 每层可在下一层运行 | ✅ 有翻译器 + 差分测试 |
| 性能作为一等约束 | ✅ 实测数据驱动（见 REPRESENTATION.md 的自我推翻） |
| 端到端 CLI 产出可运行 .bf | ✅ `compiler.py` |
| 测试套件 | ✅ 见 README |
