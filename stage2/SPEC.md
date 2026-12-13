# stage2 规范：SC-BF（Static-Cell Brainfuck，静态单元 32 位 BF）

stage2 是 stage1 与 stage3(RV32I) 之间的**中间层**。它存在的理由是：
把「任意 CFG 控制流 → 结构化 BF 循环」这件难事，**只做一次**，做在一个通用语言里，
而不是在每个上层语言的编译器里重复做。

- 向下：`stage2/s2_to_s1.py` 把 SC-BF 翻译成 stage1（三磁带 32 位 BF）。
- 向上：`stage3/rv32i_to_s2.py` 把 RV32I 编译成 SC-BF。

## 1. 数据模型

### 1.1 静态单元（cells）
- 一个由**编译期常量下标**寻址的 32 位单元数组，`c0 c1 c2 ...`，数量由 `.cells N` 声明。
- 每个单元 32 位无符号，模 `2^32`。
- 初值全 0。
- 访问静态单元的代价：`s2_to_s1` 会把 c_k 映射到 stage1 tape1 的固定槽位，
  因此访问是**静态位移**，与运行时数值无关。

### 1.2 RAM（游标寻址的线性数组）
- 一个线性 32 位数组 `RAM[0 .. .ram N-1]`，由**游标** `cur` 寻址，`cur` 初值 0。
- `seek imm`：`cur += imm`（imm 为编译期常量，可负）
- `seekr cX`：`cur += cX`（**运行时**值；这是动态地址的来源）
- `ld cX`：`cX = RAM[cur]`
- `st cX`：`RAM[cur] = cX`
- `cur` 不是普通单元，不能被直接读写；只能通过 `seek` / `seekr`。
- 约束：`0 <= cur < .ram N` 必须由**上层保证**；越界为未定义行为。
  （`s2_to_s1` 不插入越界检查，以节省开销。）

### 1.3 单元分配约定
`.cells N` 之后，c0..c(N-1) 可供程序任意使用。`s2_to_s1` 可能额外申请少量
**内部私有单元**（用于控制流与临时值），数量在 SPEC 中不固定，翻译器自行决定
（从 `.cells` 声明的 N 之后继续编号，不影响用户可见的 c0..c(N-1)）。

## 2. 指令集

所有指令一行一条，`#` 起注释。空白分隔。操作数顺序：**目标在前**。

### 2.1 数据传送与常量
| 指令 | 语义 |
| --- | --- |
| `set cA, imm` | `cA = imm`（imm：十进制，或 `0x` 十六进制，32 位截断） |
| `mov cA, cB` | `cA = cB` |
| `swap cA, cB` | 交换 |
| `clear cA` | `cA = 0` |

### 2.2 算术 / 逻辑（目标 ← 目标 op 源）
| 指令 | 语义 |
| --- | --- |
| `add cA, cB` | `cA = cA + cB` |
| `sub cA, cB` | `cA = cA - cB` |
| `and cA, cB` | |
| `or  cA, cB` | |
| `xor cA, cB` | |
| `not cA` | `cA = ~cA` |
| `mul cA, cB` | 无符号低 32 位乘法（即 RV32I `mul`） |
| `mulh cA, cB` | 有符号×有符号高 32 位（RV32I `mulh`） |
| `mulhu cA, cB` | 无符号×无符号高 32 位 |
| `mulhsu cA, cB` | 有符号×无符号高 32 位 |
| `divu cA, cB` | 无符号除（除 0 时结果 `0xFFFFFFFF`） |
| `remu cA, cB` | 无符号取余（除 0 时结果 `cA`） |
| `div cA, cB` | 有符号除（除 0 → `0xFFFFFFFF`） |
| `rem cA, cB` | 有符号取余（除 0 → `cA`） |
| `slt cA, cB` | 有符号比较：`cA = (i32)cA < (i32)cB ? 1 : 0` |
| `sltu cA, cB` | 无符号比较：`cA = cA < cB ? 1 : 0` |
| `eqz cA, cB` | `cA = (cB == 0) ? 1 : 0` |
| `nez cA, cB` | `cA = (cB != 0) ? 1 : 0` |

> 注意 `slt`/`sltu`/`eqz`/`nez` 的语义**先算结果再写 cA**，即源可以等于目标
> （`slt c0, c0` 表示 `c0 = (c0 < c0) ? 1 : 0`）。

### 2.3 移位（移位量是**编译期常量**）
| 指令 | 语义 |
| --- | --- |
| `shl cA, n` | `cA = cA << n`（`n = 0..31`） |
| `shr cA, n` | 逻辑右移 |
| `sar cA, n` | 算术右移（有符号） |

> 需要**运行时**移位量时（RV32I 的 `sll/srl/sra` 寄存器版），上层用循环展开：
> 见 §4.1。

### 2.4 RAM 访问
| 指令 | 语义 |
| --- | --- |
| `seek imm` | `cur += imm` |
| `seekr cX` | `cur += cX` |
| `ld cX` | `cX = RAM[cur]` |
| `st cX` | `RAM[cur] = cX` |

### 2.5 输入输出
| 指令 | 语义 |
| --- | --- |
| `in cX` | `cX = 读入的一个字节`（EOF 为 0；高 24 位清零） |
| `out cX` | 输出 `cX & 0xFF` |

### 2.6 控制流
| 指令 | 语义 |
| --- | --- |
| `label:` | 定义标签（可单独成行，也可 `label: jmp other`） |
| `jmp L` | 无条件跳转 |
| `jz cA, L` | `cA == 0` 则跳转 |
| `jnz cA, L` | `cA != 0` 则跳转 |
| `halt` | 结束程序 |

- 标签名：`[A-Za-z_.$][A-Za-z0-9_.$]*`。
- 控制流是**任意 CFG**，不要求结构化。
- 程序从**第一条可执行指令**开始执行。
- `halt` 之后不再执行。

## 3. 与 stage1 的语义对应

| SC-BF | stage1 实现方式 |
| --- | --- |
| `cK` | stage1 tape1 的固定槽位（编译期地址） |
| `set/mov/add/...` | 静态位移 + stage1 字级运算指令 |
| `shl/shr/sar n` | 展开为 n 次 `g1` / `h1` / `i1` |
| `seek imm` | 静态位移 |
| `seekr cX` | **按位分解**：对 cX 的每一位，若为 1 则静态平移 `2^i` 个槽位（代价 O(distance)） |
| `ld/st` | 在 tape1 的 RAM 区做静态位移读写 |
| `jmp/jz/jnz` | 见 §3.1 |
| `in/out` | `,1` / `.1` |

### 3.1 任意 CFG 如何变成结构化 BF
`s2_to_s1` 采用 **PC 分派**：

1. 每个标签是一个基本块，编号 `0..B-1`。
2. 维护一个「选择器」单元 `sel`（私有 cell）。
3. 外层包一个「永远循环」的 stage1 循环（用私有标志 `run`，`halt` 时清零）。
4. 循环体是**平衡二叉分派树**：在 `sel` 上做二分比较，把执行权交给叶子块。
   缩到单块后直接展开该块代码。
5. 块末的 `jmp/jz/jnz` 把 `sel` 设为后继块编号；顺序直落（fallthrough）同样处理。
6. 叶子块结束时必须**退出所有外层分派循环**：由于每个叶子知道自己的祖先链，
   可以静态地把自己的所有祖先「守卫单元」清零，从而让所有循环自然结束。

分派代价 O(log B)。这是把任意 CFG 变成结构化 BF 的标准做法。

## 4. 上层（RV32I）如何使用本层

### 4.1 运行时移位
RV32I `sll rd, rs1, rs2`（移位量在寄存器里）：
```
# 结果 = 0；把 rs1 左移 rs2 次（rs2 = 0..31 由 ISA 保证只取低 5 位）
mov rd, rs1
loop: jz rs2, done
      shl rd, 1
      sub rs2, one
      jmp loop
done:
```
代价 O(32)。

### 4.2 动态地址
RV32I `lw rd, off(rs1)`（小端，字节地址）：
```
mov  tmp, rs1
add  tmp, off            # 有效字节地址（off 为常量，可能有符号）
shr  tmp, 2              # 字地址（字对齐时低 2 位为 0）
seekr tmp                # 游标移动到该字
ld   rd
seekr neg(tmp)           # 游标回到 0 —— 见下
```
**关键约定**：上层必须保证每次 `ld/st` 之后把 `cur` 恢复到一个已知基准，
否则后续静态 `seek` 的语义会漂移。推荐做法：**把 `cur` 当作绝对游标，
所有 RAM 访问前用 `seek <绝对偏移>` 定位**——但 `seek` 是累加的，所以需要
「归零」。为此 SC-BF 提供：
- `seekz`：`cur = 0`（**必须实现**，语义：把游标复位到 0）

实现提示：`s2_to_s1` 需要能在 O(1)/O(chunk) 时间内复位游标。做法是在 RAM 区
每 256 个字放一个「归位标记」…… 见 `s2_to_s1.py` 的实现说明。若代价过高，
`seekz` 可由上层用「记录上次 seek 总量并用 `seek -delta` 抵消」的方式规避，
但 `seekr` 的动态部分无法静态抵消，因此 **`seekz` 必须真实实现**。

| 指令 | 语义 |
| --- | --- |
| `seekz` | `cur = 0` |

## 5. 示例

把 RV32I 的
```
addi x1, x0, 5
add  x2, x1, x1
```
编译成 SC-BF（假设 x0=c0（恒 0），x1=c1，x2=c2）：
```
set c1, 5
add c2, c1        # c2 = 原 c2 + c1 —— 需先把 c2 清零
```
实际生成：
```
set c1, 5
clear c2
add c2, c1
add c2, c1
```

一个循环（RV32I 层的 `for` 会被 gcc 编译成基本块）：
```
  set c3, 0
L0:
  set c4, 10
  slt c5, c3, c4        # c5 = (c3 < 10)
  eqz c5, c5            # c5 = (c5 == 0)
  jnz c5, LEND
  add c6, c3
  add c3, c7            # c7 = 1
  jmp L0
LEND:
  halt
```
