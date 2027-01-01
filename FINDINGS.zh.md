[English](FINDINGS.md)

# 性能实测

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

### 使用 RSA 证书的 AOT 和 JIT 测量

本组使用 2,077,025 字节的 `build/https_client.bfc` 和配套的 RSA 2048 测试证书链。
客体程序优化后有 2,344,876 条操作。BFC 的 SHA-256 为
`14445e8ac10ab61cbd818948893cf17f397643de61ac498544929fe7202e3a1c`。
上面的 EC 测试使用另一份客体程序。

构建 Windows x86-64 release 运行器，用[本地 TLS 服务器](examples/run_guest_https.py)
执行测试。为每个后端分别新建工作目录并复制 BFC，进入相应目录运行下面的示例。
将 `$repo` 设为仓库的绝对路径，测量 JIT 时把 `--aot` 改为 `--jit`。

```powershell
$repo = 'C:\path\to\bfvmn'
Copy-Item -LiteralPath "$repo\build\https_client.bfc" -Destination guest.bfc
python "$repo\examples\run_guest_https.py" --program guest.bfc --runner "$repo\build\bfr.exe" --aot --no-trace-syscalls --timeout 360 --log guest.log --output response.bin
```

测试脚本将自身和子进程绑定到逻辑 CPU 4，为每份缓存单独设置 `USERPROFILE`，
串行发起请求。首次运行要确认 `cache: miss`。接着交替执行各组的 Python 命令，
每个后端再运行 11 次。每次热运行都要确认命中该组的缓存文件，且 `native_bytes`
大于零。下表的冷启动总耗时取首次运行的 `total`，热缓存各项耗时取 11 次的中位数。
`run` 表示 BFR 执行耗时，端到端耗时还包括 Python 进程、服务器启动与响应校验。

| 后端 | 冷启动总耗时 | 热缓存总耗时 | 热缓存总耗时范围 | 热缓存执行 | 热缓存端到端 |
| --- | ---: | ---: | ---: | ---: | ---: |
| AOT | 10.666 秒 | 10.468 秒 | 9.304–13.587 秒 | 10.412 秒 | 10.706 秒 |
| JIT | 11.574 秒 | 10.039 秒 | 9.447–14.545 秒 | 9.996 秒 | 10.322 秒 |

每次请求都完成 TLS 1.2 握手、校验 localhost 证书链、发送 `GET / HTTP/1.0`，
并收到符合预期的 47 字节响应，客体退出状态为零。每次握手使用新的随机值，
BF 步数介于 1,336,301,183,119,967 和 1,339,658,872,263,928 之间。耗时的相对波动大于步数的相对波动，
两种后端的中位数相差较小时，单凭这组数据难以判断哪一种更快。

| 后端 | 区域数 | 区域内的 IR 位置数 | 含索引的代码字节数 | 磁盘缓存字节数 | 热缓存工作集峰值 |
| --- | ---: | ---: | ---: | ---: | ---: |
| AOT | 1,145 | 2,344,876 | 47,243,640 | 17,701,633 | 154.18 MiB |
| JIT | 866 | 886,700 | 16,777,365 | 9,668,304 | 96.05 MiB |

区域数和体积取自最后一次热运行后的缓存。工作集峰值取各次运行器进程峰值的中位数。
AOT 的区域预算包含 795,910 字节的入口索引。完整缓存还包括优化 IR，使用 LZ4
压缩。[原生后端](stage0/bfr/README.zh.md)可以省去融合操作内部的入口。

独立的插桩构建统计了热缓存请求中每次进入原生代码到返回解释器之间完成的派发数。
AOT 的 25,487,234,191 次派发中有 25,487,230,095 次在原生代码内完成，
JIT 的 25,468,248,535 次派发中有 25,449,763,375 次在原生代码内完成。
这一比例以 IR 派发次数为单位，不能从 `jit_entries` 推算，也不能换算为 CPU 时间占比。

### 禁用缓存的 Mandelbrot 测量

用[独立基准脚本](tests/bench_bfr.py)测量 11,664 字节的 `mandelbrot.bf`，
文件的 SHA-256 为
`589de33f0858b799a091bc8957b889394b48a3d916cc66303d170373a5684aa7`。

```powershell
python tests/bench_bfr.py path/to/mandelbrot.bf --runner build/bfr.exe --repeat 11
```

解释器和两个原生后端的 6,240 字节输出、10,521,107,970 步 BF 指令、最终磁带和
访问范围 `0..307` 均一致。每个计时样本启动一个新进程。按执行耗时、BFR 内部
总耗时、整进程耗时的顺序，AOT 的中位数分别为 76.77、78.16 和 94.79 毫秒，
JIT 分别为 78.46、79.13 和 95.59 毫秒。

## 3. 表示与代码体积

四条字节通道让 `w_add_const` 可以直接使用 BF 字节运算。从槽 0 开始，`a1#1`
生成 442 条 BF 指令，`a1#4` 生成 515 条，`a1#0x12345678` 生成 1,563 条。

单条指令的展开规模取决于操作和单元间距离。第 2 节的 98,904 字节 HTTPS 镜像平均每个 stage1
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
当前编译器的结果用 `c5e362c` 的 Windows x86-64 release 执行器核对。复现时将
`--runner` 指向该执行器的副本。

```powershell
python tests/bench_codegen.py --large-mib 4 --repeat 3 --runner build/bfr-v10.exe
```

六个程序在三条执行路径上的结果全部一致。下表列出两个大区间样例的解码后
指令数和压缩文件大小，基线编译器取自 `dd721b6`。

| 区间 | 基线 BF 指令数 | 当前 BF 指令数 | 基线 BFC 字节数 | 当前 BFC 字节数 |
| --- | ---: | ---: | ---: | ---: |
| 4 MiB BSS | 782,963,040 | 7,496,748 | 123,883 | 11,982 |
| 4 MiB RAM | 8,336,484,344 | 5,458,225 | 1,189,579 | 9,773 |

预热一次后测量三次，取中位数。BSS 的 stage2 生成和 stage1 翻译分别耗时
1.691 和 26.799 毫秒，RAM 分别为 1.314 和 22.667 毫秒。单独测量从 stage1
直接生成 BFC 的耗时，BSS 和 RAM 分别为 65.991 和 50.176 毫秒，已包含翻译、
压缩和写文件。稀疏分配减少了生成的代码量，执行时磁带仍需覆盖最后一个字。

### 固定 JIT 的 HTTPS 测量

同一种证书下，各编译器使用同一份已链接的 [HTTPS 客户端](examples/linux_https.c)
镜像。RSA 和 EC 的 RV32 镜像分别为 99,568 和 99,168 字节，RAM 均为 8 KiB。
下表的 RSA 编译耗时为在逻辑 CPU 0、2、8 上交替编译六次的中位数，计时从
stage2 生成开始，到压缩并写出 BFC 为止，不含 C 编译和链接。

| 编译器 | RSA 编译耗时 | RSA BF 指令数 | RSA BFC 字节数 | EC BF 指令数 | EC BFC 字节数 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `dd721b6` | 6.926 秒 | 1,342,161,949 | 2,077,025 | 1,341,965,791 | 2,075,942 |
| `38c5d6c` | 3.739 秒 | 441,540,428 | 1,929,886 | 441,543,136 | 1,928,991 |
| 当前编译器 | 3.560 秒 | 421,410,158 | 1,894,469 | 421,258,499 | 1,893,562 |

在另一组测量中，限制编译进程只使用逻辑 CPU 12、13，三组中位数分别为
10.998、6.069 和 6.268 秒。两组测量中，当前编译器相对 `dd721b6` 的耗时都
明显下降。与 `38c5d6c` 的差距较小，两次测量的快慢顺序不同。

执行器固定使用 `c5e362c` 的 Windows x86-64 release 构建，参数为
`--linux-syscalls --stats-json --jit`。每个 BFC 使用独立的原生缓存，先冷运行
一次，再交替运行四个构建，覆盖正反两种顺序。RSA 绑定逻辑 CPU 4，EC 绑定
逻辑 CPU 6。两组运行有时间重叠，其他测试在不同的 CPU 上运行。每次都核对了
TLS 1.2 证书链、GET 请求、完整的 47 字节响应和客体退出码零。

下表列出客体执行耗时 `run_seconds` 的中位数。每个构建分别取 RSA 六次和
EC 十二次缓存命中，部分命中仍需补编少量区域。四字节对照组仅将当前编译器的
[Linux 分派](stage2/linux_syscalls.py)中两处相等比较的结果按四个字节判零。
比较结果只可能为零或一，因此当前编译器只检查低字节。

| 编译器 | RSA 执行耗时 | EC 执行耗时 | EC 分派次数（十亿次） |
| --- | ---: | ---: | ---: |
| `dd721b6` | 12.992 秒 | 12.849 秒 | 21.885 |
| `38c5d6c` | 13.686 秒 | 13.664 秒 | 21.789 |
| 当前编译器，四字节判断 | 10.249 秒 | 12.428 秒 | 21.993 |
| 当前编译器 | 9.597 秒 | 12.266 秒 | 21.556 |

本组测量中，相对 `dd721b6`，RSA 和 EC 的执行耗时中位数分别下降 26.1% 和
4.5%。与四字节判断相比，单字节判断使 EC 的分派次数减少 1.98%，
执行耗时中位数下降 1.3%。十二轮 EC 对照中，单字节判断有十轮更快。
两组单次耗时范围有重叠，收益幅度会有波动。

检查 RSA 原生缓存发现，前向 WALK 循环中使用寄存器传递控制字节的比例在
`dd721b6`、`38c5d6c` 和当前编译器上分别为 75/75、0/92 和 83/83。
[间接访存序列](LOWERING.zh.md)将控制字节搬运放在最后，固定版本的 JIT
可以直接识别。[当前执行器](stage0/bfr/README.zh.md)能识别更多循环布局。
上述计时均使用固定版本的执行器。

## 5. 在 bfr 上用 Spike 运行 Linux

[基准脚本](tests/bench_spike.py)在 Windows x86-64 上测量同一份 RV32IM 模拟器
BFC。宿主为 Intel Core i5-12500H，使用 release 构建的 `bfr`、xPack RISC-V
GCC 15.2.0 和 [Linux 示例](examples/linux_kernel/README.zh.md)的 ext2 配套镜像。
BFC 大小为 1,220,656 字节。内核、DTB 和根盘的 SHA-256 前缀依次为
`93c93dfee0bc`、`2e4ca519a732` 和 `1981015e22f0`。

准备好镜像和宿主 GCC 后，在仓库根目录执行以下命令。第一次 JIT 运行建立
缓存，字操作后端每次都重新解析和匹配程序。

```powershell
$dir = "examples/linux_kernel/build"
$out = "build/spike-word-check"
New-Item -ItemType Directory -Force $out | Out-Null
python stage0/build.py
gcc -O2 -Wall -Wextra -DSPIKE_HOST examples/linux_kernel/sim/spike_rv32sim.c -o "$out/host.exe"
python compiler.py examples/linux_kernel/sim/spike_rv32sim.c --arch rv32im --linux-syscalls --ram-bytes 4096 -o "$out/spike-linux.bfc"
python tests/bench_spike.py "$out/host.exe" "$out/spike-linux.bfc" $dir --backend jit --steps 3000000 --progress 100000
python tests/bench_spike.py "$out/host.exe" "$out/spike-linux.bfc" $dir --backend jit --steps 3000000 --progress 100000
python tests/bench_spike.py "$out/host.exe" "$out/spike-linux.bfc" $dir --steps 3000000 --progress 100000 --repeat 3
python tests/bench_spike.py "$out/host.exe" "$out/spike-linux.bfc" $dir --repeat 3
```

`guest_ips` 用客体指令数除以开始和停止报告之间的秒数。启动耗时包含创建进程、
加载和翻译，总耗时计至进程退出。原生参照运行不计入这三段时间。字操作后端
各列取三次运行的中位数，热缓存 JIT 记录一次。同期还有其他测试运行，数值
会随宿主负载变化。

| 后端与停止条件 | 客体指令数 | 启动（秒） | 客体（秒） | 总耗时（秒） | 客体指令/秒 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 热缓存 JIT，限步 | 3,000,000 | 0.175 | 38.646 | 38.842 | 77,628 |
| 字操作，限步 | 3,000,000 | 5.634 | 1.898 | 7.537 | 1,580,331 |
| 字操作，关机 | 52,126,798 | 6.353 | 26.120 | 32.479 | 1,995,656 |

限步时按需读取页面，两个后端的 30 个进度点和 2,146 字节串口输出都与原生版
一致。完整运行预先加载镜像，52 个进度点和 3,541 字节串口输出全部一致，停止
报告为 `reason=power down code=00005555 mmio=00100000`。每个进度点核对指令数、
PC、特权级和定时器。串口输出在去除回车后逐字节比较。三次完整运行的速度范围为
每秒 1,598,559 至 2,073,423 条客体指令。镜像内容会影响指令数和输出。
