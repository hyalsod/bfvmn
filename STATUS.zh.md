[English](STATUS.md)

# 测试覆盖与复现

本文说明每一级如何验证、哪些测试文件覆盖哪些组件，以及如何从干净的工作区复现
一次运行。已实现 / 未实现的功能清单见 [LIMITATIONS.zh.md](LIMITATIONS.zh.md)。

## 1. 验证方式

同一个程序有三条独立的执行路径：

1. `stage2/rv32i_sim.py` 直接执行 RV32I 平坦镜像。
2. `stage1/ref_s1.py` 用参考解释器执行 stage1 程序。
3. `stage0/bfr` 执行生成的标准 Brainfuck。

测试会把这些路径互相对比，并与人工计算的期望值对比。例如
`tests/test_e2e.py` 的每个 C 用例同时经过 stage1 参考解释器和真实 BF 执行，
两者必须一致且等于期望值；`tests/test_translation.py` 把 polyfill 的输出与参考
解释器逐 cell 对比；`tests/test_rvasm.py` 把汇编镜像和反汇编与真实 GCC/binutils
逐字节对比。

## 2. 测试套件

`tests/run_all.py` 运行所有 `tests/test_*.py` 文件并汇总通过 / 失败数。需要编译
C 的测试依赖 [README.zh.md](README.zh.md) 中所述的 RISC-V GCC 工具链；缺少工具链
时这些测试会因找不到编译器而失败。可选功能的测试在缺少前置条件时跳过。

| 范围 | 测试文件 | 检查内容 |
| --- | --- | --- |
| 端到端 C → BF | `test_e2e.py`、`test_array.py`、`test_md5.py`、`test_compiler_entry.py` | 完整链路、数组 / 栈帧、MD5 与 `hashlib` 对比、入口解析与 CLI 错误 |
| RV32I 汇编器 | `test_rvasm.py` | 镜像和反汇编与真实 GCC/binutils 逐字节对比，伪操作、重定位、错误路径 |
| RV32I → stage1 | [test_dynamic_memory.py](tests/test_dynamic_memory.py)、`test_rv32m.py`、`test_float.py` | 字节和半字在各偏移的读写、跨字访问、部分字权限、跨层 M 扩展、编译期浮点折叠与运行期报错 |
| RV32I 代码生成 | [test_codegen_rv32.py](tests/test_codegen_rv32.py)、[test_sparse_memory.py](tests/test_sparse_memory.py) | 常量传播、间接跳转目标、工作区布局与全局变量直接访存、大块零初始化区间、权限和存储体边界 |
| Spike CPU | [test_spike_cpu.py](tests/test_spike_cpu.py)、[spike_cpu.c](tests/spike_cpu.c) | Sv32 重映射与权限、跨页故障、LR/SC、指令改写、定时器中断和关机 |
| stage1 → BF 代码生成 | [test_codegen_s1.py](tests/test_codegen_s1.py)、[test_indexed_walk.py](tests/test_indexed_walk.py) | 复制与比较融合、流式输出、16 位和 24 位索引、稀疏初始化和临时单元清零 |
| stage1 参考解释器与 polyfill | `test_translation.py`、`test_polyfill.py`、`test_polyfill_binop.py`、`test_polyfill_bitwise.py`、`test_shifts.py`、`test_word_add.py`、`test_word_bitop.py`、`test_bytebf_core.py`、`test_bytebf_incdec.py` | 每条 stage1 操作与参考解释器对拍 |
| BF 执行器与格式 | `test_bf_loops.py`、`test_bf_io_flush.py`、`test_bfc.py` | 循环语义、I/O 刷写、`.bfc` 往返、`.bf` 与 `.bfc` 步数一致 |
| 字操作后端 | [test_word_backend.py](tests/test_word_backend.py) | 用 BF 和 BFC 对照解释器，覆盖算术、字节输入输出、循环、稀疏和索引访存、磁带上限、缓存隔离、追踪和回退 |
| 热力图与报告 | `test_heatmap.py`、`test_asm_heatmap.py`、`test_explain.py` | 折叠无关的热力图、区域映射、HTML 报告 |
| Linux 系统调用与 HTTPS | `test_linux_syscalls.py`、`test_linux_sockets.py`、`test_linux_https.py` | 系统调用降级与宿主传输、socket 行为、HTTPS 实时日志与二进制响应、可选的 BearSSL 集成测试 |

将宿主 GCC 加入 PATH 后运行 `python tests/test_spike_cpu.py`。每个用例都在
独立的模拟器进程中运行，无需内核镜像。要对照 BF 上的 Linux 执行结果，
请参阅 [Spike 手册](examples/linux_kernel/docs/SPIKE.zh.md)。
[Spike 基准](tests/bench_spike.py)需要配套镜像、原生版和 BFC，须在
`run_all.py` 之外单独执行。脚本先核对客体进度、串口输出和停止报告，再输出速度。

环境变量：

- `BFVMN_MD5_BF=1`：启用完整的 MD5 BF 执行测试（较慢）。
- `BFVMN_BEARSSL=/path/to/bearssl-0.6`：启用客体 HTTPS 测试，还需要 Python
  `cryptography`。
- `RVASM_TOOLCHAIN`：`test_rvasm.py` 使用的 `riscv-none-elf-gcc` 所在目录。
- `BFR` 为 `test_codegen_s1.py`、`test_indexed_walk.py` 和 `test_dynamic_memory.py`
  指定已有的执行器。三者默认使用 `build/bfr.exe` 并禁用缓存。[代码生成基准](tests/bench_codegen.py)
  单独通过 `--runner` 指定执行器。4 MiB 测量示例见 [FINDINGS.zh.md](FINDINGS.zh.md)。

## 3. 复现

```powershell
# 构建 BF 执行器
python stage0/build.py

# 检查原生操作融合、区域预算、缓存切换和磁带边界回退
cargo test --release --locked --manifest-path stage0/bfr/Cargo.toml

# 运行全部测试
python tests\run_all.py

# 逐层运行
python compiler.py examples\md5.c --keep -o build\md5.bfc
'abc' | python stage2/rv32i_sim.py examples\md5_build\prog.bin `
            --sym examples\md5_build\prog.sym.json --entry _start
'abc' | python stage1/ref_s1.py examples\md5_build\prog.s1
'abc' | .\build\bfr.exe build\md5.bfc

# 端到端运行真实程序
'abc' | python compiler.py examples\md5.c --run
```

`build/` 中放置 `bfr.exe` 和 RISC-V 工具链（`build/tc/x/`）；`.bf`/`.bfc` 产物由
`compiler.py` 按需生成。

## 4. 实现状态

- 四级链路均已实现并可运行：C（GCC）→ RV32I 汇编 → RV32I 平坦镜像 → stage1 →
  标准 BF → `bfr`。
- stage2 编译器实现 RV32I 基础整数子集、RV32M 和 ecall 服务 1–3。不支持的指令
  显式报错，不生成错码。
- stage1 polyfill 实现 [LIMITATIONS.zh.md](LIMITATIONS.zh.md) 中列出的子集；
  参考解释器实现完整规范，用于对拍。
- `bfr` 提供优化解释器、字操作后端、x86-64 JIT、AOT 缓存、热力图和 Linux 系统调用传输，见
  [stage0/bfr/README.zh.md](stage0/bfr/README.zh.md)。
- `compiler.py` 支持压缩 `.bfc` 输出、汇编热力图和 BF 编译解释报告。

## 5. 组件文件

| 组件 | 文件 |
| --- | --- |
| 端到端 CLI | `compiler.py` |
| 报告生成 | `asm_heatmap.py`、`bf_explain.py` |
| stage0 执行器 | `stage0/bfr/`、`stage0/bfc.py`、`stage0/build.py`、`stage0/lzma/` |
| stage1 | `stage1/s1_to_bf.py`、`stage1/ref_s1.py`、`stage1/bfcore.py`、`stage1/bytebf.py`、`stage1/wordops.py`、`stage1/runtimeops.py` |
| stage2 | `stage2/rvasm.py`、`stage2/rv32i_to_s1.py`、`stage2/rv32i_sim.py`、`stage2/linux_syscalls.py` |
| 测试 | `tests/` |
