# bfr

[English](README.md)

`bfr` 是 stage0 的 Brainfuck 执行器，使用 Rust 2024 edition 实现。它读取未压缩的
`.bf` 文本或压缩的 `.bfc` 文件，进行折叠和优化，再用优化解释器、x86-64 JIT 或
AOT 后端（有 clang 时使用 LLVM 编译的循环内核）执行，同时提供热力图和 Linux RV32
系统调用传输。

## 构建与运行

```sh
cd stage0/bfr
cargo build --release
printf 'abc' | ./target/release/bfr ../../build/md5.bf
```

`md5.bf` 输出 `900150983cd24fb0d6963f7d28e17f72`。首次运行会在程序旁写入
`<程序>.bfr_cache`，后续运行直接从缓存加载优化 IR。`--no-cache` 同时禁用读写；
启用 JIT/AOT 时缓存还会保存原生代码。

## 命令行

`bfr [options] program.(bf|bfc) [input-file]`

| 选项 | 含义 |
| --- | --- |
| `--interp` | 优化解释器 |
| `--jit`、`--fast` | x86-64 JIT 后端 |
| `--aot` | AOT 后端（生成或从缓存加载原生代码） |
| `--backend auto\|interp\|jit\|aot` | 选择后端；默认 `auto`（优化解释器） |
| `--no-fold` | 关闭游程折叠（同时关闭优化 pass） |
| `--no-opt`、`--no-optimize` | 跳过优化 pass |
| `--no-cache` | 不读写 `.bfr_cache` |
| `--max-steps N` | 超过 N 步后以退出码 3 中止（0 = 不限） |
| `--max-tape N` | 磁带跨度上限，单位字节（默认 67108864，0 = 不限） |
| `--allow-negative` | 允许数据指针移到 0 以下 |
| `-i, --input FILE` | 从 FILE 读取 `,` 输入 |
| `-o, --output FILE` | 把程序输出写入 FILE |
| `--dump-tape FILE` | 退出时把磁带 `[min..max]` 原始字节写入 FILE |
| `--linux-syscalls` | 启用 Linux RV32 系统调用传输（BFSC1/BFSC2） |
| `--trace-syscalls` | 在 stderr 跟踪系统调用请求 / 回复（需要 `--linux-syscalls`） |
| `--heatmap` | 启用代码 + 内存 + 指针热力图 |
| `--heatmap-code FILE` | 代码执行次数 BMP |
| `--heatmap-mem FILE` | 内存访问次数 BMP |
| `--heatmap-ptr FILE` | 指针位置 BMP |
| `--heatmap-width N` | 热力图每行格数 |
| `--heatmap-data FILE` | 原始计数 TSV |
| `--heatmap-region-map FILE` | BF 区间 → 区域映射 TSV |
| `--heatmap-region-data FILE` | 每区域计数 TSV（与 `--heatmap-region-map` 同时使用） |
| `--stats-json` | 在 stderr 输出 JSON 统计 |
| `--quiet` | 不输出人类可读统计 |
| `--debug` | 在 stderr 输出加载 / 后端 / AOT 进度（设置 `BFR_DEBUG` 亦可启用） |
| `--check` | 只解析和校验 |

退出码：`0` 正常（或客体退出状态），`1` 运行时 / IO / 磁带错误，`2` 解析或损坏
错误，`3` 超过 `--max-steps`（或在 `--allow-negative` 下发生磁带错误）。

## 流程

1. **加载**（`loader.rs`）：`.bf` 按 1 MiB 分块读取。`.bfc` 按 `BFC\x04` 头识别，
   用 `stage0/lzma/` 中的 7-Zip LZMA SDK 解码器（由 `build.rs` 编译）解码；解码出
   的 1 MiB 块送入解析器，并校验声明长度与 LZMA 结束标记。截断或损坏的文件会报告
   为损坏，而不是括号错误。
2. **解析 / 折叠**（`parse.rs`）：流式解析，合并连续 `+/-` 与 `>/<` 游程，建立
   括号匹配。支持任意大的文件，不把源文本整体留在内存。
3. **优化**（`optimizer.rs`）：生成优化 IR 与循环侧表（`--no-opt` 跳过）。优化后
   的程序保留原始命令权重，因此步数与折叠后的程序一致。
4. **执行**：`interp.rs`、`jit.rs`、`llvm.rs`、`heat.rs` 分别提供解释器、原生代码和
   追踪 / 热力图后端；`cache.rs` 负责 `.bfr_cache` 读写。

## 优化内容

- **词法级**：游程折叠、相邻同向 `+/-` 与 `>/<` 合并抵消、权重转移。
- **窥孔 / 死代码**：直线块内的死存储消除（加法在读取前就被覆盖）、空操作删除、
  常量传播；已知为零的循环直接跳过，已知非零的 `[` 去掉条件判断。
- **数据流 / 循环**：循环分类为 Clear、Linear/Even（闭式迭代次数与目标增量）、
  IfClear、Scan、Byte、Walk 或通用 Cache；相同循环形状共享结果，循环缓存记录
  输入 / 输出 / 步数以便后续命中。
- **指针与内存**：偏移折叠（`ptr` 仅在必要时移动）、相对偏移访存、磁带按需几何
  增长、`--max-tape` / 负地址检查。
- **步数口径**：优化操作保留原始命令权重，统计步数与原始折叠操作一致。

折叠让大程序变得可执行：生成的 BF 远大于 stage1 源码，一次折叠操作可以覆盖整段
`+ - > <` 字符。步数口径保持可比，因为折叠不改变每个字符的权重。

## 后端与缓存

- **解释器**（默认）：直接派发优化 IR。热路径使用原始指针和循环闭式快路径；
  循环结果缓存减少重复派发。派发循环对不限步数（`--max-steps 0`）有单独特化，
  每个操作都不再做步数上限检查。
- **JIT**（`--jit` / `--fast`）：`jit.rs` 把支持的 IR（`Add`、`Move`、`Out`、
  `In`、`Clear`、`Linear`、`IfClear`、`Set`、`JZ`、`JNZ`、`CacheJZ`、`CacheJNZ`、
  `Nop`）编译为位置无关的 x86-64 机器码。I/O 与磁带扩容通过 `JitCtx` 中的函数
  指针调用。含不支持操作（`Scan`、`Byte`、`Walk`）或代码体积超限的程序回退到
  解释器（统计中 `jit_code_bytes=0`）。
- **AOT**（`--aot`）：存在 `clang` 工具链时使用 `llvm.rs` 的 LLVM 内核后端。查找
  顺序为 `BFR_CLANG`、`CLANG`、`PATH` 上的 `clang`、Windows 上
  `%LOCALAPPDATA%/Android/Sdk/ndk` 下的 NDK，以及常见的 LLVM 安装目录。
  `llvm.rs` 按形状（相对操作和权重完全相同的循环体）对 `CACHE_JZ`/`CACHE_JNZ`
  循环分组，为每个支持的形状生成一个函数，以 `-O2` 编译为目标文件，并提取无重定位
  的 `.text` 代码及其符号偏移，连同优化 IR 一起存入 `.bfr_cache`。运行时由解释器
  处理循环缓存探测与命中；对支持的形状未命中时调用原生内核在磁带上执行剩余循环
  迭代，再把结果写入循环缓存。没有 clang、编译失败或没有支持的形状时，`--aot`
  回退到 x86 JIT 生成器，再回退到解释器。`--debug`（或 `BFR_DEBUG`）会输出缓存
  命中 / 未命中、clang 查找、形状分析、编译耗时与内核调用次数。
- **缓存**（`cache.rs`）：魔数 `BFRCACHE`，版本 6，72 字节头，包含版本、标志、
  128 位内容哈希加 64 位文件长度（共 192 位）、IR 与原生代码的未压缩 / 压缩长度。
  IR 与原生代码分别用 LZ4 块压缩；原生负载以一个种类字节开头（`0` = x86 JIT
  代码，`2` = LLVM 循环内核）。候选路径依次为：源文件旁、当前目录、Windows 上的
  `%USERPROFILE%\AppData\LocalLowfr\cache\<hash[0]>.bfr_cache`。不匹配或损坏的
  缓存会被忽略并重建。

缓存以源文件内容哈希与折叠 / 优化选项为键，所以修改程序或选项会触发重建，不会
加载过期结果。

## 热力图

热力图模式（`--heatmap*`）不运行会改变指令映射的优化 pass，也不使用 JIT/AOT 快速
路径。`heat.rs` 直接解释折叠后的原始操作：

- `code`：把每个折叠操作展开为逐 BF 字符的执行次数。
- `mem`：统计 `+ - . , [ ]` 对每个单元地址的访问次数（指针移动不计）。
- `ptr`：统计每步后的指针地址；折叠移动用差分数组做区间加，长距离移动仍是 O(1)。
- Clear/Linear/Even 循环用闭式展开统计，其余循环逐操作执行，结果与 `--no-fold`
  逐字节一致。
- 输出 24 位自底向上 BMP（对数归一化暖色渐变）、原始计数 TSV（`#code`、`#memory`、
  `#pointer` 节）以及区域聚合 TSV。
- 宽度默认为 `ceil(sqrt(格数))`，最后一行不足补黑。
- 区域映射：TSV 每行 `start<TAB>end<TAB>region`（`#` 开头为注释），左闭右开区间
  必须恰好覆盖 `[0, n_cmd)`。输出以 `#region<TAB>id<TAB>exec` 开头，以 `#total`
  结尾。
- 未启用热力图时不分配统计数组，热路径不增加分支。

## Linux 系统调用

`--linux-syscalls` 启用 stdio 传输。BF 输出中出现 `0x1e` 时开始一帧 BFSC2
（`BFSC2 nr a0..a5 : blob[:blob]*`）或 BFSC1（`BFSC1 nr a0 a2 a3 : payload`），
以 `\n` 结束。回复为 8 位十六进制结果，BFSC2 成功且返回数据时附带 `:hexdata`。
编译器发出 BFSC2，运行器同时接受 BFSC1，用于手工协议调试和既有测试。

`syscall.rs` / `syscall_impl.rs` 实现身份、时间、随机数、文件 / 目录、管道 /
dup / fcntl、stat/getdents64、退出以及 socket（socketpair、TCP/UDP、send/recv/msg、
选项、shutdown）调用。`--trace-syscalls` 在 stderr 输出 `[bfr:syscall]` 行，即使
启用 `--quiet` 也输出。JIT/AOT 通过上下文辅助函数调用同一引擎。支持的调用清单与
协议细节见 [../../SYSCALLS.zh.md](../../SYSCALLS.zh.md)。

## LLVM 后端

LLVM 是 `--aot` 的可选运行时工具链，不是构建依赖：`cargo build` 从不调用 LLVM。
`--aot` 在没有已缓存原生代码时由 `llvm.rs` 查找 clang，把支持的缓存循环形状转换为
文本 LLVM IR，用 `clang -O2` 编译成目标文件。只有当 `.text` 段不含重定位时才提取
机器码，并把内核代码存入 `.bfr_cache`。缺少 clang、编译失败或程序没有支持的缓存
循环形状时，`--aot` 回退到 `jit.rs` 自带的 x86-64 生成器，再回退到解释器。热力图
不走这些原生路径：`--heatmap*` 使用 `heat.rs` 的追踪后端，保留原始 BF 指令到计数
的精确映射。

## 源码结构

| 文件 | 作用 |
| --- | --- |
| `src/main.rs` | 命令行流程、缓存 / 后端调度、统计输出 |
| `src/cli.rs` | 选项解析与校验 |
| `src/loader.rs` | `.bf`/`.bfc` 加载与文件哈希 |
| `src/parse.rs` | 流式解析、折叠、括号匹配 |
| `src/op.rs` | 原始 / 优化 IR 与循环侧表定义 |
| `src/optimizer.rs` | 优化 pass、循环分类、IR 发射 |
| `src/interp.rs` | 优化解释器与循环结果缓存 |
| `src/jit.rs` | x86-64 JIT/AOT 代码生成与执行 |
| `src/llvm.rs` | LLVM 循环内核 AOT 后端：形状分析、IR 生成、调用 clang、目标文件提取 |
| `src/cache.rs` | `.bfr_cache` 序列化与校验 |
| `src/heat.rs` | 热力图统计、追踪执行、BMP/TSV 输出 |
| `src/syscall.rs` | Linux 系统调用接口 |
| `src/syscall_impl.rs` | BFSC1/BFSC2 传输与宿主系统调用实现 |
| `src/tape.rs` | 可增长双向磁带 |
| `src/io.rs` | 输入输出缓冲 |
| `src/stats.rs` | 运行统计与人类 / JSON 输出 |
