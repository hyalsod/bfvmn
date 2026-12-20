# `bf_run` modules

这些 `.inc` 文件按职责拆分 `bf_run` 的实现。`stage0/bf_run.c` 按下面的顺序
包含它们，保持单一编译单元，让编译器可以跨模块内联和优化。

| 文件 | 内容 |
| --- | --- |
| `common.inc` | 错误处理、分配、计时和选项辅助函数 |
| `program.inc` | `.bf` / `.bfc` 载入、LZMA 解码、扫描和操作码生成 |
| `tape_io.inc` | 双向磁带和标准输入输出缓冲 |
| `snapshot.inc` | 磁带快照 |
| `pixel.inc` | BMP 输出和 Windows 像素窗口 |
| `heatmap.inc` | 代码、内存和指针热力图 |
| `config.inc` | 运行统计和命令行解析 |
| `loop_cache.inc` | 无 I/O、指针回到起点的小循环的输入、结果和步数缓存 |
| `jit.inc` | x86-64 动态机器码生成，包含直线指令、线性循环和扫描优化；仅由 `--fast` 启用 |
| `executor.inc` | 快速路径和完整解释循环 |
| `reporting.inc` | 磁带转储、统计输出和检查结果 |

修改模块后直接运行 `python stage0/build.py` 即可构建。构建脚本会把这些片段
纳入增量构建的依赖检查。

`--fast` 对大型未压缩文件使用单遍解析；较大的循环在首次执行时分类。
AVX2 可用时，JIT 对步长为 9 的扫描使用批量读取，靠近磁带边界时使用标量路径。
