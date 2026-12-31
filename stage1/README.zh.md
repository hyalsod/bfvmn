# stage1 —— 三磁带 32 位 Brainfuck

[English](README.md)

stage1 位于 RV32I 和标准 Brainfuck 之间。它仍然是类 Brainfuck 语言（三条磁带、
每条一个指针、循环指令），但增加了 32 位 cell、字级运算、绝对下标操作数和立即数
操作数。这样的组合让上层编译器得到一台寄存器机器，同时让到标准 Brainfuck 的
polyfill 保持小而规整。

[SPEC.zh.md](SPEC.zh.md) 定义语言及其指令语义。

## 文件

| 文件 | 作用 |
| --- | --- |
| [SPEC.zh.md](SPEC.zh.md) | 语言规范（权威） |
| [ref_s1.py](ref_s1.py) | Python 参考解释器 |
| [s1_to_bf.py](s1_to_bf.py) | stage1 → stage0（标准 Brainfuck） |
| [bfcore.py](bfcore.py) | BF 代码缓冲与绝对磁头位置追踪，宏库的基类 |
| [bytebf.py](bytebf.py) | 4×8-bit 字节通道宏库 |
| [wordops.py](wordops.py) | 32 位运行时字运算（两个操作数都是运行时值） |
| [runtimeops.py](runtimeops.py) | 运行时位运算、移位与比较 |

## 语言概要

三条独立磁带 `1` `2` `3`，各有自己的数据指针，初始指向 0。cell 为 32 位无符号
整数，模 `2^32` 环绕。指针不得为负（`<N` 在 0 处是运行期错误）。

指令 = 操作符 + 磁带号，无空格：`+1`、`[2`、`>3`、`.1`。例如 `+1+1+1` 把 tape 1
当前 cell 加 3，`>1#4` 一条指令把 tape 1 指针右移四格，`z2` 清零 tape 2 的当前
cell。

| 类别 | 指令 |
| --- | --- |
| 基础 | `+N` `-N` `>N` `<N` `[N` `]N` `{N` `}N` `.N` `,N` |
| 字级二元 | `q r & \| ^ * u d e s t` |
| 字级一元 | `~ g h i n z` |
| 传送 | `c w x` |
| 立即数 | `kN#v` `aN#v` … `JN#v`（十进制 / `0x` / `0b`） |
| 绝对下标 | `qN@k` `cN@k` `wN@k` …（编译期常量下标） |
| 间接字访存 | `fN@k` / `FN@k`（16 位索引）、`fN%k` / `FN%k`（24 位索引） |
| 字节通道 | `pN=j`（取第 j 字节）/ `PN=j`（插入第 j 字节） |
| 数据 | `YN@k:hex` |

### 二元运算的三种操作数形态

| 形态 | 语法 | 操作数 | 运算后 |
| --- | --- | --- | --- |
| 邻接 | `qN` | `tape[P+1]` | 清零 |
| 立即数 | `qN#5` | 常量 5 | 不适用 |
| 绝对下标 | `qN@7` | `tape[7]` | 保留 |

绝对下标让编译器能把寄存器和临时值放在固定地址。间接访问时，当前字提供
索引，下一个字存放数据。例如，`k1#3 f1%65536` 把单元 65539 的值读到下一格，
stage1 指针保持不变。基址限制与掩码规则见 [SPEC.zh.md](SPEC.zh.md)。

## polyfill 约束

遇到未支持的指令时，翻译器会报错。覆盖范围见 [LOWERING.zh.md](../LOWERING.zh.md)
与 [LIMITATIONS.zh.md](../LIMITATIONS.zh.md)。

翻译器在编译期记录 stage1 指针，指针移动指令本身不生成 BF。每个循环体必须
恢复三个指针。直接操作把 BF 磁头移到已知的字节位置，间接访问通过循环到达
目标字并返回。每个字占用四个字节通道。布局与成本模型见
[LOWERING.zh.md](../LOWERING.zh.md) 和 [REPRESENTATION.zh.md](../REPRESENTATION.zh.md)。

[翻译测试](../tests/test_translation.py) 在同一份 stage1 程序上对比生成的 BF
与[参考解释器](ref_s1.py) 的执行结果。
专项测试覆盖[复制与比较的合并](../tests/test_codegen_s1.py)和
[间接访问与稀疏初始化](../tests/test_indexed_walk.py)。
