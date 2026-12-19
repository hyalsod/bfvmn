# 项目状态

## 结论

端到端链路已跑通，并经三条独立路径交叉验证：
C 源码 → 真实 GCC → RV32I → stage1 → 标准 Brainfuck → 在 BF 解释器上正确执行。

```
tests/run_all.py       232 项通过（+1 项 MD5-BF 需 BFVMN_MD5_BF=1）
compiler.py            端到端 CLI，产出可运行 .bf
```

## 一、已验证的端到端用例

`tests/test_e2e.py` 覆盖 8 个用例，每个跑两条路（stage1 参考解释器 + BF 真实执行），
共 16 项：

| C 程序 | 期望 |
| --- | --- |
| 算术 + 位运算组合式 | 60 |
| 单层 for 循环 `Σi, i<10` | 45 |
| 比较 / 条件（含三目） | 13 |
| 双层嵌套 for | 12 |
| 函数调用 `add3(1,2,3)*2` | 12 |
| `mul_(6,7)`（rv32im） | 42 |
| 递归 `fib(10)` | 55 |
| ecall 字节输出 | `Hi!\n` |

另有独立用例：

| 项 | 内容 | 文件 |
| --- | --- | --- |
| 数组 + 栈帧 + 子字访存 | `int buf[4]` 读写 | `test_array.py` |
| 真实程序 | MD5 流式哈希（空行 / `abc` / UTF-8 / 多块） | `test_md5.py` |
| 翻译正确性 | BF 与参考解释器逐 cell 比对 | `test_translation.py` |

## 二、对照原始目标

| 目标 | 状态 | 证据 |
| --- | --- | --- |
| stage0 = 标准 BF | ✅ | `stage0/bf_run.c`（折叠优化，步数与 `--no-fold` 逐位一致） |
| stage1 = 三磁带 32 位 BF + 4×8bit 字节通道 | ✅ | `stage1/SPEC.md`；通道是内部表示 |
| 中间 stage | ✅ | `stage2/`（RV32I 汇编 + 编译到 stage1） |
| 倒数第二层 RV32I + M | ✅ | 含 load/store、分支、跳转、全部 M 指令、ecall |
| 前端 = 真 GCC (rv32i) | ✅ | riscv-none-elf-gcc 15.2.0 |
| 每层可在下一层运行 | ✅ | 三份翻译器 + 差分测试 |
| 性能作为一等约束 | ✅ | 见 `FINDINGS.md` |
| 端到端 CLI 产出可运行 .bf | ✅ | `compiler.py`（`--run` 直接执行） |
| 设计文档 + 可行性论证 | ✅ | DESIGN / REPRESENTATION / LOWERING / LIMITATIONS |
| 测试套件 | ✅ | 239 项；启用可选的 MD5 Brainfuck 测试时共 240 项 |

## 三、已知边界

栈和工作区默认 256 字节，可通过 `--ram-bytes` 配置。镜像中的可写数据和 BSS
按链接地址映射。动态访问支持跨字读写；未映射字节读零、写入忽略，静态非法访问
会报错。运行时没有越界异常。

示例输入以 CR、LF、NUL 或 EOF 结束，终止符不参与哈希。精简 `printf` 支持
`%s`、`%c`、`%%`，不含完整 libc 的数值格式化与宽度控制。

RV32M 的八条乘除指令已实现，并有跨层对拍测试。
stage1 polyfill 尚未实现 `g/h/i/n`、`M`、`p/P`（均显式报错）。

详见 [LIMITATIONS.md](LIMITATIONS.md)。

## 四、代码规模

| 组件 | 文件 | 行数 |
| --- | --- | --- |
| stage0 BF 解释器 | `stage0/bf_run.c` | 3455 |
| RV32I 汇编器 + 链接器 | `stage2/rvasm.py` | 2863 |
| RV32I → stage1 编译器 | `stage2/rv32i_to_s1.py` | 1323 |
| RV32I 参考模拟器 | `stage2/rv32i_sim.py` | 326 |
| stage1 → stage0 polyfill | `stage1/s1_to_bf.py` | 665 |
| stage1 参考解释器 | `stage1/ref_s1.py` | 372 |
| 字节通道 + 字运算宏库 | `stage1/bytebf.py` `wordops.py` `runtimeops.py` | 999 |
| BF 缓冲 / 磁头追踪 | `stage1/bfcore.py` | 146 |
| 端到端 CLI | `compiler.py` | 248 |
| 测试 | `tests/` | 2590 |

## 五、如何复现

```powershell
# 1) 构建 BF 解释器（只需一次）
gcc -std=c99 -O3 -o build\bf_run.exe stage0\bf_run.c

# 2) 全量测试（232 项，含 rvasm 38 项）
python tests\run_all.py

# 3) 端到端跑真实程序
python compiler.py examples\md5.c --run -o build\md5.bf
'abc' | python compiler.py examples\md5.c --run
```

`build/` 下已备好 `bf_run.exe`；`.bf`/`.bfc` 产物用上面的命令按需生成。
RISC-V 工具链在 `build/tc/x/`。
