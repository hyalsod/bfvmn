# stage1 —— 三磁带 32 位 Brainfuck

[English](README.md)

stage1 位于 RV32I 和标准 Brainfuck 之间。它仍然是类 Brainfuck 语言（三条磁带、
每条一个指针、循环指令），但增加了 32 位 cell、字级运算、绝对下标操作数和立即数
操作数。这样的组合让上层编译器得到一台寄存器机器，同时让到标准 Brainfuck 的
polyfill 保持小而规整。

`SPEC.md` 是权威语言规范，所有实现必须遵循它。

## 文件

| 文件 | 作用 |
| --- | --- |
| `SPEC.md` | 语言规范（权威） |
| `ref_s1.py` | 实现完整规范的 Python 参考解释器 |
| `s1_to_bf.py` | polyfill：stage1 → stage0（标准 Brainfuck） |
| `bfcore.py` | BF 代码缓冲与绝对磁头位置追踪，宏库的基类 |
| `bytebf.py` | 4×8-bit 字节通道宏库 |
| `wordops.py` | 32 位运行时字运算（两个操作数都是运行时值） |
| `runtimeops.py` | 运行时位运算 / 移位 / 比较 |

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
| 间接字访存 | `fN@k` `FN@k` |
| 字节通道 | `pN=j`（取第 j 字节）/ `PN=j`（插入第 j 字节） |
| 数据 | `YN@k:hex` |

### 三种操作数形态

| 形态 | 语法 | 操作数 | 运算后 |
| --- | --- | --- | --- |
| 邻接 | `qN` | `tape[P+1]` | 清零 |
| 立即数 | `qN#5` | 常量 5 | 不适用 |
| 绝对下标 | `qN@7` | `tape[7]` | 保留 |

绝对下标让 stage1 成为可用的编译目标：编译器能把寄存器、临时值放在编译期已知的
固定地址上，所有运算都变成静态偏移访问，而不需要在运行期把值搬到彼此旁边。邻接
操作数用于前一条传送指令刚产生的短生命周期值。

完整语义、副作用、字面量语法与性能要求见 `SPEC.md`。

## polyfill 约束

`s1_to_bf.py` 覆盖规范的一个子集；未实现的指令显式报错，不静默生成错码。覆盖率见
[../LOWERING.zh.md](../LOWERING.zh.md) 与 [../LIMITATIONS.zh.md](../LIMITATIONS.zh.md)。

核心设计：stage1 的指针是编译期常量（`>N` / `<N` 每次移动一格，`[N` / `]N` 进出
时指针相同），因此翻译是纯静态的，`>N` / `<N` 不生成任何 BF 代码。32 位值存成
4 个 8 位 cell，字节运算直接使用 BF cell。布局与成本模型见
[../LOWERING.zh.md](../LOWERING.zh.md) 和 [../REPRESENTATION.zh.md](../REPRESENTATION.zh.md)。

参考解释器同时是测试基准：`tests/test_translation.py` 和 polyfill 测试会在相同
stage1 程序上运行两种实现，比较磁带内容、输出和步数。
