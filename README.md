# bfvmn —— C → Brainfuck 四级编译链

把 C 语言编译成标准 Brainfuck。四个 stage 逐级下降，任一级都能单独运行和测试。

> 感谢 DeepSeek-V4.1-Flash 和 GPT-6.3 Astra 对本项目的大力支持
>
> 关于名字：原本是像写成一个虚拟机的，但是因为性能原因改变了路线。名字中的n是Next的意思，其实之前已经失败过一次了...

## 流水线

```
  C 源码
    │  riscv-none-elf-gcc 15.2.0  -march=rv32i -mabi=ilp32 -O2 -S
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
    │  stage0/bf_run.c                  解释器
    ▼
  执行
```

## 目录结构

```
compiler.py                  端到端 CLI：C → BF
asm_heatmap.py               汇编指令 ↔ BF 区间确定性映射与 HTML 热力报告生成
bf_explain.py                BF 编译解释 HTML 生成（逐段说明 BF ↔ 汇编 ↔ stage1）
demo.c                       示例：循环 + 函数调用 + printf
examples/                    md5.c（真实程序）、vm_stdio.h、linux_syscall.h 与 linux_*.c 系统调用示例

stage0/                      标准 Brainfuck（8 位 cell，唯一真实执行层）
  bf_run.c                   解释器入口与模块装配
  runner/                    解释器模块：程序加载、执行、磁带、I/O、快照、像素、热力图、CLI
  bfc.py                     .bfc 压缩格式的编码器（解码器在 runner/program.inc 里）
  lzma/                      7-Zip LZMA SDK 解码器（LzmaDec.c，Public domain）

stage1/                      三磁带 32 位 BF + 字级运算
  SPEC.md                    语言规范（权威）
  ref_s1.py                  参考解释器（实现全部 SPEC 指令）
  s1_to_bf.py                → stage0 的 polyfill
  bfcore.py                  BF 代码缓冲 + 绝对磁头位置追踪（各宏库的基类）
  bytebf.py                  4×8bit 字节通道宏库
  wordops.py                 32 位运行时字运算
  runtimeops.py              运行时位运算 / 移位 / 比较

stage2/                      RV32I（倒数第二层）
  rvasm.py                   RV32I 汇编器 + 链接器
  rv32i_to_s1.py             RV32I → stage1 编译器
  rv32i_sim.py               RV32I 参考模拟器（对拍基准）
  README_rvasm.md            汇编器完整手册

tests/                       测试套件（232 项）
```

## 实测结果

下表每项都由 `tests/test_e2e.py` 自动验证：stage1 参考解释器与 BF 真实执行  
两条路的寄存器/输出必须一致，且等于人工计算的期望值。

| C 程序                           | 期望       |
| ------------------------------ | -------- |
| 算术 + 位运算组合式                    | 60       |
| 单层 for 循环 `Σi, i<10`           | 45       |
| 比较 / 条件（含三目）                   | 13       |
| 双层嵌套 for                       | 12       |
| 函数调用 `add3(1,2,3)*2`           | 12       |
| `mul_(6,7)`（rv32im）            | 42       |
| `fib(10)`（递归）                  | 55       |
| `vm_putbyte('H','i','!','\n')` | 输出 `Hi!` |

另有独立用例：数组 + 栈帧 + 子字访存（`test_array.py`）、  
递归与真实程序 MD5（`test_md5.py`）。

## 用法

可写全局变量、链表、跨字节缓冲区和大栈示例见 [examples/README.md](examples/README.md)。

需要 Python 3、宿主机 GCC 和 RISC-V GCC。编译器优先查找 `build/tc/x/` 下的  
xPack 15.2.0，也可从 PATH 找到 `riscv-none-elf-gcc` 或 `riscv64-unknown-elf-gcc`。  
Windows 也可在 Visual Studio 开发者命令提示符中设置 `BFVMN_CC=cl`，使用 MSVC 构建解释器。

```powershell
# 编译并直接运行
python compiler.py demo.c --entry main_ --run

# 生成压缩产物（默认行为，体积小几百倍）
python compiler.py examples/md5.c -o build/md5.bfc

# 需要未压缩的 .bf 时才显式要求
python compiler.py examples/md5.c -o build/md5.bf --no-compress

# 管道输入
'abc' | python compiler.py examples/md5.c --run
# 900150983cd24fb0d6963f7d28e17f72

# 为栈和工作区配置 4096 字节 RAM
python compiler.py demo.c --entry main_ --ram-bytes 4096 --run

# 汇编级代码热力图：编译、运行并生成自包含 HTML 报告
'abc' | python compiler.py examples/md5.c --asm-heatmap -o build/md5.bfc
# 报告：build/md5_heatmap/report.html

# BF 编译解释：不运行程序，逐段说明 BF 每一部分对应哪些指令与功能
python compiler.py examples/check_longlong.c --entry main_ --explain -o build/ll.bfc
# 报告：build/ll_explain.html
```

`--keep` 保留中间文件（`.s` / `.bin` / `.sym.json` / `.s1`），便于逐层验证。  
编译日志和运行统计走 stderr。`--max-steps` 限制 BF 步数，默认 0 不限。

省略 `--entry` 时依次查找 `_start`、`main`、`main_`。找不到入口或入口不在
可执行代码中时编译会报错；也可用 `--entry NAME` 显式指定。

### 解释器

`--run` 会在 `build/bf_run.exe` 缺失或比源文件旧时自动构建。也可手动构建后  
复用同一个 BF（bf_run 依赖 `stage0/lzma/`，用统一的构建脚本即可）：

```powershell
python stage0/build.py                             # -> build/bf_run.exe
python compiler.py examples/md5.c -o build/md5.bfc
'abc' | .\build\bf_run.exe --quiet build/md5.bfc
```

`bf_run` 把相邻的 `+ - > <` 折叠成计数操作以提速，但步数计数始终按原始字符数  
统计，因此 `--no-fold` 与折叠模式的步数逐位相同。

`--fast` 在 x86-64 上启用动态机器码执行，合并直线指令并展开可计算的循环。
支持 AVX2 的机器还会批量扫描步长为 9 的循环；其他处理器使用标量路径。
较大的未压缩 `.bf` 文件使用单遍解析，超过 JIT 大小上限的程序使用解释器。
它与快照、像素和热力图选项互斥，Linux syscall transport 和 `--trace-syscalls` 仍可使用。
有限 `--max-steps` 运行会回退到解释器，以保留原有中止语义。

### 压缩格式 `.bfc`

**默认就输出压缩的 `.bfc`**，`bf_run` 能直接执行它。未压缩的 `.bf` 动辄几百 MB，  
所以变成需要主动要求的例外：

```powershell
python compiler.py examples/md5.c -o build/md5.bfc   # 默认：压缩
python compiler.py examples/md5.c --no-compress      # 例外：未压缩 .bf
.\build\bf_run.exe build\md5.bfc < input.txt         # 与跑 .bf 完全等价
python stage0/bfc.py build/md5.bf --verify           # 单独压缩已有 .bf 并校验
```

格式就是**整份 BF 文本过一次 7-Zip 的 LZMA（LZMA1）**，没有中间编码层。实测：

| 文件           | 原始         | `.bfc`    | 比例    | 倍数  |
| ------------ | ---------- | --------- | ----- | --- |
| `md5` 产物     | 76,544,422 | 161,411 | 0.211% | 474x |
| `fib(10)` 产物 | 77,356,629 | 145,622 | 0.188% | 531x |

> 早先版本用 LZ4：`md5` 压出来约 1.32% ；换成 7-Zip 的 LZMA 后是 0.211%，
> **体积小 6 倍多**。LZMA 参数取 preset 3 + 1 MiB 字典（不是最慢最小的
> preset 6 + 8 MiB）：preset 6 压 76 MB 要约 2 秒、约 100 MB 内部状态，
> preset 3 只要约 0.3 秒、约 10 MB，压缩率仍然远好于 LZ4。字典大小写在
> 文件头属性里，解码端不依赖编码时的参数。
>
> 编码端直接用 Python 标准库 `lzma`（`FORMAT_RAW` + `FILTER_LZMA1`，无需
> 安装任何第三方模块）；解码端是随仓库的 7-Zip LZMA SDK `LzmaDec.c`
> （Public domain，见 `stage0/lzma/`）。没有套 `.7z` 归档容器：bfc 永远是
> 单个字节流，容器里的文件名/CRC 等结构对执行没有意义，压缩率全部来自
> LZMA1 裸流。
>
> 格式版本从 `0x03` 升到 `0x04`，旧的 LZ4 `.bfc` 文件不能直接执行，用
> `compiler.py` 或 `stage0/bfc.py` 重新压缩即可。

关键性质：

- **步数与压缩无关**。`.bfc` 与 `.bf` 的 `steps`、`dispatched_ops`、  
  `program_commands`、磁带范围、输出全部逐项相同（`tests/test_bfc.py` 逐条验证）。
- **流式翻译 + 流式压缩，内存占用低**。`Translator` 不再把上千万个片段
  存成 Python 字符串列表，而是每生成约 1 MiB BF 文本就交给流式 LZMA
  压缩器；完整 76 MB BF 文本从未在内存里出现过。实测 md5 编译进程峰值
  内存约 24 MB（此前约 430 MB），`[4/4]` 步骤耗时约 2.5 秒（此前约 4 秒，
  其中翻译约 2.2 秒、压缩约 0.3 秒）。
- **压缩全程在内存里**。输出 `.bfc` 只有百 KB 级，在内存里收集完一次性写盘，
  不产生任何中间文件。
- **压缩仍然快**。preset 3 下 76 MB 约 0.3 秒（测试里保留 3 秒的性能底线，
  防止有人把慢实现加回来）。
- 文件头记录原始长度，解码要求 LZMA 流完整读到结束标记且产出长度一致，
  截断的文件会明确报「损坏」而不是被误判成「括号不配对」。`--check` 对
  `.bfc` 同样可用。

LZMA SDK 源码随仓库放在 `stage0/lzma/`，只用到解码（`LzmaDec.c`）。编译
入口统一在 `stage0/build.py`，不用再记「要不要加 LzmaDec.c」。

### 磁带快照

`--snapshot-every N` 配合 `--snapshot-dir DIR`，每执行 N 个磁带写操作（`+` `-` `,`  
的字符数，N 最小 1000）就把当前磁带存一张快照到目录，按时间顺序编号：

```powershell
.\build\bf_run.exe --snapshot-every 100000 --snapshot-dir build/snaps big.bf
```

目录内是 `snapshot_00000001.bin`（裸磁带字节，范围 = 当时已触及的  
`[min_addr..max_addr]`）和 `index.tsv`（每张一行：`seq steps write_ops min_addr
max_addr bytes file`）。快照点严格落在 N 的整数倍上，折叠操作跨过多个边界时会被  
切段，因此折叠与 `--no-fold` 产生**逐字节相同**的快照序列。与只在退出时存一张的  
`--dump-tape` 不同，快照是运行过程中的多张，用于观察内存如何逐步长出来。

### 像素视图

把磁带当成一块**标准 24 位 BMP 的像素数据区**来看：一个像素占三个连续字节，  
依次是蓝、绿、红，所以 `--pixel 64x32` 是 64×32 个像素、吃 6144 个磁带单元，  
正好是 BMP 像素数组的大小（54 字节文件头由工具生成，不在其中）。

```powershell
# 独立窗口实时看（Windows）—— 默自动放大，拖动窗口可缩放
.\build\bf_run.exe --pixel 128x64 --pixel-window big.bf

# 退出时导出成 BMP，随便找个看图软件
.\build\bf_run.exe --pixel 256x128 --pixel-bmp build/mem.bmp big.bf
```

两种输出可以组合，画的是同一幅**彩色**图：磁带里三个字节直接决定一个像素的  
蓝、绿、红，没有灰度化。`--pixel-base N` 指定画面左上角对应哪个磁带地址，  
`--pixel-every N` 控制刷新间隔（磁带写操作数，默认 100 万）。

窗口里位图始终是原始的 W×H，显示时按**整数倍最近邻**放大（1 个磁带像素 =  
scale×scale 个屏幕方格），所以放大后是干净的色块，不会被插值糊掉。打开时会  
自动选一个让画面足够大的倍数（磁带像素往往只有几十乘几十，1:1 根本看不清）。  
窗口操作：**拖动边框**改变大小会自动重新铺满，**滚轮**或 **+/-** 手动调倍数，  
**F** 回到自动铺满，**Esc** 或关窗只是隐藏窗口（程序继续跑完）。

程序执行 `,` 等待输入时，窗口**不会假死**：阻塞读跑在后台线程，主线程边等边  
处理窗口消息，所以卡在等 stdin 的时候仍然可以拖动、缩放、重绘。

代价是慢：每帧要重扫磁带并重绘，刷新越密、画面越大越慢。像素视图允许**跳帧**  
（每个操作最多画一次），所以不会因为刷新点密集而卡死。

> 终端逐字符渲染已移除：颜色在多数控制台里不可靠、分辨率也太低，实际没法看。  
> 要看实时画面请用 `--pixel-window`。

### 热力图（代码 / 内存访问 / 内存指针）

运行结束时把统计写成 24 位 BMP。最简用法是直接 `--heatmap`：一次开启三项，  
默认输出到程序同级的 `<程序名去扩展名>_heatmap/` 目录：

```powershell
.\build\bf_run.exe --heatmap build/md5.bfc
# 生成 build/md5_heatmap/{code.bmp, memory.bmp, pointer.bmp}
```

需要自定路径时可用单独选项：

```powershell
.\build\bf_run.exe --heatmap-code build/code.bmp `
                   --heatmap-mem  build/mem.bmp  `
                   --heatmap-ptr  build/ptr.bmp  `
                   --heatmap-data build/heat.tsv big.bf
```

- `--heatmap`：一键启用代码/内存/指针三张热力图；默认目录  
  `<程序文件名去掉扩展名>_heatmap/`，文件名为 `code.bmp`、`memory.bmp`、  
  `pointer.bmp`。显式给出的 `--heatmap-code` 等路径优先。
- `--heatmap-code`：每个原始 BF 指令字符的执行次数（折叠游程展开后与  
  `--no-fold` 完全一致）。
- `--heatmap-mem`：每个磁带地址被 `+ - . , [ ]` 访问的次数（`>` `<` 移动不计）。
- `--heatmap-ptr`：每一步执行后数据指针所在的地址（移动记目的地，所有地址  
  计数之和恒等于总步数）。
- `--heatmap-data`：把已启用统计的原始计数写成 TSV（`#code` / `#memory` /  
  `#pointer` 节），方便精确分析。`--heatmap-code` 等可单独使用。
- `--heatmap-width N`：每行格数；**不指定时自动取 `ceil(sqrt(格数))`**，  
  让每张图大致呈正方形（最后一行不足补黑）。图像颜色为 log 归一化的暖色  
  渐变：黑→紫→红→橙→近白。

热力图计数与折叠无关：折叠与 `--no-fold` 生成的 TSV 和 BMP 逐字节相同。  
计数数组按已覆盖地址区间几何增长（支持负地址）；折叠移动用差分数组做区间  
加，长距离移动仍是 O(1)。开启热力图**不会关闭** `transfer_loop` 短循环快速  
路径：折叠循环按等价公式一次展开计数（代码、访问、指针均与逐操作逐位一致），  
所以大程序开热力图的额外开销很小。

### 汇编级代码热力图（`compiler.py --asm-heatmap`）

`bf_run` 的 `code.bmp` 是逐 BF 指令字符的热力，但生成代码与汇编之间没有直接
对应关系。`--asm-heatmap` 利用 Python 编译链的**确定性**补上这层映射：

1. `stage2/rv32i_to_s1.py` 为每条发射的 stage1 行记录归属标签
   （`insn:0x地址` / `guard:0x地址` / `init` / `dispatch` / `mem:load` 等）；
2. `stage1/s1_to_bf.py` 在翻译时记录每条 stage1 指令生成的 BF 字节区间
   `[start, end)`，相邻同归属合并；
3. `compiler.py` 把 BF 区间按汇编指令归并成区域映射（`region_map.tsv`）；
4. `bf_run` 用新增的 `--heatmap-region-map` / `--heatmap-region-data` 在运行
   结束后按区间聚合逐字符执行次数，**不需要输出巨大的逐字符 TSV**；
5. `asm_heatmap.py` 生成自包含的 `report.html`（无需联网、无外部资源）。

```powershell
# 默认输出到 <输出程序去扩展名>_heatmap/；--asm-heatmap 隐含 --run
'abc' | python compiler.py examples/md5.c --asm-heatmap -o build/md5.bfc
# build/md5_heatmap/
#   report.html          交互式报告：左侧汇编热力表，右侧 BF 热力缩略图
#   asm_heatmap.json     机器可读模型（每条指令的 BF 区间、计数、统计）
#   region_map.tsv       BF 区间 -> 区域号映射（bf_run 输入）
#   region_counts.tsv    每个区域的聚合执行次数
#   program.s            对应的汇编源文件
```

`--asm-heatmap-dir DIR` 可改输出目录。报告支持：

- 按地址顺序列出汇编指令、所属函数、`.s` 行号、热力（归因 BF 步数）、
  占比、生成的 BF 字符数与平均每字符执行次数；可按地址/热力排序和搜索；
- 右侧 canvas 把 BF 指令按 `ceil(sqrt(N))` 自动近似正方形网格画出区域平均
  热力缩略图；悬停查看所在汇编指令，点击锁定并在左侧定位；
- 点击任意汇编指令后，右侧显示其对应的 **BF 区间 `#start–#end`** 以及
  **按自动网格换算的行/列坐标**，同时在缩略图上高亮该区间；
- 编译器生成的基本块守卫、外层调度、动态访存服务、系统调用引擎等开销
  区域单独列出，可查看它们占总步数的比例。

映射是编译确定性的：同一份源码重复编译得到逐字节相同的
`region_map.tsv` 与 `region_counts.tsv`；BF 区间恰好无缝覆盖全部 BF 指令，
区域计数之和恒等于 `bf_run` 统计的总步数（折叠与 `--no-fold` 一致）。

`bf_run` 也可单独使用区域映射：映射文件是 TSV，`#` 开头为注释，每行
`start<TAB>end<TAB>region`，区间左闭右开且必须恰好覆盖 `[0, n_cmd)`；
输出为 `#region<TAB>id<TAB>exec` 与末尾 `#total`。

```powershell
.\build\bf_run.exe --quiet --heatmap-region-map build/md5_heatmap/region_map.tsv `
                   --heatmap-region-data build/md5_heatmap/region_counts.tsv `
                   build/md5.bfc
```

### BF 编译解释（`compiler.py --explain`）

`--explain` 与 `--asm-heatmap` 共用同一套确定性映射，但**不运行程序**、也不
依赖 `bf_run`：编译完成后直接生成一个自包含的 HTML 报告，详细解释编译出来的
BF 文件每一部分是什么、对应哪条汇编指令、做了什么：

```powershell
python compiler.py examples/md5.c --explain -o build/md5.bfc
# 默认输出 build/md5_explain.html；可用 --explain-out FILE 指定路径
```

报告内容：

- **BF 字符统计**：`+ - > < [ ] . ,` 各出现多少次，以及整份 BF 的规模；
- **结构总览**：按 BF 偏移顺序把文件划分为顶层分区（初始化、外层分派循环的
  入口与回边、每个基本块、动态读/写服务、Linux 系统调用引擎），画出比例条
  并列出 BF 区间、长度、占比、功能说明；
- **逐片段解释**：每个分区再细分为与汇编指令 / 守卫对应的片段，点击后显示：
  - BF 区间 `#start–#end`、长度与占比，以及片段开头的 BF 代码预览
    （按字符类别着色）；
  - 对应的 RV32I 汇编指令、函数、`.s` 行号与中文语义（如 `lw t2,12(a0)` →
    从内存 `[a0 + 12]` 读取 32 位字；`call` 等伪指令的后半机器字归属到原指令）；
  - stage1 微指令构成（各操作码出现次数及含义）、`stage1` 源码行号范围与
    源码节选；
  - 所在分区的上下文说明。
- **搜索与筛选**：可按地址 / 指令 / 函数 / BF 区间搜索，按片段类型筛选；
  右侧函数分布表按 BF 生成顺序汇总各函数的指令数、BF 字符与占比。

映射由 `stage1/s1_to_bf.py` 在翻译时采集：每个 BF 片段记录归属标签、stage1
操作统计、源码行范围与前 160 个 BF 字符预览（流式翻译路径同样采集），再与
rvasm 导出的汇编指令清单合并。压缩与未压缩路径生成的解释模型逐项一致。

### 逐层验证

```powershell
python compiler.py examples/md5.c --keep -o build/md5.bfc

# stage2：RV32I 模拟器
'abc' | python stage2/rv32i_sim.py examples/md5_build/prog.bin `
            --sym examples/md5_build/prog.sym.json --entry _start

# stage1：参考解释器
'abc' | python stage1/ref_s1.py examples/md5_build/prog.s1
```

## 回归测试

```powershell
python tests/run_all.py       # 232 项（含 rvasm 38 项、端到端 16 项、.bfc 9 项）

# MD5 的完整 BF 用例（生成约 93 MB BF，较慢，默认跳过）
$env:BFVMN_MD5_BF = '1'
python tests/run_all.py
```

## 设计要点

| 主题                           | 文档                                     |
| ---------------------------- | -------------------------------------- |
| 总体架构、stage 划分、可行性论证          | [DESIGN.md](DESIGN.md)                 |
| 32 位 cell 的表示选择（4×8bit 字节通道） | [REPRESENTATION.md](REPRESENTATION.md) |
| polyfill 的布局、成本模型、指令覆盖       | [LOWERING.md](LOWERING.md)             |
| 已实现 / 未实现清单                  | [LIMITATIONS.md](LIMITATIONS.md)       |
| 性能实测数据                       | [FINDINGS.md](FINDINGS.md)             |
| 项目状态与代码规模                    | [STATUS.md](STATUS.md)                 |

## 当前边界

Linux 系统调用模式、支持的调用和 BF 输入输出协议见 [SYSCALLS.md](SYSCALLS.md)。

`.data*`、`.sdata*`、`.bss*`、`.sbss*` 按镜像地址提供可写存储，BSS 初始为零；  
代码和只读节可读取。栈和工作区默认 256 字节，可用 `--ram-bytes` 调整（至少  
64 字节，4 的倍数）。通常从 `0x10000` 开始；与镜像节重叠时移到镜像之后。  
初始 `sp` 在工作区顶部下方 64 字节并按 16 字节对齐。

已知地址直接访问；运行时地址通过共享访存服务读取或写入。`lb/lbu/lh/lhu/lw` 和  
`sb/sh/sw` 支持小端、非对齐及跨字访问。动态访问未映射的字节读零、写入忽略；  
只读字节不可写。静态可确定的非法访问会在编译时报错。RAM 越大，生成的 BF  
也越大；按程序需要配置容量。项目不提供 `malloc` 实现。

直接使用 `RV32Compiler` 编译汇编结果时，传入  
`sections=asm.symbol_json['sections']` 和 `base=asm.base`，以保留数据节与 BSS 的映射。

[精简 I/O](examples/vm_stdio.h) 使用 ecall 实现 `getc` / `putc`；`printf` 支持普通  
文本、`%%`、`%s`、`%c`。VM 中 EOF 和 NUL 的返回值均为零。

RV32M 的八条乘除指令均已实现。编译 C 时可用 `--arch rv32im` 启用 M 扩展，  
默认仍为 `rv32i`。示例见 [rv32m\_extension.c](examples/rv32m_extension.c)，运行方法见  
[示例说明](examples/README.md)。完整清单见 [LIMITATIONS.md](LIMITATIONS.md)。
