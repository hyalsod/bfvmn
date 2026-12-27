# bfvmn —— C 到 Brainfuck 编译链

[English](README.md)

`bfvmn` 通过四个 stage 把 C 编译成标准 Brainfuck。C 前端使用真实的 RISC-V GCC，
汇编文件之后的部分都由本仓库实现。每一级都能单独运行和测试，因此同一个程序可以
在 RV32I 模拟器、stage1 参考解释器和真实 Brainfuck 执行三条路径上逐层比对。

## 主要成果

下面三个程序都经过本仓库的完整编译链从 C 源码生成 Brainfuck，并在 `bfr` 上运行。

### MD5

[MD5 示例](examples/md5.c) 实现 RFC 1321。Linux 系统调用模式下，程序从 stdin
读入一行，输出小写十六进制摘要。

```powershell
python compiler.py examples/md5.c --linux-syscalls -o build/md5.bfc
'abc' | ./build/bfr.exe --linux-syscalls --quiet ./build/md5.bfc
# 900150983cd24fb0d6963f7d28e17f72
```

实测构建产物为 70,566 字节，解压后有 35,794,739 条 BF 指令。只输入 `abc` 三个
字节、末尾不加换行时，优化解释器派发了 1,744,061 次操作，执行 5,735,249,213 步。
Windows x86-64 上禁用缓存与命中 IR 缓存的总耗时中位数分别为 39.4 毫秒和
9.4 毫秒。精确输入和计时方法见[性能实测](FINDINGS.zh.md)。

![bfr 运行 MD5](docs/md5.png)

### HTTPS 客户端

[HTTPS 客户端](examples/linux_https.c) 与 BearSSL 0.6 一起编译为 RV32IM 镜像，
再降低为 Brainfuck。客体负责 TLS 1.2 握手、证书链与域名校验、HTTP/1.0 GET 和
响应解析。Linux RV32 系统调用提供 TCP、时间和随机字节。

```powershell
python examples/run_https.py local --cert-type ec --jit --no-trace-syscalls --rebuild
python examples/run_https.py local --cert-type ec --jit --no-trace-syscalls
python examples/run_https.py public https://www.bearssl.org/ --print-body
```

本地 EC 测试生成的 `build/https-debug.bfc` 为 1,900,792 字节，包含 549,087,103 条
BF 指令。在 Windows x86-64 上，从 C 重建并使用冷缓存时，完整命令单次耗时
34.762 秒。复用客体和原生代码时，三次运行的完整命令耗时中位数为 15.112 秒。
四次均返回相同的 47 字节响应。BFR 执行时间见[性能实测](FINDINGS.zh.md)。

客体在构建时嵌入主机名、IPv4 地址、端口、路径和 DER 根证书。去掉
`--no-trace-syscalls` 即可查看下图所示的系统调用跟踪。

![HTTPS 客户端系统调用跟踪](docs/https_cliect.png)

### Linux 内核移植

[`examples/linux_kernel/`](examples/linux_kernel/README.zh.md) 让真实的最小
Linux 6.12 `!MMU` RV32IMA 内核带着 busybox initramfs 运行。当前 BF 路线把
freestanding RV32IMA 模拟器
[`sim/spike_rv32sim.c`](examples/linux_kernel/sim/spike_rv32sim.c) 编译为
`spike_rv32sim_linux.bfc`（2,663,678 字节）。加上 `--linux-syscalls` 后，模拟器加载
`vmlinux.sim.bin` 和 `virt4m.dtb`，在 BF 目标上解释执行客体。内核启动到 `/init`，
后者启动 BusyBox ash 交互 shell；shell 退出后控制台显示预期的内核 panic。

```
Run /init as init process
BusyBox v1.36.1 ... built-in shell (ash)
# uname
Linux
Kernel panic - not syncing: Attempted to kill init! exitcode=0x00000000
```

在仓库根目录执行：

```powershell
python compiler.py examples\linux_kernel\sim\spike_rv32sim.c `
  -o examples\linux_kernel\build\phase0\spike_rv32sim_linux.bfc `
  --arch rv32im --ram-bytes 4096 --linux-syscalls
.\build\bfr.exe --linux-syscalls --jit --no-cache --quiet --max-tape 134217728 `
  --input examples\linux_kernel\scripts\test\shell.input `
  .\examples\linux_kernel\build\phase0\spike_rv32sim_linux.bfc
```

在 Windows x86-64 上禁用磁盘缓存的冷 JIT 实测中（`--jit --no-cache`），输入文件
包含 `uname` 和 `exit`：内核第一条消息（`Linux version ...`）出现在 24.29 秒，
shell 提示符出现在 220.61 秒，`uname` 输出出现在 221.13 秒，模拟器在 221.46 秒
停止，共执行 22,528,468 条 guest 指令。本次运行执行
592,868,410,074,709,343 条 BF 步骤，耗时 203.68 秒，生成 752 个 JIT region 和
8,379,049 字节机器码；guest 执行平均约 11.2 万条指令/秒，另有约 20.6 秒启动开销。
原生宿主模拟器完成相同运行约需 0.13-0.19 秒。详见
[示例说明](examples/linux_kernel/README.zh.md)。

![Linux 内核在 bfr 上启动](docs/a_running_linux.png)

## 流水线

```
  C 源码
    │  riscv-none-elf-gcc 15.2.0  -march=rv32i|rv32im -mabi=ilp32 -O2 -S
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
    │  stage0/bfr                       优化解释器 / JIT / AOT
    ▼
  执行
```

- **stage2**（`rvasm.py`、`rv32i_to_s1.py`）读取平坦的 RV32I 镜像，按跳转目标切分
  基本块，把每条指令直接编译成 stage1 代码。编译器会记录每条 stage1 行来自哪条
  汇编指令，后续工具据此把生成的 BF 反查到汇编。
- **stage1** 是三磁带 32 位 Brainfuck 扩展，支持字级运算和绝对下标操作数。绝对
  下标让编译器能把寄存器和临时值放在固定地址上，所有运算都变成静态偏移访问。
- **stage0** 是标准 8 位 Brainfuck。`s1_to_bf.py` 把每条 stage1 指令翻译成固定
  大小的 polyfill；`bfr` 再通过游程折叠、优化、JIT/AOT 编译和热力图来执行结果。

完整设计见 [DESIGN.zh.md](DESIGN.zh.md)，32 位表示见
[REPRESENTATION.zh.md](REPRESENTATION.zh.md)，polyfill 布局见
[LOWERING.zh.md](LOWERING.zh.md)。

## 目录结构

```
compiler.py                  端到端 CLI：C → BF
asm_heatmap.py               汇编指令 ↔ BF 区间映射与 HTML 热力报告
bf_explain.py                BF 编译解释 HTML（BF ↔ 汇编 ↔ stage1）
demo.c                       小型 C 示例

examples/                    md5.c、vm_stdio.h、linux_syscall.h、Linux 系统调用与 HTTP/HTTPS 示例
examples/linux_kernel/       最小 Linux 6.12 nommu 内核、busybox ash/uname 与 RV32 spike 模拟器

stage0/                      标准 Brainfuck（8 位 cell，唯一真实执行层）
  bfr/                       Rust 实现：优化解释器、x86-64 JIT、AOT 缓存、热力图、Linux 系统调用传输
  bfc.py                     .bfc 编码器与 Python 解码器
  build.py                   构建 build/bfr.exe（Unix 上为 bfr）
  lzma/                      7-Zip LZMA SDK 解码器（LzmaDec.c，public domain）

stage1/                      三磁带 32 位 BF + 字级运算
  SPEC.md                    语言规范（权威）
  ref_s1.py                  实现完整规范的 Python 参考解释器
  s1_to_bf.py                stage1 → stage0 polyfill
  bfcore.py                  BF 代码缓冲与绝对磁头位置追踪
  bytebf.py                  4×8-bit 字节通道宏库
  wordops.py                 32 位运行时字运算
  runtimeops.py              运行时位运算 / 移位 / 比较

stage2/                      RV32I
  rvasm.py                   RV32I 汇编器 + 链接器
  rv32i_to_s1.py             RV32I → stage1 编译器
  rv32i_sim.py               RV32I 参考模拟器
  linux_syscalls.py          Linux RV32 系统调用降级与 BFSC2 服务生成
  README_rvasm.md            汇编器手册

tests/                       测试套件，运行 python tests/run_all.py
```

## 依赖

- Python 3（仅标准库）
- Rust 工具链（`cargo`），用于构建 `stage0/bfr`
- RISC-V GCC。`compiler.py` 优先查找 `build/tc/x/` 下的 xPack 15.2.0，其次在
  `PATH` 中查找 `riscv-none-elf-gcc`、`riscv64-unknown-elf-gcc` 或
  `riscv32-esp-elf-gcc`。只有在编译 C 或运行汇编器对比测试时才需要工具链。

## 用法

`compiler.py` 串起整条链路：GCC 生成汇编，`rvasm.py` 生成平坦镜像，
`rv32i_to_s1.py` 编译成 stage1，`s1_to_bf.py` 再翻译成 Brainfuck。默认把
Brainfuck 文本压缩成 `.bfc`；加 `--no-compress` 或把输出名写成 `.bf` 可得到
未压缩文本。

```powershell
# 编译并直接运行
python compiler.py demo.c --entry main_ --run

# 通过 bfr 传递客体 argv（需要 Linux 系统调用模式）
python compiler.py examples/linux_echo.c --entry main_ --linux-syscalls --run -- alpha "two words"

# 压缩输出（默认）
python compiler.py examples/md5.c -o build/md5.bfc

# 未压缩 .bf 输出
python compiler.py examples/md5.c -o build/md5.bf --no-compress

# 管道输入
'abc' | python compiler.py examples/md5.c --run
# 900150983cd24fb0d6963f7d28e17f72

# 配置栈和工作区 RAM（默认 256 字节，至少 64，且为 4 的倍数）
python compiler.py demo.c --entry main_ --ram-bytes 4096 --run

# 汇编级代码热力图：编译、运行并生成自包含 HTML 报告
'abc' | python compiler.py examples/md5.c --asm-heatmap -o build/md5.bfc
# 报告：build/md5_heatmap/report.html

# BF 编译解释：不运行程序，逐段说明生成的 BF
python compiler.py examples/check_longlong.c --entry main_ --explain -o build/ll.bfc
# 报告：build/ll_explain.html
```

选择 `--linux-syscalls --run` 时，可以在编译器选项后放置一个 `--`，把后续值传给
`bfr`。生成的程序路径作为 `argv[0]`，其余值依次作为 `argv[1..]`。

`--keep` 把中间文件保留在源文件旁的 `<源文件名>_build/`（`prog.s`、`prog.bin`、
`prog.sym.json`、`prog.s1`），下面的逐层验证会用到这些文件。编译进度和运行统计
输出到 stderr，stdout 只保留程序输出。`--max-steps` 限制 BF 步数（默认 0，不限）。
`--ram-bytes` 调整栈和工作区大小；RAM 越大会增加生成的 BF 体积。

省略 `--entry` 时依次查找 `_start`、`main`、`main_`。入口符号必须已定义且位于
对齐的可执行节中，否则编译失败。`--arch rv32im` 启用 M 扩展（默认 `rv32i`）；
在 `rv32i` 下，C 的乘除运算会调用 libgcc 辅助函数，`-nostdlib` 链路会明确报
未定义符号。

### 构建与运行 bfr

`--run` 会在 `build/bfr.exe` 缺失或比源文件旧时调用 `stage0/build.py` 构建。手动构建：

```powershell
python stage0/build.py                             # -> build/bfr.exe（Unix 上为 bfr）
python compiler.py examples/md5.c -o build/md5.bfc
'abc' | .\build\bfr.exe --quiet build/md5.bfc
```

`bfr` 把相邻的 `+ - > <` 折叠成计数操作，步数始终等于原始字符数，因此折叠与
`--no-fold` 的 `steps` 相同，热力图数据也一致。默认流程是解析、优化（循环分类、
窥孔 pass、数据流与指针折叠）再执行。`--no-opt` 跳过优化 pass；`--no-fold`
同时关闭折叠与优化 pass；`--no-cache` 禁用 `.bfr_cache` 读写。

执行后端：

- `--interp` / `--backend interp`：优化解释器（默认）。
- `--jit` / `--fast` / `--backend jit` 按每 256 条操作划分窗口，累计派发次数，
  在运行时把热点窗口编译为 x86-64 机器码。
- `--aot` / `--backend aot` 在执行前编译程序。大型程序会选择部分区域编译，
  其余代码由解释器执行。

`--max-steps` 非零时，两个原生后端都使用解释器。

`.bfr_cache` 用 LZ4 块压缩保存优化 IR 和可选原生代码，并以源文件内容哈希与折叠 /
优化选项校验；不匹配或损坏的缓存会被忽略并重建。全部选项、缓存格式、热力图和
系统调用传输见 [stage0/bfr/README.zh.md](stage0/bfr/README.zh.md)。

### 压缩格式 `.bfc`

未压缩的 Brainfuck 文本很大（真实程序可达数十 MB），所以 `compiler.py` 默认输出
`.bfc`，`bfr` 两种格式都能直接执行。文件由 24 字节头和 7-Zip LZMA1 裸流组成
（没有 `.7z` 容器）。编码端使用 Python 标准库 `lzma`（`FORMAT_RAW` +
`FILTER_LZMA1`，preset 3，1 MiB 字典）。文件头记录字典大小。解码端是
`stage0/lzma/` 中的 7-Zip LZMA SDK
`LzmaDec.c`，由 `stage0/bfr/build.rs` 编入 `bfr`。

```powershell
python compiler.py examples/md5.c -o build/md5.bfc   # 默认：压缩
python compiler.py examples/md5.c --no-compress      # 未压缩 .bf
.\build\bfr.exe build\md5.bfc < input.txt
python stage0/bfc.py build/md5.bf --verify           # 单独压缩已有 .bf 并校验
python stage0/bfc.py --info build/md5.bfc            # 只查看大小，不解码
python stage0/bfc.py --decompress build/md5.bfc      # 还原为 build/md5.bf
```

`stage0/bfc.py --info` 只读取 `.bfc` 的 24 字节文件头，不解压数据段，直接显示头部
声明的解压后大小。`--decompress` 会校验 `.bfc` 文件头和 LZMA 数据段，再写出解压
后的 BF 文本。使用 `-o` 可以指定其他输出路径。

文件头布局（小端）：

| 偏移 | 长度 | 字段 |
| --- | --- | --- |
| 0 | 3 | `BFC` |
| 3 | 1 | 版本 `0x04` |
| 4 | 4 | 保留（0） |
| 8 | 8 | 未压缩 BF 字节数 |
| 16 | 5 | LZMA 属性（1 字节 `(pb*5+lp)*9+lc` + 4 字节字典大小） |
| 21 | 3 | 保留（0） |

性质：

- 步数与压缩无关：`.bfc` 与 `.bf` 的 `steps`、`dispatched_ops`、`program_commands`、
  磁带范围和输出逐项相同（`tests/test_bfc.py` 逐条检查）。
- 翻译与压缩并行进行。编译器按顺序把分块交给一个 LZMA 线程，最多保留八个
  待完成分块。缓冲区通常在达到 1 MiB 时刷新，较长的指针移动可能生成更大的
  分块。编译器在内存中收集压缩结果，最后一次写盘。
- 解码端校验头部声明的长度，并要求 LZMA 流读到结束标记；截断或损坏的文件会明确
  报告为损坏，而不会被误判成括号不配对。
- `--check` 对 `.bfc` 同样可用。

### 磁带导出与统计

`--dump-tape FILE` 在退出时把 `[min_addr..max_addr]` 范围内的磁带原始字节写入
文件。`--max-tape N` 限制磁带跨度；`--allow-negative` 允许负地址。
`--stats-json` 在 stderr 输出机器可读统计。

### 热力图

`bfr --heatmap` 一次启用代码、内存、指针三张热力图，默认输出到程序旁的
`<程序文件名去扩展名>_heatmap/{code.bmp,memory.bmp,pointer.bmp}`。三张图分别回答
不同问题：

- `--heatmap-code`：每个原始 BF 字符执行了多少次。折叠游程会展开，结果与
  `--no-fold` 完全一致。
- `--heatmap-mem`：每个磁带地址被 `+ - . , [ ]` 访问了多少次（`>` `<` 移动不计）。
- `--heatmap-ptr`：每一步执行后数据指针所在的地址；所有地址计数之和等于总步数。

单独选项：

```powershell
.\build\bfr.exe --heatmap build/md5.bfc
.\build\bfr.exe --heatmap-code build/code.bmp `
                   --heatmap-mem  build/mem.bmp  `
                   --heatmap-ptr  build/ptr.bmp  `
                   --heatmap-data build/heat.tsv big.bf
```

`--heatmap-data FILE` 把原始计数写成 TSV（`#code`、`#memory`、`#pointer` 节）。
`--heatmap-width N` 设置每行格数；默认 `ceil(sqrt(格数))`，让每张图大致呈正方形，
最后一行不足补黑。图像是 24 位 BMP，使用对数归一化的暖色渐变（黑 → 紫 → 红 → 橙
→ 近白）。

热力计数与折叠无关：折叠与 `--no-fold` 生成的 TSV 和 BMP 逐字节相同。热力图模式
使用独立的追踪后端保留原始指令映射；Clear/Linear/Even 循环用闭式展开统计，所以
大程序开启热力图也不会带来明显开销。详见
[stage0/bfr/README.zh.md](stage0/bfr/README.zh.md)。

### 汇编级代码热力图

`bfr` 的 `code.bmp` 是逐 BF 字符的热力，与汇编之间没有直接对应关系。
`compiler.py --asm-heatmap` 利用 Python 编译链的确定性补上这层映射：

1. `stage2/rv32i_to_s1.py` 为每条发射的 stage1 行记录归属标签
   （`insn:0x...`、`guard:0x...`、`init`、`dispatch`、`mem:load`/`mem:store` 等）。
   动态访存归属到共享的 `mem:load` 或 `mem:store` 服务。
2. `stage1/s1_to_bf.py` 记录每条 stage1 指令生成的 BF 字节区间 `[start, end)`，
   相邻同归属区间合并。
3. `compiler.py` 生成区域映射（`region_map.tsv`）。
4. `bfr --heatmap-region-map` / `--heatmap-region-data` 在运行结束后按区域聚合
   执行次数，不需要输出巨大的逐字符 TSV。
5. `asm_heatmap.py` 生成自包含的 `report.html`（无需联网、无外部资源）。

```powershell
'abc' | python compiler.py examples/md5.c --asm-heatmap -o build/md5.bfc
# build/md5_heatmap/
#   report.html          交互式报告：左侧汇编热力表，右侧 BF 热力缩略图
#   asm_heatmap.json     机器可读模型（BF 区间、计数、统计）
#   region_map.tsv       BF 区间 → 区域映射（bfr 输入）
#   region_counts.tsv    每个区域的聚合执行次数
#   program.s            对应的汇编源文件
```

`--asm-heatmap-dir DIR` 可修改输出目录。报告按地址顺序列出汇编指令、所属函数、
`.s` 行号、热力（归因 BF 步数）、占比、生成的 BF 字符数与平均每字符执行次数；
支持按地址或热力排序和搜索。右侧 canvas 把 BF 指令按 `ceil(sqrt(N))` 自动排成
近似正方形的网格，显示区域平均热力，悬停或点击汇编指令时高亮其对应的 BF 区间
`#start–#end`。编译器开销区域（基本块守卫、外层调度、存在时的共享动态访存服务、
系统调用引擎）单独列出，可查看它们占总步数的比例。

映射是确定性的：同一份源码重复编译得到逐字节相同的 `region_map.tsv` 与
`region_counts.tsv`，BF 区间无缝覆盖全部 BF 指令，区域计数之和等于 BF 总步数。

`bfr` 也可以直接使用区域映射：

```powershell
.\build\bfr.exe --quiet --heatmap-region-map build/md5_heatmap/region_map.tsv `
                   --heatmap-region-data build/md5_heatmap/region_counts.tsv `
                   build/md5.bfc
```

映射文件是 TSV（`#` 开头为注释，每行 `start<TAB>end<TAB>region`），左闭右开区间
必须恰好覆盖 `[0, n_cmd)`。输出以 `#region<TAB>id<TAB>exec` 开头，以 `#total`
结尾。

### BF 编译解释

`compiler.py --explain` 复用同一套映射，但不运行程序，也不调用 `bfr`。它生成
一个自包含 HTML 报告，说明生成的 BF 每一部分是什么：

```powershell
python compiler.py examples/md5.c --explain -o build/md5.bfc
# 默认输出：build/md5_explain.html；可用 --explain-out FILE 指定
```

报告包含 BF 字符统计、顶层分区（初始化、外层分派循环、各基本块、存在时的共享
动态读写服务、Linux 系统调用引擎）及 BF 区间和占比条，以及逐片段详情：BF 预览、
对应的 RV32I 指令与源码行号、stage1 操作码计数、stage1 源码行范围与节选。另有
搜索筛选控件和函数分布表。

### 逐层验证

```powershell
python compiler.py examples/md5.c --keep -o build/md5.bfc

# stage2：RV32I 模拟器
'abc' | python stage2/rv32i_sim.py examples/md5_build/prog.bin `
            --sym examples/md5_build/prog.sym.json --entry _start

# stage1：参考解释器
'abc' | python stage1/ref_s1.py examples/md5_build/prog.s1
```

## 测试

```powershell
python tests/run_all.py
```

测试会运行 `tests/test_*.py` 中的全部用例。需要编译 C 的测试依赖 RISC-V GCC
工具链；可选功能的测试在缺少前置条件时跳过。完整的 MD5 Brainfuck 执行测试默认
跳过，设置 `BFVMN_MD5_BF=1` 后启用：

```powershell
$env:BFVMN_MD5_BF = '1'
python tests/run_all.py
```

测试分类和环境变量见 [STATUS.zh.md](STATUS.zh.md)。

## 设计文档

| 主题 | English | 中文 |
| --- | --- | --- |
| 总体架构、stage 划分、可行性 | [DESIGN.md](DESIGN.md) | [DESIGN.zh.md](DESIGN.zh.md) |
| 32 位 cell 的表示（4×8bit 字节通道） | [REPRESENTATION.md](REPRESENTATION.md) | [REPRESENTATION.zh.md](REPRESENTATION.zh.md) |
| polyfill 布局、成本模型、指令覆盖 | [LOWERING.md](LOWERING.md) | [LOWERING.zh.md](LOWERING.zh.md) |
| 已实现 / 未实现清单 | [LIMITATIONS.md](LIMITATIONS.md) | [LIMITATIONS.zh.md](LIMITATIONS.zh.md) |
| 性能实测 | [FINDINGS.md](FINDINGS.md) | [FINDINGS.zh.md](FINDINGS.zh.md) |
| 测试覆盖与复现 | [STATUS.md](STATUS.md) | [STATUS.zh.md](STATUS.zh.md) |
| Linux 系统调用与 BFSC2 协议 | [SYSCALLS.md](SYSCALLS.md) | [SYSCALLS.zh.md](SYSCALLS.zh.md) |
| stage1 语言规范 | [stage1/SPEC.md](stage1/SPEC.md) | [stage1/SPEC.zh.md](stage1/SPEC.zh.md) |
| 汇编器手册 | [stage2/README_rvasm.md](stage2/README_rvasm.md) | [stage2/README_rvasm.zh.md](stage2/README_rvasm.zh.md) |
| 示例说明 | [examples/README.md](examples/README.md) | [examples/README.zh.md](examples/README.zh.md) |
| bfr 执行器 | [stage0/bfr/README.md](stage0/bfr/README.md) | [stage0/bfr/README.zh.md](stage0/bfr/README.zh.md) |

## 当前边界

Linux 系统调用模式、支持的调用与 BF 输入输出协议见 [SYSCALLS.zh.md](SYSCALLS.zh.md)。
完整的已实现 / 未实现清单见 [LIMITATIONS.zh.md](LIMITATIONS.zh.md)。主要边界：

- `.data*`、`.sdata*`、`.bss*`、`.sbss*` 按镜像地址映射为可写存储，BSS 初始为零。
  代码节和只读节可读取。
- 栈和工作区默认 256 字节，可用 `--ram-bytes` 调整。工作区从 `0x10000` 开始，
  与镜像重叠时移到镜像之后。初始 `sp` 在工作区顶部下方 64 字节并按 16 字节对齐。
- 静态地址直接访问，运行时地址通过共享访存服务。`lb/lbu/lh/lhu/lw` 和
  `sb/sh/sw` 支持小端、非对齐及跨字访问。动态访问未映射字节读零、写入忽略；
  只读字节不可写。静态可确定的非法访问在编译时报错。不提供 `malloc`。
- 直接使用 `RV32Compiler` 时，传入 `sections=asm.symbol_json['sections']` 和
  `base=asm.base`，以保留数据节与 BSS 的映射。
- 精简 I/O 头文件 [vm_stdio.h](examples/vm_stdio.h) 通过 `ecall` 实现 `getc` 和
  `putc`。`printf` 支持普通文本、`%%`、`%s`、`%c`。EOF 与 NUL 的返回值均为零。
- RV32M 的八条乘除指令均已实现，使用 `--arch rv32im` 启用。完整清单见
  [LIMITATIONS.zh.md](LIMITATIONS.zh.md)。

## 致谢

本项目大量使用 AI Agent 书写，感谢 DeepSeek v4.1 Flash 1214 和 GPT 6.3 Astra。

欢迎打赏，USDT-BEP20 收款地址：`0x8043457D5887a29c864F5628fE5b61dF0d000721`。
