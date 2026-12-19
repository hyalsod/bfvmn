# 已实现 / 未实现（如实清单）

本文件列出当前代码**真正支持**什么、**不支持**什么，以及原因。
所有「已实现」项都有对应测试（见 `tests/`）。

## 一、端到端：C → Brainfuck

```
C 源码 --gcc(riscv-none-elf-gcc 15.2.0, rv32i 或 rv32im)--> .s
       --stage2/rvasm.py--> 平坦镜像 + 符号表
       --stage2/rv32i_to_s1.py--> stage1 程序
       --stage1/s1_to_bf.py--> 标准 Brainfuck
       --stage0/bf_run.c--> 真实执行
```

### 已验证的 C 程序

`tests/test_e2e.py` 每项都跑两条路（stage1 参考解释器 + BF 真实执行），
两者必须一致且等于人工计算的期望值。

| 用例 | 内容 | 期望 |
| --- | --- | --- |
| 算术 / 位运算 | `+ - & \| ^ << >>` 与取负 | 60 |
| for 循环 | `Σi, i<10` | 45 |
| 比较 / 条件 | `< > == != <= >=` 与三目 | 13 |
| 嵌套循环 | 双层 for 计数 | 12 |
| 函数调用 | `add3(1,2,3)*2` | 12 |
| M 扩展乘法 | `mul_(6,7)`（rv32im） | 42 |
| **递归** | `fib(10)` | 55 |
| ecall 输出 | `vm_putbyte('H','i','!','\n')` | `Hi!\n` |

另见 `tests/test_array.py`（数组 + 栈帧 + 子字访存）与
`tests/test_md5.py`（MD5 流式哈希，与 `hashlib` 逐字节比对）。

## 二、stage2：RV32I 指令覆盖

### 已实现

| 类别 | 指令 |
| --- | --- |
| 上立即数 | `lui` `auipc` |
| 跳转 | `jal` `jalr` |
| 分支 | `beq` `bne` `blt` `bge` `bltu` `bgeu` |
| OP-IMM | `addi` `slti` `sltiu` `xori` `ori` `andi` `slli` `srli` `srai` |
| OP | `add` `sub` `sll` `slt` `sltu` `xor` `srl` `sra` `or` `and` |
| 访存 | `lb` `lh` `lw` `lbu` `lhu` `sb` `sh` `sw` |
| 系统 | `ecall`（1=exit / 2=putc / 3=getc）、`ebreak` |
| M 扩展 | `mul` `mulh` `mulhsu` `mulhu` `div` `divu` `rem` `remu` |
| 其它 | `fence`（空操作） |

### 未实现

| 项 | 原因 |
| --- | --- |
| `fence.i`、CSR、异常、中断 | 不在 RV32I 基本整数子集内 |
| F / D / A / C / Zbb 扩展 | 超出本项目范围 |

## 三、内存与输入输出

- 栈和工作区默认 256 字节，从 `0x10000` 开始；可通过 `--ram-bytes` 设置容量。
  若与镜像重叠，工作区移到镜像之后。初始 `sp` 位于顶部下方 64 字节并按 16 字节对齐。
- 根据节属性映射可写数据和 BSS，BSS 初始化为零；代码和只读数据可读取。
  动态访问支持字节、半字、整字及跨字非对齐访问。
- 静态可确定的非法访问会报错。动态访问中，未映射字节读零、写入忽略，
  对只读字节的写入也会忽略。没有运行时越界异常或 `malloc` 实现。
- 访存服务的生成代码随映射字数增长；扩大 RAM 会增加生成产物的体积。
- ecall 3 按需读入一个字节，EOF 返回 0。`printf` 在 C 层用 ecall 2 输出，
  支持文本、`%%`、`%s`、`%c`，不含完整 libc 的数值和宽度格式化。
- 浮点：RV32I / ILP32 为软浮点，只有编译期常量折叠（IEEE 754 位布局、常量
  算术/比较/转换与 `Inf`/`NaN`）可运行；运行期 `float`/`double` 运算会生成
  `__addsf3` / `__nesf2` / `__floatsisf` 等 libgcc 辅助函数调用，`-nostdlib`
  链路在汇编阶段以「未定义的符号」明确报错。`printf` 不支持 `%f`。

- Linux RV32 系统调用（`--linux-syscalls`）已覆盖文件/目录/描述符、时间、随机数、
  `uname` 与进程身份等常用调用，详见 `SYSCALLS.md`。未实现进程创建/执行、
  `mmap`/`brk`、信号、socket、`readv`/`writev`、`poll` 等（返回 `-ENOSYS`）。
  单次 I/O 缓冲区上限 4096 字节；系统调用缓冲区不能指向可执行代码节（按
  `-EFAULT` 处理），只能位于 RAM 工作区或数据/只读数据节。

## 四、stage1 指令覆盖（`stage1/s1_to_bf.py`）

| 类别 | 已实现 |
| --- | --- |
| 基础 | `+ - > < [ ] . , z ~` |
| 立即数 | `k a b A O X q r & \| ^ L J G H I u d e D E` + `#imm` |
| 绝对下标 | `q r & \| ^ * u d e s t c w` + `@k` |
| 双操作数 | `q r & \| ^ * u d e s t c w x`（操作数在 P+1） |
| **未实现** | `g h i n`（一元移位 / 判零）、`M`（立即数乘法）、`p P`（字节通道） |

未实现的指令**显式报错**（`LowerError`），不会静默生成错码。
`stage2/rv32i_to_s1.py` **不生成**这些指令，因此端到端链路不受影响；
参考解释器 `stage1/ref_s1.py` 实现了 SPEC 全部指令，可用于对拍。

其中 `s`/`t`（32 位运行时比较）是分支的关键，代价 O(256²) 常数。

## 五、性能实测

当前构建（`build/bf_run.exe`，折叠模式，本机）：

| 项 | 数值 |
| --- | --- |
| `fib(10)`：stage1 源码 | 462 176 字符（≈462 KB） |
| `fib(10)`：stage1 执行 | 1 356 128 步 |
| `fib(10)`：BF 产物 | **87 MB** |
| `fib(10)`：BF 执行 | 512.9 亿步，2.2 秒 |
| Hello（4 字节输出） | BF 1.0 MB，3490 万步，0.006 秒 |
| MD5（`examples/md5.c`） | BF 93 MB，`abc` 输入 557.8 亿步，2.2 秒 |

BF 产物约为 stage1 源码的 **190 倍** —— 每条 stage1 指令要展开成数十到数百条
BF 字符，这也是 `bf_run` 折叠优化不可省略的原因。

BF 解释器速度：折叠模式约 300–400 亿步/秒（`dispatched_ops` 口径）。

## 六、与原始目标对照

| 目标 | 状态 |
| --- | --- |
| stage0 = 标准 BF | ✅ |
| stage1 = 三磁带 32 位 BF + 4×8bit 字节通道 | ✅ 字节通道是内部表示；`p/P` 语义保留在规范里 |
| 中间 stage | ✅ stage2（RV32I 汇编 + 编译到 stage1） |
| 倒数第二层接近完整 RV32I | ✅ 含可配置 RAM 和镜像数据映射 |
| 前端用真 gcc | ✅ riscv-none-elf-gcc 15.2.0，rv32i |
| 每层可在下一层运行 | ✅ 有翻译器 + 差分测试 |
| 性能作为一等约束 | ✅ 实测数据驱动（见 `REPRESENTATION.md`） |
| 端到端 CLI 产出可运行 .bf | ✅ `compiler.py` |
| 测试套件 | ✅ 232 项 |
