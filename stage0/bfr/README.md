# bfr

`bfr` 是 `stage0` 下的 Brainfuck 执行器，使用 Rust 2024 edition 实现，针对执行性能优化，支持传统解释器、x86-64 JIT 与 AOT 缓存后端。

## 构建与运行

```sh
cd stage0/bfr
cargo build --release
printf 'abc' | ./target/release/bfr ../../build/md5.bf
```

`md5.bf` 输出 `900150983cd24fb0d6963f7d28e17f72`。首次运行会在源文件旁生成 `<program>.bfr_cache`，之后的运行直接加载缓存中的优化结果（`--no-cache` 可禁用缓存；使用 JIT/AOT 时缓存同时保存原生代码）。

## 命令行

`bfr [options] program.(bf|bfc) [input-file]`，常用选项：

- `--interp` / `--jit`(`--fast`) / `--aot` / `--backend NAME`：选择执行后端，默认 `auto`（优化解释器）。
- `--no-fold`、`--no-opt`：关闭折叠或优化 pass。
- `--no-cache`：不读取也不写入 `.bfr_cache`。
- `--max-steps N`、`--max-tape N`、`--allow-negative`、`-i FILE`、`-o FILE`、`--dump-tape FILE`。
- `--linux-syscalls`、`--trace-syscalls`：启用 BFSC1/BFSC2 Linux RV32 syscall 传输。
- `--heatmap`、`--heatmap-code FILE`、`--heatmap-mem FILE`、`--heatmap-ptr FILE`、`--heatmap-width N`、`--heatmap-data FILE`、`--heatmap-region-map FILE`、`--heatmap-region-data FILE`。
- `--stats-json`、`--quiet`、`--check`。

退出码：`0` 正常（或 guest exit 状态），`1` 运行时/I/O/磁带错误，`2` 解析错误，`3` 超出 `--max-steps`。

## 运行流程

1. **加载**：`loader.rs` 流式读取 `.bf`；`.bfc` 识别 `BFC\x04` 头并通过 `build.rs` 编译的 `stage0/lzma` 7-Zip LZMA SDK 解码器分块解码，边解码边送入解析器，校验解压长度。
2. **解析/折叠**：`parse.rs` 流式解析，合并连续 `+/-` 与 `>/<` 游程，建立括号匹配；支持任意大文件且不整体驻留源文本。
3. **优化**：`optimizer.rs` 生成优化 IR 与循环侧表（可通过 `--no-opt` 跳过）。
4. **执行**：`interp.rs`、`jit.rs`、`heat.rs` 分别提供解释器、原生代码、追踪/热力图后端；`cache.rs` 负责 `.bfr_cache` 读写。

## 优化内容

- **词法级**：游程折叠、相邻同向 `+/-` 与 `>/<` 合并抵消、权重转移。
- **窥孔/死代码**：直线块内被覆盖的加法死存储消除、无操作压缩、常量传播；已知为零的循环直接跳过，已知非零的 `[` 消去条件判断。
- **数据流/循环**：循环分类为 Clear、Linear/Even（闭式迭代次数与目标增量）、IfClear、Scan、Byte、Walk、通用 Cache；共享循环形状与结果缓存，记录输入/输出/步数用于后续命中。
- **指针与内存**：偏移折叠（`ptr` 仅在必要时移动）、相对偏移访存、小初始磁带按需几何增长、`--max-tape`/负地址检查。
- **步数口径**：优化操作保存原始命令权重，统计步数与原始折叠操作一致。

## 后端与缓存

- **解释器**（默认）：优化 IR 直接派发，热路径使用原始指针与循环闭式快路径；循环结果缓存降低重复循环派发。
- **JIT**（`--jit`/`--fast`）：`jit.rs` 将支持的 IR（Add/Move/Out/In/Clear/Linear/IfClear/Set/JZ/JNZ/CacheJZ/CacheJNZ）编译为位置无关 x86-64 机器码，通过 `JitCtx` 函数指针调用 I/O 与磁带扩容辅助函数；不支持或超大的程序自动回退解释器（统计中 `jit_code_bytes=0`）。
- **AOT**（`--aot`）：复用 JIT 代码生成，首次运行时编译原生代码并连同优化 IR 写入 `.bfr_cache`，后续运行直接加载执行，无需单独的编译或运行镜像命令。缓存以源文件 192-bit 哈希与折叠/优化选项校验，机器码仅含相对跳转和间接调用，可跨进程复用。
- **缓存**：`cache.rs` 保存 `Program`（IR、循环侧表、解析统计）及可选原生代码，IR 与原生代码分别用 LZ4 块压缩存储（`md5.bf` 的缓存约 5.4 MB）；默认运行自动写入/读取优化结果，`--aot`/`--jit` 在需要时把原生代码写回缓存。

## 热力图

热力图模式（`--heatmap*`）不运行会改变指令映射的优化 pass，也不使用 JIT/AOT 快速路径，而是由 `heat.rs` 的追踪后端直接解释原始折叠操作：

- `code`：按原始 BF 字符展开每个折叠操作的执行次数。
- `mem`：统计 `+ - . , [ ]` 对单元地址的访问次数。
- `ptr`：统计每一步后的指针地址；折叠移动用差分数组做区间加。
- Clear/Linear/Even 循环使用与 `bf_run` 相同的闭式展开统计，其余循环逐操作执行，保证与 `--no-fold` 结果逐位一致。
- 输出 24 位自底向上 BMP（暖色对数渐变）、原始计数 TSV，以及按区间映射聚合的区域热力 TSV。
- 未启用热力图时不分配任何统计数组、不在热路径增加分支。

## Linux syscalls

`--linux-syscalls` 启用与 `bf_run` 相同的 stdio 传输：BF 输出中 `0x1e` 开始 BFSC1（`BFSC1 nr a0 a2 a3 : payload`）或 BFSC2（`BFSC2 nr a0..a5 : blob[:blob]*`）帧，以 `\n` 结束；回复为 8 位十六进制返回值，BFSC2 成功时附带 `:hexdata`。`syscall.rs`/`syscall_impl.rs` 实现身份、时间、随机数、文件/目录、管道/dup/fcntl、stat/getdents64、退出以及 socket（socketpair、TCP/UDP、send/recv/msg、选项、shutdown 等）调用。`--trace-syscalls` 在 stderr 输出与 `bf_run` 一致的 `[bf_run:syscall]` 跟踪；JIT/AOT 通过上下文中的辅助函数调用同一引擎。

## 关于 LLVM

未将 LLVM 作为默认依赖：项目运行环境不保证存在 LLVM/clang/llc；且热力图要求保留原始 BF 指令到机器码的精确映射，LLVM 优化会合并/消除指令，需额外维护调试位置与计数插桩，成本高且易破坏统计一致性。当前采用自带的轻量 x86-64 代码生成器，生成位置无关、可缓存的原生代码，同时保留追踪后端作为热力图的精确路径。

## 源码结构

| 文件 | 作用 |
| --- | --- |
| `src/main.rs` | 命令行流程、缓存/后端调度、统计输出 |
| `src/cli.rs` | 选项解析与校验 |
| `src/loader.rs` | `.bf`/`.bfc` 流式加载与哈希 |
| `src/parse.rs` | 流式解析、折叠、括号匹配 |
| `src/op.rs` | 原始/优化 IR 与循环侧表定义 |
| `src/optimizer.rs` | 优化 pass、循环分类、IR 发射 |
| `src/interp.rs` | 优化解释器与循环结果缓存 |
| `src/jit.rs` | x86-64 JIT/AOT 编译与执行 |
| `src/cache.rs` | `.bfr_cache` 序列化与校验 |
| `src/heat.rs` | 热力图统计、追踪执行、BMP/TSV 输出 |
| `src/syscall.rs` | Linux syscall 对外接口 |
| `src/syscall_impl.rs` | BFSC1/BFSC2 与 host syscall 实现 |
| `src/tape.rs` | 可增长双向磁带 |
| `src/io.rs` | 输入输出缓冲 |
| `src/stats.rs` | 运行统计与人类/JSON 输出 |
