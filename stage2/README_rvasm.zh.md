# stage2/rvasm.py —— RV32I 汇编器 + 链接器

[English](README_rvasm.md)

纯 Python 3 标准库实现，不依赖第三方包。

它把 GCC 产出的 GNU as 语法 `.s` 文件汇编成平坦二进制镜像和符号表 JSON，供下游
stage1 编译器使用。

```
C 源码
  │  riscv-none-elf-gcc -march=rv32i -mabi=ilp32 -O2 -nostdlib -ffreestanding -mno-relax -S
  ▼
RV32I 汇编 (.s, GNU as 语法)
  │  stage2/rvasm.py
  ▼
平坦二进制镜像 (.bin) + 符号表 (.json)
  │  stage2/rv32i_to_s1.py
  ▼
stage1 程序 → BF
```

## 1. 快速开始

用 `-mno-relax` 把 C 编译成汇编：

```powershell
riscv-none-elf-gcc -march=rv32i -mabi=ilp32 -O2 -nostdlib -ffreestanding -mno-relax -S foo.c -o foo.s
```

不支持链接期松弛。加 `-mno-relax` 后 GCC 输出 `.option norelax`，不会把 `call`
缩成单条 `jal`。不加该选项时 GCC 可能生成需要重定位收缩的序列，本工具会明确报错。

汇编并链接：

```powershell
python stage2/rvasm.py foo.s -o foo.bin --sym foo.json --base 0x0 --entry main
```

成功时在 stdout 打印摘要（`-q` 关闭）：基址、节区布局、入口地址、符号数、镜像
大小、地址空间总需求（含 `.bss`）和符号表路径。

## 2. 命令行

```
python stage2/rvasm.py <input.s> -o <out.bin> [选项]

位置参数
  input.s               输入的汇编文件（GCC 输出）

必选
  -o, --output PATH     输出的平坦二进制镜像

可选
  --sym PATH            输出的符号表 JSON
  --base ADDR           镜像基址，默认 0x0（支持 0x 前缀与十进制）
  --entry NAME          入口符号名，默认 main
  -q, --quiet           不打印摘要
```

退出码：`0` 成功；`1` 汇编错误（打印带行号的错误）；`2` I/O 或参数错误。未知
指令、伪操作、符号以及越界立即数都会硬报错。

## 3. 输出格式

### 3.1 平坦二进制

节区按固定顺序排布，与真实 `ld` 使用等价链接脚本的结果一致：

| 顺序 | 节区 | 写入文件 |
| --- | --- | --- |
| 1 | `.text`、`.text.*`、`.init`、`.fini` | 是 |
| 2 | `.rodata`、`.rodata.*`、`.srodata` | 是 |
| 3 | `.data`、`.data.*`、`.sdata` | 是 |
| 4 | `.bss`、`.bss.*`、`.sbss` | 否（只占地址空间） |

同一类别内部遵循真实 `ld` 的通配符顺序（如 `.bss` 在 `.sbss` 之前，`.data` 在
`.sdata` 之前），这会影响符号地址和 `%lo(sym)` 立即数。

- 镜像长度截断到最后一个有内容节区的末尾；`.bss` 不产生文件字节。
- 节区之间不强制对齐，只遵循 `.align` / `.balign` / `.p2align` 以及代码节至少
  4 字节对齐的要求。
- 可执行节区的对齐填充遵循 `gas`：1 字节 nop（`00`）、2 字节 `c.nop`（`01 00`）、
  4 字节 `addi x0,x0,0`（`13 00 00 00`）。数据节区填 `0x00`。
- 可执行节区大小向上补齐到节区对齐值。

### 3.2 符号表 JSON

```json
{
  "symbols": {
    "main": {"addr": 308, "size": 176, "type": "func", "section": ".text.startup",
             "global": true},
    "g_counter": {"addr": 484, "size": 4, "type": "object", "section": ".bss",
                  "global": true},
    ".LC0": {"addr": 400, "size": 14, "type": "notype", "section": ".rodata.str1.4",
             "local": true}
  },
  "sections": {
    ".text": {"addr": 0, "size": 308, "flags": "ax", "nobits": false},
    ".bss":  {"addr": 484, "size": 320, "flags": "aw", "nobits": true}
  },
  "entry": "main",
  "image_size": 484,
  "base": 0,
  "mem_size": 808,
  "instructions": [
    {"addr": 0, "size": 4, "line": 12, "text": "addi\tsp,sp,-32", "section": ".text"},
    {"addr": 4, "size": 8, "line": 13, "text": "call\tfoo", "section": ".text"}
  ]
}
```

| 字段 | 含义 |
| --- | --- |
| `symbols[name].addr` | 符号绝对地址（含 `--base`） |
| `symbols[name].size` | `.size` 给出的字节数；未知为 0 |
| `symbols[name].type` | `func` / `object` / `notype`（来自 `.type`） |
| `symbols[name].section` | 所在节区名 |
| `symbols[name].global` | 全局符号才有（来自 `.globl`） |
| `symbols[name].local` | 编译器内部标签才有（`.L*`、`.LANCHOR*`、`CSWTCH*`） |
| `sections[name]` | `addr`、`size`、`flags`（`awx` 子集）、`nobits` |
| `entry` | 入口符号名（不是地址） |
| `image_size` | 二进制文件字节数（不含 `.bss`） |
| `base` | 镜像基址 |
| `mem_size` | 地址空间总需求（含 `.bss`） |
| `instructions` | 可执行节指令清单：`addr`、`size`（伪指令可能为 8 字节）、`line`（`.s` 行号）、`text`、`section`；代码热力图用它把 BF 区间反查到汇编行 |

符号按 `(addr, name)` 升序排列，便于二分查找。

一个简单输入及其布局可以说明各字段的含义：

```
    .text
    .globl main
main:
    addi sp, sp, -16
    li   a0, 0x12345678
    call foo
    ret
    .data
g:  .word 42
```

以 `--base 0 --entry main` 运行 `rvasm.py` 后，`.text` 从地址 0 开始，`main` 位于
0；`li` 占 8 字节，`call foo` 占 8 字节；`.data` 位于 `.text` 对齐后的末尾，
`g` 的类型是 `object`，所属节区为 `.data`。`instructions` 列表为每条可执行指令
记录一条，带 `.s` 行号，因此热力图工具可以把 BF 区间反查到生成它的源码行。

## 4. 支持的语法

### 4.1 伪操作

| 类别 | 支持 |
| --- | --- |
| 节区 | `.text` `.data` `.bss` `.rodata` `.section` `.pushsection` `.popsection` `.previous` |
| 符号 | `.globl` `.global` `.local` `.weak` `.extern` `.set` `.equ` `.equiv` `.comm` `.lcomm` |
| 元数据 | `.type` `.size` `.file` `.ident` `.option` `.attribute` `.loc` |
| 对齐 | `.align` `.balign` `.p2align`（RISC-V 上 `.align N` 表示对齐到 `2^N` 字节） |
| 数据 | `.byte` `.half` `.short` `.word` `.long` `.int` `.2byte` `.4byte` `.8byte` `.quad` `.dword` `.float` `.double` |
| 块 | `.zero` `.space` `.skip` `.fill` |
| 字符串 | `.string` `.asciz` `.ascii`（支持 `\n`、`\t`、`\0`、`\xHH`、`\NNN` 等转义） |
| 忽略 | 全部 `.cfi_*` 调试指令、`.section .note.GNU-stack` 等 |

### 4.2 表达式

支持 C 风格整数表达式：`+ - * / % << >> & | ^ ~`、括号、一元负号、`.`（当前
地址）、字符常量 `'a'`、数字局部标签 `1f` / `1b`。

### 4.3 基础指令

```
lui auipc jal jalr
beq bne blt bge bltu bgeu
lb lh lw lbu lhu  sb sh sw
addi slti sltiu xori ori andi  slli srli srai
add sub sll slt sltu xor srl sra or and
mul mulh mulhsu mulhu div divu rem remu
fence ecall ebreak
```

### 4.4 伪指令

| 伪指令 | 展开 |
| --- | --- |
| `nop` | `addi x0, x0, 0` |
| `li rd, imm` | 小立即数 → `addi`；否则 `lui` [+ `addi`]，4 或 8 字节 |
| `mv rd, rs` | `addi rd, rs, 0` |
| `not rd, rs` | `xori rd, rs, -1` |
| `neg rd, rs` | `sub rd, x0, rs` |
| `seqz rd, rs` | `sltiu rd, rs, 1` |
| `snez rd, rs` | `sltu rd, x0, rs` |
| `sltz rd, rs` | `slt rd, rs, x0` |
| `sgtz rd, rs` | `slt rd, x0, rs` |
| `sgt rd, rs, rt` | `slt rd, rt, rs` |
| `sgtu rd, rs, rt` | `sltu rd, rt, rs` |
| `beqz` `bnez` `blez` `bgez` `bltz` `bgtz` | 对应基础分支（`x0` 占位） |
| `bgt` `ble` `bgtu` `bleu` | 交换操作数的对应基础分支 |
| `j label` | `jal x0, label` |
| `jr rs` | `jalr x0, rs, 0` |
| `ret` | `jalr x0, ra, 0` |
| `jal label` | `jal ra, label` |
| `call sym` | `auipc ra, %pcrel_hi(sym)` + `jalr ra, ra, %pcrel_lo(sym)` |
| `tail sym` | `auipc t1, ...` + `jalr x0, t1, ...`（改写 `t1`） |
| `la rd, sym` / `lla rd, sym` | `auipc rd, ...` + `addi rd, rd, ...` |
| `lw/lb/lbu/lh/lhu rd, sym` | `auipc rd, ...` + `l* rd, %pcrel_lo(sym)(rd)` |
| `sw/sb/sh rs, sym` | `auipc t1, ...` + `s* rs, ...(t1)`（借用 `t1`） |

`beqz` 这类条件分支在目标超出 ±4 KiB 时自动展开为「反向分支 + `jal`」（4 → 8
字节）。`jal` 超出 ±1 MiB 报错。

### 4.5 重定位修饰符

GCC 15 即使加了 `-mno-relax` 也会输出显式重定位：

- `%hi(sym)` / `%lo(sym)` —— 配合 `lui` + `addi`/`lw`/`sw`
- `%pcrel_hi(sym)` / `%pcrel_lo(label)` —— PC 相对寻址

两者都完整支持，与真实工具链逐字节一致。未知修饰符报错。

## 5. 不支持的内容

| 内容 | 原因 |
| --- | --- |
| A / F / D / C / Zbb 扩展 | 超出 RV32I + M 范围 |
| CSR 指令（`csrr`/`csrw`/…） | 镜像里没有 CSR 状态模型 |
| `fence.i` | 属于 Zifencei 扩展 |
| 链接期松弛 | 需要跨节区收缩，请用 `-mno-relax` 编译 |
| 未知指令 / 伪操作 | 报错并给出行号 |
| 未定义符号 | 报错；libgcc 辅助函数名会额外给出提示 |

## 6. 作为模块使用

```python
import sys; sys.path.insert(0, "stage2")
import rvasm

# 整文件汇编
res = rvasm.assemble(open("foo.s", encoding="utf-8").read(),
                     "foo.s", base=0x0, entry="main")
res.image          # bytes：平坦镜像
res.symbol_json    # dict：与 JSON 文件内容相同
res.symbols["main"]["addr"]
res.sections       # [{"name": ".text", "addr": 0, "size": ..., "nobits": False, ...}]
res.entry_addr
res.mem_size       # 含 .bss 的地址空间需求
res.warnings       # list[str]

# 增量汇编单条语句（供模拟器 / 调试器 / JIT 使用）
code, relocs = rvasm.assemble_one("li a0, 0x12345678", pc=0x1000,
                                  symbols={"foo": 0x200}, labels={"bar": 0x300})
# code   -> b'...'          未解析符号按 0 编码
# relocs -> [{"offset": 0, "size": 4, "kind": "pcrel_hi",
#             "symbol": "foo", "addend": 0}]
```

导出的表：

| 名字 | 用途 |
| --- | --- |
| `ENCODINGS` | `{助记符: {"fmt", "opcode", "funct3", "funct7"}}`，覆盖全部基础指令 |
| `PSEUDO_ENCODINGS` | `{伪指令: {"expand": [...], "size": ...}}`，展开规则描述 |
| `DECODE_TABLE` | `{(opcode, funct3, funct7): 助记符}`，供反汇编 / 模拟器使用 |
| `REGISTERS` | `{寄存器名: 编号}`，含 ABI 名与 `xN` 名 |

`assemble_one` 约定：

- 未知符号按 0 编码并记入 `relocs`，由调用方回填；
- 未知指令仍然抛 `AsmError`；
- `1f` / `1b` 数字局部标签只在单条语句内部有效。

## 7. 实现要点

```
解析 (Parser)          .s 文本 → 节区 → 条目列表
   ↓
迭代布局 (layout)      反复计算符号地址与条目长度直到不动点
   ↓                   （li 与超范围分支在 4 / 8 字节之间变化）
发射 (emit)            符号全部确定 → 逐条编码 → 拼接节区 → 平坦镜像
   ↓
符号表 (build_symbol_table)
```

- 三阶段而非两遍：伪指令长度可变，布局需要迭代到收敛（`MAX_LAYOUT_PASSES = 24`，
  正常输入 2 轮稳定）。每轮开始时解析器已经生成条目列表；布局重新计算地址和条目
  长度（例如 `li` 在 4 / 8 字节之间切换，或条件分支展开为反向分支加 `jal`），
  下一轮使用新地址，直到不再变化。
- 没有重定位表：汇编即链接，符号在发射阶段全部确定。在定义之前使用的符号会从
  最后一轮布局得到最终地址，`%hi` / `%lo` / `%pcrel_*` 在编码时直接填入。
- `%pcrel_lo` 配对：先扫描所有 `auipc rd, %pcrel_hi(sym)` 建立「auipc 地址 →
  符号」映射，`%pcrel_lo(label)` 再按 label 地址反查。这对应 RISC-V ABI 中低
  重定位指向匹配 `auipc` 指令标签的约定。
- `li` 边界：`-2048..2047` 用单条 `addi`；更大时用 `lui`+`addi`，`lo12 == 0`
  时只发 `lui`（长度可能为 4 或 8 字节）。
- `lui` / `auipc` 的立即数语义与 `gas` 一致：立即数直接是 20 位字段值，范围
  `0..0xFFFFF`，不移位（`lui a0, 0x12345` → `0x12345000`）。
- 源码按 UTF-8 读取，非法字节用 `replace` 容错；控制台输出只放宽 `errors`，
  不改编码，以适配中文 Windows 的 GBK 控制台。

## 8. 测试

```powershell
python tests/test_rvasm.py
```

`test_rvasm.py` 用真实 GCC 编译 C 片段，再用 `rvasm` 汇编；同时用真实 `gas` +
`ld` 按上述节区顺序链接，逐字节比较两份镜像，并用 `objdump` 逐条比对反汇编的
助记符与操作数。还覆盖手写 `.s` 用例、对齐与节区顺序、错误路径和 CLI。工具链
查找顺序：`RVASM_TOOLCHAIN` → `build/tc/x/xpack-riscv-none-elf-gcc-15.2.0-1/bin`
→ `PATH` 上的 `riscv-none-elf-gcc`。
