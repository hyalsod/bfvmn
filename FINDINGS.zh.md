# 性能实测

[English](FINDINGS.md)

本文记录当前构建的实测数据，并说明这些数字的含义。除特别说明外，数据均由本仓库
构建的 `build/bfr.exe` 在默认优化解释器和折叠模式下测得。

## 1. MD5（`build/md5.bfc`，输入 `abc`）

用 xPack RISC-V GCC 15.2.0 在 Linux 系统调用模式下构建 [MD5 示例](examples/md5.c)。
以下命令向程序传入三个字节。去掉 `--no-cache` 后运行一次生成 IR 缓存，再重复运行
即可测量缓存命中时的耗时。

```powershell
python compiler.py examples/md5.c --linux-syscalls -o build/md5.bfc
python -c "import subprocess; subprocess.run(['build/bfr.exe', '--linux-syscalls', '--no-cache', '--quiet', '--stats-json', 'build/md5.bfc'], input=b'abc', check=True)"
```

下表时间为 Windows x86-64 上 release 构建在每种配置下运行七次的中位数。有缓存的
一组从缓存生成后开始计时。总耗时取 `bfr` 报告的 `wall_seconds`，不含 C 程序构建时间。

| 指标 | 数值 |
| --- | --- |
| `.bfc` 文件大小 | 70,566 字节 |
| 解码后的 BF 指令数 | 35,794,739 |
| 解析折叠后的操作数 | 390,357 |
| 优化后的操作数 | 64,436 |
| 运行时派发操作数 | 1,744,061 |
| BF 步数 | 5,735,249,213 |
| 输出 | `900150983cd24fb0d6963f7d28e17f72`（含换行共 33 字节） |
| 无缓存执行耗时 | 0.0079 秒 |
| 无缓存总耗时 | 0.0394 秒（解析 0.0252 秒，优化 0.0050 秒） |
| 有缓存总耗时 | 0.0094 秒（缓存加载 0.0009 秒） |
| 仅含 IR 的 `.bfr_cache` 大小 | 200,733 字节 |

折叠会合并重复指令。循环可多次执行，所以实际派发次数由输入决定。保留折叠并
使用 `--no-opt` 时，解释器派发了 100,503,744 次操作。启用优化后，每次派发平均
完成约 3,288 步 BF 指令。仅折叠的解释器、优化解释器、JIT 和 AOT 的摘要和步数
都相同。

将 `input=b'abc'` 换成 `input=b'abc'*1536`，并在参数列表中加上 `'--jit'`，
即可测量较长的运行。在 `--no-cache` 下运行三次，`run_seconds` 的中位数为
0.134 秒，其中包含编译 117 个热点区域的时间。

## 2. 本地 HTTPS 客户端

测试环境为 Windows x86-64 release 构建、BearSSL 0.6 和 EC 测试证书。第一条命令
从 C 构建客户端并启动本地服务器。`--rebuild` 会重新编译客体，冷启动以 BFR 日志
出现 `cache: miss` 为准。去掉 `--rebuild` 后重复执行，检查 `cache: hit` 和非零的
`native_bytes`，确认复用了原生缓存。第二条命令测量启动开销。

```powershell
python examples/run_https.py local --cert-type ec --jit --no-trace-syscalls --rebuild
build/bfr.exe --linux-syscalls --no-cache --max-steps 1 --quiet --stats-json build/https-debug.bfc
```

本次构建把 98,904 字节的 RV32 镜像翻译为 1,837,572 个 stage1 字符，展开成
549,087,103 条 BF 指令。BFC 为 1,900,792 字节，折叠后有 13,589,399 条操作，
优化后有 2,308,839 条。内嵌根证书和连接参数会影响具体大小。五次禁用缓存启动的
解析和预优化耗时中位数分别为 0.445 秒和 0.149 秒。步数限制会选择解释器，
停止原因为 `max_steps`。

| 本地服务器与 JIT 客户端 | BFR 执行 | 完整命令 |
| --- | ---: | ---: |
| 从 C 重建，冷缓存，单次 | 16.726 秒 | 34.762 秒 |
| 复用 BFC 与原生缓存，三次中位数 | 14.631 秒 | 15.112 秒 |

完整命令计入按需构建、服务器启动、TLS 和响应校验。BFR 执行耗时取日志的 `run` 字段。
四次均验证了 localhost 证书链，返回相同的 47 字节，包含 `HTTP/1.0 200 OK` 和正文
`BF TLS ok`。热缓存执行耗时为 13.210 至 14.823 秒。每次握手使用新的随机值。

### 使用 RSA 证书的 JIT 热缓存测量

这组测量使用另一份大小为 2,077,025 字节的 `build/https_client.bfc` 和配套的本地
RSA 2048 证书链。构建 Windows x86-64 执行器后，用预编译的客体程序和配套的测试
证书运行[本地服务器](examples/run_guest_https.py)。

```powershell
cargo build --release --locked --manifest-path stage0/bfr/Cargo.toml
python examples/run_guest_https.py --program build/https_client.bfc --runner stage0/bfr/target/release/bfr.exe --jit --no-trace-syscalls
```

服务器和执行器均绑定到逻辑 CPU 4。每组使用同一份 BFC 的独立副本并隔离缓存。
先运行一次生成缓存，再连续运行三次，从启动 Python 进程到脚本退出计时。
检查日志中的 `native_bytes` 和已加载的原生区域数 `cached regions` 均大于零。
下表按运行顺序列出三次壁钟时间，最后一列为 BFR 日志中 `run` 字段的中位数。

| 组别 | 第一次 | 第二次 | 第三次 | BFR 执行时间中位数 |
| --- | ---: | ---: | ---: | ---: |
| 1 | 11.659 秒 | 12.409 秒 | 12.397 秒 | 12.078 秒 |
| 2 | 12.704 秒 | 13.391 秒 | 13.378 秒 | 13.005 秒 |

六次运行均完成 TLS 1.2 握手和 localhost 证书链校验，返回与预期逐字节一致的
47 字节响应，退出码均为零。第二组第一次热运行补编了一个区域。加载缓存耗时
0.025 至 0.039 秒。最短的 BFR 执行时间为 11.423 秒，已超过端到端 10 秒的目标。

## 3. 表示与代码体积

四条字节通道让 `w_add_const` 可以直接使用 BF 字节运算。从槽 0 开始，`a1#1`
生成 442 条 BF 指令，`a1#4` 生成 515 条，`a1#0x12345678` 生成 1,563 条。

单条指令的展开规模取决于操作和单元间距离。使用 EC 证书的 HTTPS 构建平均每个 stage1
源码字符对应约 299 条 BF 指令。折叠可以把连续的指针移动合并成一次操作。
布局与成本模型见 [REPRESENTATION.zh.md](REPRESENTATION.zh.md) 和
[LOWERING.zh.md](LOWERING.zh.md)。

编译器把 BF 流式送入单个 LZMA1 压缩线程（preset 3，1 MiB 字典）。编译器按序
跟踪最多八个待完成的分块，压缩线程处理前面的输出时，翻译可以继续进行。
[BFC 测试](tests/test_bfc.py) 会比较原始程序和压缩程序的执行统计与输出。

## 4. 固定执行器下的代码生成测量

[基准脚本](tests/bench_codegen.py) 汇编四个小程序，另有两个程序分别读写 4 MiB
区间的最后一个字。指定 `--runner` 时，脚本在 stage1 解释器和禁用缓存的 BF
执行器中运行程序，逐一核对输出和全部 32 个寄存器是否与 RV32 模拟器一致。
两组编译器共用 `dd721b6` 的 Windows x86-64 release 执行器。复现时将
`--runner` 指向该执行器的副本。

```powershell
python tests/bench_codegen.py --large-mib 4 --repeat 3 --runner build/codegen-dd721b6/bfr.exe
```

六个程序在三条执行路径上的结果全部一致。下表列出两个大区间样例的解码后
指令数和压缩文件大小，基线编译器取自 `dd721b6`。

| 区间 | 基线 BF 指令数 | 当前 BF 指令数 | 基线 BFC 字节数 | 当前 BFC 字节数 |
| --- | ---: | ---: | ---: | ---: |
| 4 MiB BSS | 782,963,040 | 7,011,240 | 123,883 | 12,341 |
| 4 MiB RAM | 8,336,484,344 | 5,361,685 | 1,189,579 | 10,385 |

预热一次后测量三次，取中位数。BSS 的 stage2 生成和 stage1 翻译分别耗时
0.980 和 12.943 毫秒，RAM 分别为 0.740 和 11.158 毫秒。单独测量从 stage1
直接生成 BFC 的耗时，BSS 和 RAM 分别为 36.565 和 28.660 毫秒，已包含翻译、
压缩和写文件。稀疏分配减少了生成的代码量，执行时磁带仍需覆盖最后一个字。

### 使用同一份 RV32 镜像的 HTTPS 测量

两组编译器使用同一份 99,168 字节的 [HTTPS 客户端](examples/linux_https.c)镜像、
8 KiB RAM 和使用 EC 证书的本地回环服务器。基线生成 1,341,965,791 条 BF 指令，
BFC 为 2,075,942 字节。当前编译器生成 441,543,136 条指令，BFC 为 1,928,991 字节。

每组在逻辑 CPU 6 上交替运行两份程序，两种先后顺序都覆盖，执行参数为
`--linux-syscalls --stats-json --jit`。表中各项为八次缓存命中的中位数。
每次都核对完整的 GET 请求、47 字节响应和客体退出码零。

| 组别 | 基线 `run_seconds` | 当前 `run_seconds` | 基线进程 CPU 时间（秒） | 当前进程 CPU 时间（秒） |
| --- | ---: | ---: | ---: | ---: |
| 1 | 16.061 | 16.020 | 15.000 | 15.125 |
| 2 | 14.887 | 15.066 | 14.438 | 14.672 |

两组执行时间中位数的变化方向相反。第二组基线耗时为 14.557 至 15.899 秒，
当前编译器生成的程序耗时为 14.349 至 16.416 秒。这些样本确认了体积下降，
仍无法排除运行时间小幅增加的可能。
