# stage2/rvasm.py —— RV32I 汇编器 + 链接器

纯 Python 3 标准库实现，**不需要 pip 安装任何包**。

它把真实 GCC 产出的 GNU as 语法 `.s` 文件汇编成一个**平坦二进制镜像**，
外加一份**符号表 JSON**，供下游的 Brainfuck / stage1 代码生成器使用。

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

---

## 1. 快速开始

### 1.1 编译 C 到汇编

```powershell
$tc = 'C:\Data\code\bfvmn\build\tc\x\xpack-riscv-none-elf-gcc-15.2.0-1\bin'
& "$tc\riscv-none-elf-gcc.exe" -march=rv32i -mabi=ilp32 -O2 `
    -nostdlib -ffreestanding -mno-relax -S foo.c -o foo.s
```

> **必须加 `-mno-relax`。**
> 链接期松弛（linker relaxation）不在本工具范围内。加上 `-mno-relax` 后
> GCC 会输出 `.option norelax`，并放弃把 `call` 缩成单条 `jal`。
> 不加这个选项时 GCC 可能生成需要重定位收缩的代码序列，本工具会明确报错而不是
> 静默生成错误镜像。

### 1.2 汇编 + 链接

```powershell
python stage2/rvasm.py foo.s -o foo.bin --sym foo.json --base 0x0 --entry main
```

成功时会往 stdout 打印摘要：

```
=== rvasm 汇编完成 ===
基址: 0x00000000
节区布局:
  .text                  地址=0x00000000 大小=     308  [PROGBITS, flags=ax]
  .text.startup          地址=0x00000134 大小=     176  [PROGBITS, flags=ax]
  .bss                   地址=0x000001e4 大小=     320  [NOBITS, flags=aw]
  .sbss                  地址=0x00000324 大小=       4  [NOBITS, flags=aw]
入口: main @ 0x00000134
符号数: 24
镜像: foo.bin  文件大小=484 字节 (0x1e4)
地址空间总需求: 808 字节 (0x328)，其中 .bss 占 324 字节（不写文件）
符号表: foo.json
```

---

## 2. 命令行

```
python stage2/rvasm.py <input.s> -o <out.bin> [选项]

位置参数
  input.s              输入的汇编文件（GCC 输出）

必选
  -o, --output PATH    输出的平坦二进制镜像

可选
  --sym PATH           输出的符号表 JSON
  --base ADDR          镜像基址，默认 0x0（支持 0x 前缀与十进制）
  --entry NAME         入口符号名，默认 main
  -q, --quiet          不打印摘要
```

**退出码**：`0` 成功；`1` 汇编错误（打印带行号的错误信息）；
`2` I/O 错误或参数错误。

错误信息示例（带行号，且绝不静默降级）：

```
foo.s: 错误(第 42 行): 未知指令: 'frobnicate'（rvasm 不会静默忽略未知指令；...）
foo.s: 错误(第 87 行): 未定义的符号: __mulsi3
  提示: __mulsi3 是编译器运行时辅助函数（libgcc）。-nostdlib 下它不会被链接进来。
  规避办法：改写代码避免 64 位乘除/软浮点，或改用 -march=rv32im 让它内联成指令，...
```

---

## 3. 输出格式

### 3.1 平坦二进制

节区按固定顺序排布（与真实 `ld` 用等价链接脚本的结果**逐字节相同**）：

| 顺序 | 节区 | 是否写入文件 |
| --- | --- | --- |
| 1 | `.text`, `.text.*`, `.init`, `.fini` | ✅ |
| 2 | `.rodata`, `.rodata.*`, `.srodata` | ✅ |
| 3 | `.data`, `.data.*`, `.sdata` | ✅ |
| 4 | `.bss`, `.bss.*`, `.sbss` | ❌ 只占地址空间 |

> **同一类别内部**的排序遵循真实 `ld` 的通配符顺序，而非源码出现顺序：
> 例如 `.bss` 永远排在 `.sbss` 之前，`.data` 排在 `.sdata` 之前。
> 这一点会实际影响符号地址（进而影响 `%lo(sym)` 的立即数），
> 是 `-O0` 用例暴露出来的真实差异。

* 镜像长度**截断到最后一个有内容节区的末尾**，`.bss` 不产生文件字节。
* 节区之间**不强制对齐**，只尊重源码里的 `.align` / `.balign` / `.p2align`
  以及「代码节区至少 4 字节对齐」这一指令要求 —— 这与 `gas` + `ld` 的默认行为一致。
* 可执行节区里的对齐填充按 `gas` 的规则生成：从最小粒度开始依次用
  1 字节 nop（`00`）、2 字节 `c.nop`（`01 00`）、4 字节 `addi x0,x0,0`
  （`13 00 00 00`）。数据节区填 `0x00`。
* 可执行节区的**大小**也会向上补齐到该节区自身的对齐值（`gas` 行为）。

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
    ".text":         {"addr": 0,   "size": 308},
    ".text.startup": {"addr": 308, "size": 176},
    ".bss":          {"addr": 484, "size": 320}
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

字段说明：

| 字段 | 含义 |
| --- | --- |
| `symbols[name].addr` | 符号的**绝对地址**（已含 `--base`） |
| `symbols[name].size` | 由 `.size` 指令计算出的字节数；未知则为 0 |
| `symbols[name].type` | `func` / `object` / `notype`（来自 `.type`） |
| `symbols[name].section` | 符号所在节区名 |
| `symbols[name].global` | 仅全局符号才有此键（来自 `.globl`） |
| `symbols[name].local` | 仅编译器内部标签才有此键（`.L*` / `.LANCHOR*` / `CSWTCH*`） |
| `sections[name].addr/.size` | 节区实际地址与大小 |
| `entry` | 入口符号**名字**，不是地址 |
| `image_size` | 二进制文件字节数（不含 `.bss`） |
| `base` | 镜像基址 |
| `mem_size` | 地址空间总需求（**含** `.bss`），应据此分配模拟器内存 |
| `instructions` | 可执行节区的汇编指令清单：`addr` / `size`（伪指令可能为 8 字节）/ `line`（`.s` 行号）/ `text` / `section`；代码热力图用于把 BF 区间反查到汇编行 |

符号按 `(addr, name)` 升序排列，便于二分查找。

---

## 4. 支持的语法

### 4.1 伪操作（directives）

| 类别 | 支持 |
| --- | --- |
| 节区 | `.text` `.data` `.bss` `.rodata` `.section` `.pushsection` `.popsection` `.previous` |
| 符号 | `.globl` `.global` `.local` `.weak` `.extern` `.set` `.equ` `.equiv` `.comm` `.lcomm` |
| 元数据 | `.type` `.size` `.file` `.ident` `.option` `.attribute` `.loc` |
| 对齐 | `.align` `.balign` `.p2align`（RISC-V 上 `.align N` = 对齐到 **2^N** 字节） |
| 数据 | `.byte` `.half` `.short` `.word` `.long` `.int` `.2byte` `.4byte` `.8byte` `.quad` `.dword` `.float` `.double` |
| 块 | `.zero` `.space` `.skip` `.fill` |
| 字符串 | `.string` `.asciz` `.ascii`（支持 `\n` `\t` `\0` `\xHH` `\NNN` 等转义） |
| 忽略 | 全部 `.cfi_*` 调试信息、`.section .note.GNU-stack` 等 |

### 4.2 表达式

支持 C 语言整数表达式：`+ - * / % << >> & | ^ ~`、括号、一元负号，
以及 `.`（当前地址）、字符常量 `'a'`、数字局部标签 `1f` / `1b`。

### 4.3 基础指令（RV32I 全集）

```
lui auipc jal jalr
beq bne blt bge bltu bgeu
lb lh lw lbu lhu  sb sh sw
addi slti sltiu xori ori andi  slli srli srai
add sub sll slt sltu xor srl sra or and
fence ecall ebreak
```

### 4.4 伪指令

| 伪指令 | 展开 |
| --- | --- |
| `nop` | `addi x0, x0, 0` |
| `li rd, imm` | 小立即数 → `addi`；否则 `lui` [+ `addi`]，**4 或 8 字节** |
| `mv rd, rs` | `addi rd, rs, 0` |
| `not rd, rs` | `xori rd, rs, -1` |
| `neg rd, rs` | `sub rd, x0, rs` |
| `seqz rd, rs` | `sltiu rd, rs, 1` |
| `snez rd, rs` | `sltu rd, x0, rs` |
| `sltz rd, rs` | `slt rd, rs, x0` |
| `sgtz rd, rs` | `slt rd, x0, rs` |
| `sgt rd, rs, rt` | 交换操作数的 `slt rd, rt, rs`（gcc 对 `a > b` 直接输出） |
| `sgtu rd, rs, rt` | 交换操作数的 `sltu rd, rt, rs`（gcc 对无符号 `a > b` 直接输出） |
| `beqz` `bnez` `blez` `bgez` `bltz` `bgtz` | 对应基础分支（`x0` 占位） |
| `bgt` `ble` `bgtu` `bleu` | 交换操作数的对应基础分支 |
| `j label` | `jal x0, label` |
| `jr rs` | `jalr x0, rs, 0` |
| `ret` | `jalr x0, ra, 0` |
| `jal label` | `jal ra, label` |
| `call sym` | `auipc ra, %pcrel_hi(sym)` + `jalr ra, ra, %pcrel_lo(sym)` |
| `tail sym` | `auipc t1, ...` + `jalr x0, t1, ...`（会改写 `t1`） |
| `la rd, sym` / `lla rd, sym` | `auipc rd, ...` + `addi rd, rd, ...` |
| `lw/lb/lbu/lh/lhu rd, sym` | `auipc rd, ...` + `l* rd, %pcrel_lo(sym)(rd)` |
| `sw/sb/sh rs, sym` | `auipc t1, ...` + `s* rs, ...(t1)`（借用 `t1`，会打印警告） |

`beqz` 这类条件分支如果目标超出 ±4 KiB，会自动展开成
「反向条件分支 + `jal`」（4 → 8 字节），与 `gas` 行为一致。
`jal` 超出 ±1 MiB 则报错。

### 4.5 重定位修饰符

GCC 15 **即使加了 `-mno-relax` 也仍然输出显式重定位**，因此这些是必需品：

* `%hi(sym)` / `%lo(sym)` —— 见 `lui` + `addi`/`lw`/`sw` 组合
* `%pcrel_hi(sym)` / `%pcrel_lo(label)` —— PC 相对寻址

两者都完整支持，且与真实工具链逐字节一致。
遇到未知修饰符会明确报错。

---

## 5. 不支持的内容（会硬报错，绝不静默生成错误代码）

| 内容 | 原因 |
| --- | --- |
| M / A / F / D / C / Zbb 等扩展指令 | 不在 RV32I 范围内（错误信息会点名扩展名） |
| CSR 指令（`csrr`/`csrw`/…） | 镜像里没有 CSR 状态模型 |
| `fence.i` | 属于 Zifencei 扩展 |
| 链接期松弛（relaxation） | 需要跨节区收缩，超出单文件汇编范围 → 请加 `-mno-relax` |
| 未知指令 / 未知伪操作 | 一律报错并给行号 |
| 未定义符号 | 报错；若是 libgcc 辅助函数会额外给出针对性提示 |

---

## 6. 作为 Python 模块使用

```python
import sys; sys.path.insert(0, "tools")
import rvasm

# 1) 整文件汇编
res = rvasm.assemble(open("foo.s", encoding="utf-8").read(),
                     "foo.s", base=0x0, entry="main")
res.image          # bytes: 平坦镜像
res.symbol_json    # dict: 就是写进 JSON 的内容
res.symbols["main"]["addr"]
res.sections       # [{"name": ".text", "addr": 0, "size": ..., "nobits": False, ...}]
res.entry_addr
res.mem_size       # 含 .bss 的地址空间总需求
res.warnings       # list[str]

# 2) 增量汇编单条语句（供仿真器 / 调试器 / JIT 用）
code, relocs = rvasm.assemble_one("li a0, 0x12345678", pc=0x1000,
                                  symbols={"foo": 0x200}, labels={"bar": 0x300})
# code   -> b'...'          未解析符号按 0 编码
# relocs -> [{"offset": 0, "size": 4, "kind": "pcrel_hi",
#             "symbol": "foo", "addend": 0}]
```

### 导出的编码表

| 名字 | 用途 |
| --- | --- |
| `ENCODINGS` | `{助记符: {"fmt", "opcode", "funct3", "funct7"}}`，覆盖 RT32I 全部 40 条基础指令 |
| `PSEUDO_ENCODINGS` | `{伪指令: {"expand": [...], "size": ...}}`，展开规则文档化 |
| `DECODE_TABLE` | `{(opcode, funct3, funct7): 助记符}`，供反汇编/仿真器反向查表 |
| `REGISTERS` | `{寄存器名: 编号}`，含 ABI 名与 `xN` 名 |

`assemble_one` 的约定：

* 未知**符号**不报错，按 0 编码并记入 `relocs`，方便调用方稍后回填；
* 未知**指令**仍然抛 `AsmError`（绝不静默忽略）；
* `1f`/`1b` 数字局部标签只在单条语句内部有效，跨语句请用命名标签。

---

## 7. 测试

```powershell
python tests/test_rvasm.py
```

退出码 `0` = 全部通过。可选参数：

```
-v                打印每个用例的细节（各小节地址、临时文件等）
-k <子串>         只跑名字含该子串的用例，例如 -k switch
--no-clean        保留临时工作目录便于排查
--keep-dir PATH   指定临时工作目录（隐含 --no-clean）
```

工具链查找顺序：环境变量 `RVASM_TOOLCHAIN` → 仓库内默认路径
`build/tc/x/xpack-riscv-none-elf-gcc-15.2.0-1/bin` → `PATH` 上的 `riscv-none-elf-gcc`。

### 测试策略：全部拿真实工具链当参照

1. 把 C 片段用真实 `gcc -S` 编译成 `.s`；
2. 用 `rvasm` 汇编成镜像；
3. **同时**让真实 `gas` + `ld` 做一遍汇编链接（链接脚本按本文档声明的节区顺序排布），
   再用 `objcopy -O binary` 导出参照二进制；
4. **逐字节比较两份镜像** —— 完全相等才算通过；
5. 额外用 `objdump -D -b binary -m riscv:rv32` 反汇编我们的镜像，
   与 `objdump -d` 反汇编参照 ELF 的结果**逐条比对助记符与操作数**。

覆盖范围（39 个用例）：

* **12 个 C 片段端到端**：栈帧/局部变量、字符串字面量、switch（含跳转表）、
  循环、全局变量读写、数组索引、结构体访问、递归 fibonacci、
  位运算大全、函数指针表（间接调用）、结构体数组、节区交错布局；
* **5 个优化级别**：`-O0` / `-O1` / `-O2` / `-O3` / `-Os` 全部逐字节一致
  （`-O0` 会把全局变量散落进 `.sbss`/`.data`/`.bss`，能暴露同类别节区排序 bug）；
* **6 个手写 `.s` 用例**：RV32I 基础指令全集 + 全部伪指令、
  重定位与 `call`/`tail`/`la`、数据伪操作大全、
  数字局部标签与表达式、对齐填充与节区布局、字符串里的 `#`/`;`；
* **其他**：`--base` 基址平移、节区顺序与 `.bss` 处理、导出编码表完整性、
  `assemble_one` 增量接口、9 种错误路径（含行号校验）、CLI 正常/失败路径。

实测结果：

```
结果: 39/39 全部通过  =>  PASS
```

---

## 8. 实现要点（给后续维护者）

```
解析 (Parser)           .s 文本 → 节区 → 条目列表 (Item)
   ↓
迭代布局 (layout)       反复算符号地址与条目长度，直到不动点
   ↓                   （li 与超范围分支会让指令在 4/8 字节间变化）
发射 (emit)             所有符号已知 → 逐条编码 → 拼接节区 → 平坦镜像
   ↓
符号表 (build_symbol_table)
```

* **三阶段而非两遍**：因为伪指令长度可变，布局必须迭代到收敛
  （`MAX_LAYOUT_PASSES = 24`，正常输入 2 轮即稳定）。
* **没有重定位表**：汇编即链接，所有符号在发射阶段都已确定。
* **`%pcrel_lo` 配对**：先扫描所有 `auipc rd, %pcrel_hi(sym)` 建立
  「auipc 地址 → 符号」映射，`%pcrel_lo(label)` 再按 label 地址反查。
* **`li` 的边界**：`-2048..2047` 用单条 `addi`；更大时用 `lui`+`addi`，
  若 `lo12 == 0` 只发 `lui`（因此长度可能是 4 或 8 字节）。
* **`lui`/`auipc` 的立即数语义**：与 `gas` 一致 —— 立即数**直接就是 20 位字段值**，
  范围 `0..0xFFFFF`，不做移位（`lui a0, 0x12345` → `0x12345000`）。
* **字符集**：源码按 UTF-8 读取，非法字节用 `replace` 容错；
  控制台输出只放宽 `errors`，不改编码，以适配中文 Windows 的 GBK 控制台。
