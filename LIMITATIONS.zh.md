# 已实现 / 未实现清单

[English](LIMITATIONS.md)

本文件列出当前代码支持什么、不支持什么以及原因。所有已实现项在 `tests/` 中都有
对应测试。

## 1. 端到端：C → Brainfuck

```
C 源码 --gcc (riscv-none-elf-gcc 15.2.0, rv32i 或 rv32im)--> .s
       --stage2/rvasm.py--> 平坦镜像 + 符号表
       --stage2/rv32i_to_s1.py--> stage1 程序
       --stage1/s1_to_bf.py--> 标准 Brainfuck
       --stage0/bfr--> 执行
```

### 已验证的 C 程序

`tests/test_e2e.py` 的每个用例同时经过 stage1 参考解释器和 BF 真实执行，两者必须
一致且等于期望值。

| 用例 | 内容 | 期望 |
| --- | --- | --- |
| 算术 / 位运算 | `+ - & \| ^ << >>` 与取负 | 60 |
| for 循环 | `Σi, i<10` | 45 |
| 比较 / 条件 | `< > == != <= >=` 与三目 | 13 |
| 嵌套循环 | 双层 for | 12 |
| 函数调用 | `add3(1,2,3)*2` | 12 |
| M 扩展乘法 | `mul_(6,7)`（`--arch rv32im`） | 42 |
| 递归 | `fib(10)` | 55 |
| ecall 输出 | `vm_putbyte('H','i','!','\n')` | `Hi!\n` |

另有 `tests/test_array.py`（数组、栈帧、子字访存）和 `tests/test_md5.py`
（MD5 流式哈希，与 `hashlib` 比对）。

## 2. stage2：RV32I 指令覆盖

支持的 C 子集由 `rv32i_to_s1.py` 实现的指令决定，因为 GCC 会把 C 翻译成这组指令。
表外的指令在编译时报错并给出指令名，不会静默降级成其他操作。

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
| F / D / A / C / Zbb 扩展 | 超出项目范围 |

未实现的指令在编译时明确报错。

## 3. 内存与输入输出

客体看到的是由镜像节、栈 / 工作区以及（启用时）Linux 系统调用缓冲区组成的平坦
32 位地址空间。映射在编译时确定。直接访问使用已知 ROM 常量或单元号不超过
1024 的可写字。跨字访问时，涉及的每个可写字都要满足此限制。其他地址使用
共享访存服务。

- 栈和工作区默认 256 字节，从 `0x10000` 开始；用 `--ram-bytes` 设置容量（至少
  64，且为 4 的倍数）。与镜像节重叠时移到镜像之后。默认模式下，初始 `sp` 在
  顶部下方 64 字节，按 16 字节对齐。Linux 系统调用模式使用独立的启动区。
  内核模式下初始 `sp` 为零。
- 可写数据节和 BSS 按链接地址映射，BSS 初始为零。代码节和只读数据可读取。动态
  访问支持字节、半字、整字，小端、非对齐及跨字。
- 直接访问在编译时逐字节检查权限。动态访问未映射字节读零、写入忽略；对只读
  字节的写入也忽略。没有运行时越界异常，不提供 `malloc`。
- 每个映射内存字占用一个 stage1 单元。连续区域按最多 `1 << 24` 字拆成 bank；
  不超过 65536 字的 bank 使用 16 位 `f`/`F` 形式（`@`），更大的 bank 使用 24 位
  形式（`%`），基址至少为 65536。边界字存在部分权限时单独检查。只有非零字
  需要 `Y` 初始化，每段最多 1024 字。因此大片零初始化内存也能生成较小的 BF
  程序。执行时磁带仍需延伸到访问的最高单元，远距离间接访问需要更多循环。
  磁带容量估算见 [DESIGN.zh.md](DESIGN.zh.md)，间接访问开销见
  [LOWERING.zh.md](LOWERING.zh.md)。
- 动态读写会结束所在基本块并调用共享服务，服务通过外层调度循环返回到继续块。
  这使未压缩 BF 与 heatmap 输出保持有界，代价是每次动态访存有一次服务往返。
- ecall 服务 3 按需读入一个字节，EOF 返回 0。`vm_stdio.h` 中的 `printf` 通过
  ecall 服务 2 输出，支持普通文本、`%%`、`%s`、`%c`；不支持的格式在写出前缀后
  返回 `-1`。不支持数值和宽度格式化。
- 浮点：RV32I / ILP32 是软浮点。编译期常量表达式（IEEE 754 位模式、常量算术 /
  比较 / 转换、`Inf`、`NaN`）由 GCC 折叠，可端到端运行。运行期 `float`/`double`
  运算会调用 `__addsf3`、`__nesf2`、`__floatsisf` 等 libgcc 辅助函数，`-nostdlib`
  链路在汇编阶段报未定义符号。`printf` 不支持 `%f`。
- Linux RV32 系统调用（`--linux-syscalls`）覆盖文件 / 目录 / 描述符、时间、随机数、
  `uname` 与进程身份等调用，详见 [SYSCALLS.zh.md](SYSCALLS.zh.md)。进程创建 / 执行、
  `mmap`/`brk`、信号、`readv`/`writev`、`poll` 等未实现调用返回 `-ENOSYS`。
  单次 I/O 缓冲区上限 4096 字节。系统调用缓冲区不能指向可执行代码节（按
  `-EFAULT` 处理），只能位于 RAM、数据 / BSS 或只读数据节。

## 4. stage1 指令覆盖（`stage1/s1_to_bf.py`）

完整规范见 [stage1/SPEC.zh.md](stage1/SPEC.zh.md)。polyfill 实现下表子集；未实现
的指令抛出 `LowerError` 并在消息中给出指令名。参考解释器实现完整规范。

| 类别 | 已实现 |
| --- | --- |
| 基础 | `+ - > < [ ] { } . , z ~` 及 `>N#k` / `<N#k` |
| 立即数 | `k a b A O X q r & \| ^ L J s t G H I u d e D E` + `#imm` |
| 绝对下标 | `c w q r & \| ^ * u d e s t` + `@k` |
| 间接字访存 | `f F` 加 `@k`（基址 ≥ 256）或 `%k`（基址 ≥ 65536） |
| 邻接操作数 | `c w x q r & \| ^ * u d e s t` |
| 数据 | `YN@k:hex` |
| 未实现 | `g h i n`（一元移位 / 判零）、`MN#v` 和 `*N#v`（立即数乘法）、`p P`（字节通道） |

未实现的指令抛出 `LowerError`，不会静默生成错码。`stage2/rv32i_to_s1.py` 不生成
这些指令，因此端到端链路不受影响。`stage1/ref_s1.py` 实现完整规范，用于对拍。

## 5. 边界

- stage1 polyfill 未实现 `g/h/i/n`、`M`、`p/P`，遇到时报错。
- 运行期 `float`/`double` 运算不支持（需要 libgcc 软浮点）。
- Linux 系统调用模式不支持进程创建、信号、mmap/brk 和向量 I/O，见
  [SYSCALLS.zh.md](SYSCALLS.zh.md)。
- `compiler.py` 按 GCC 15.2.0 的输出约定工作，并要求 `-mno-relax`。其他 GCC
  版本可能生成不支持的伪操作或伪指令。
