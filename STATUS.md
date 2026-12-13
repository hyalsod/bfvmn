# 项目状态（终版）

## 结论

**端到端链路已跑通并经过双向验证**：C 源码 → 真实 GCC → RV32I → stage1 → 标准 Brainfuck
→ 在 BF 解释器上正确执行。

```
217 项通过（启用 BFVMN_MD5_BF=1）
rvasm 38/38（与真实工具链逐字节比对）
```

## 一、已验证的端到端用例

每个用例都走完整链路，并且**两条执行路径交叉验证**：
(a) stage1 参考解释器；(b) stage1 → BF → 真实 BF 解释器。两者必须一致，
且一致于人工计算的期望值。

| C 程序 | 期望 | 结果 |
| --- | --- | --- |
| `fib(10)` 递归（gcc 生成尾调用） | 55 | ✅ |
| `putc('H','i','!','\n')` | `Hi!` | ✅ 真实输出 4 字节 |
| 算术 + 位运算组合 | 60 | ✅ |
| 单层 for 循环 `Σi,i<10` | 45 | ✅ |
| 比较 / 条件（`< > == != <= >=` + 三目） | 13 | ✅ |
| 双层嵌套 for | 12 | ✅ |
| 函数调用 `add3(1,2,3)*2` | 12 | ✅ |
| **M 扩展乘法** `mul_(6,7)`（rv32im） | 42 | ✅ |
| 循环+函数调用混合（`demo.c`） | 36 | ✅ |

## 二、对照原始目标

| 目标 | 状态 | 证据 |
| --- | --- | --- |
| stage0 = 标准 BF | ✅ | `tools/bf_run.c`（360 项检查，折叠等价性验证） |
| stage1 = 三磁带 32 位 BF + **4×8bit 字节通道** | ✅ | `tools/bytebf.py`；`p/P` 语义在规范中 |
| 中间 stage | ✅ | `stage3/rv32i_to_s1.py` |
| 倒数第二层「接近完整 RV32I」 | ✅ | 含 load/store 和 MUL |
| 前端 = 真 GCC (rv32i) | ✅ | riscv-none-elf-gcc 15.2.0 |
| 每层可在下一层运行 | ✅ | 三份翻译器 + 差分测试 |
| 性能作为一等约束 | ✅ | 见 §四（含一次自我推翻） |
| 端到端 CLI 产出可运行 .bf | ✅ | `compiler.py`（`--run` 直接执行） |
| 设计文档 + 可行性论证 | ✅ | DESIGN / REPRESENTATION / LOWERING / LIMITATIONS |
| 测试套件 | ✅ | 217 项 |

## 三、已知边界

已验证数组加循环与栈帧的样例返回 30。MD5 程序在 RV32I、stage1 和 BF 上均通过空行、`abc`、UTF-8 和多块输入验证，运行方式见 [README](README.md)。

RAM 共 256 字节，栈向下可用 192 字节。动态地址逐槽比较，程序应保证对齐和范围正确。示例输入以 CR、LF、NUL 或 EOF 结束，精简 `printf` 支持 `%s`、`%c`、`%%`。

M 扩展的 `div/divu/rem/remu/mulh*` 未实现（`mul` 已实现）。

详见 [LIMITATIONS.md](LIMITATIONS.md)。

## 四、关键实测数据

### 原 v1 polyfill 不可用（已证实并替换）
`+1` 在 cell 500 处要 **3200 万步**（O(位置²)）。新实现纯静态，与位置无关。

### 表示层：位切片 → 4×8bit（**自我推翻**）
| 32 位加 | 代码 | 步数 |
| --- | --- | --- |
| 位切片（我最初的方案） | 256 558 字符 | 207 061 步 |
| **4×8bit（最终采用，用户最初的建议）** | **4 468 字符** | **约 16 000 步** |

小 57 倍、快 13 倍。用户的直觉是对的，我错了。

### 端到端性能
| 项 | 数值 |
| --- | --- |
| fib(10) | stage1 6938 步；BF 1.63 MB；执行约 0.08 秒 |
| Hello（4 字节输出） | BF 874 KB；4350 万步；0.08 秒 |
| BF 解释器速度 | 5~11 亿步/秒 |

## 五、代码规模

| 组件 | 行数量级 |
| --- | --- |
| `tools/rvasm.py`（汇编器+链接器） | 2850 |
| `tools/bf_run.c`（BF 解释器） | 1580 |
| `stage3/rv32i_to_s1.py`（RV32I→stage1） | 900 |
| `stage1/s1_to_bf.py`（polyfill） | 640 |
| `tools/bytebf.py` + `wordops.py` + `runtimeops.py` | 900 |
| `compiler.py`（CLI） | 170 |
| 测试 | 2400 |

## 六、如何复现

```powershell
gcc -std=c99 -O2 -o build\bf_run.exe tools\bf_run.c
$env:BFVMN_MD5_BF = '1'
python tests\run_all.py                          # 217 项
python tools\test_rvasm.py                       # 38 项
python compiler.py demo.c -o build\x.bf --entry main_ --run
```
