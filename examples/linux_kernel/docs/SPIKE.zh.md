[English](SPIKE.md)

# Spike 模拟器

[spike_rv32sim.c](../sim/spike_rv32sim.c) 模拟单核 RV32IMA，包含 M/S/U
特权级、按指令推进的定时器、PLIC 和 8250 UART。MMU 内核在 S 态从
`0x80400000` 启动，并通过 SBI 使用定时器。Sv32 支持两级页表、
4 KiB 页与 4 MiB 大页、权限检查以及硬件更新访问位和脏位。模拟器缓存
成功的指令和数据地址转换，写入 `satp` 或执行 `sfence.vma` 时清空缓存。
机器有 16 MiB 内存，指令集为 RV32IMA，未实现网卡、C 压缩指令或硬件浮点。

取指 TLB 有 64 项，数据 TLB 有 16 项。取指、读数据和写数据各自记录最近一次
通过检查的 RAM 页。发生陷入、执行 SYSTEM 指令或刷新 TLB 时，这些记录失效。
每次取指都从 RAM 读取指令，因此改写代码后下一次取指就能看到新值。
未对齐访问和设备读写仍走常规检查。有有效的 LR/SC 保留时，写入还会按物理
地址检查是否与保留范围重叠。

## 控制台和块设备

[构建镜像](../README.zh.md)后，在仓库根目录执行以下命令。

```bash
gcc -O2 -Wall -Wextra -DSPIKE_HOST \
  examples/linux_kernel/sim/spike_rv32sim.c -o /tmp/spike_rv32sim_host

/tmp/spike_rv32sim_host examples/linux_kernel/build/vmlinux.sim.bin \
  examples/linux_kernel/build/virt16m.dtb \
  --disk examples/linux_kernel/build/rootfs.ext2 --no-progress
```

`--input FILE` 在 ash 首次显示提示符后发送脚本内容。省略
`--input` 或传入 `--input -` 时，标准输入连接到 UART。输入由客体终端回显，
宿主会立即显示回显。在 ash 提示符下执行 `poweroff -f` 可结束客体运行并返回
宿主 shell。直接执行 `poweroff` 会向 PID 1 发信号，当前作为 PID 1 的 ash
没有关机处理函数。模拟器将
Windows Backspace 转为客体终端使用的 DEL。`--max-steps N` 可为诊断
设置指令上限。`--progress-steps N` 调整进度输出间隔，`--no-progress`
关闭进度行。

`--disk FILE` 本次运行使用内存中的可写磁盘快照。
`--disk-writeback FILE` 以文件为后端，可持久化客体写入。回写模式下，
virtio flush 请求会同步宿主文件。原生模拟器接受小于 2 GiB 的非空磁盘
镜像，长度须为 512 字节的整数倍。内核按构建时选定的文件系统挂载 `/dev/vda`。
使用 [ext4 配置](../README.zh.md#启用带日志的-ext4-根盘)时，将上述命令中的路径
换成配套的内核、DTB 和 `rootfs.ext4`。

### 用 `--disk-writeback` 保留文件

编译好原生模拟器后，从仓库根目录把 ext2 根盘复制到新目录，再用副本启动。
客体写入会直接保存到 `$disk`。

```bash
build_dir=examples/linux_kernel/build
disk="$(mktemp -d)/rootfs.ext2"
cp "$build_dir/rootfs.ext2" "$disk"

/tmp/spike_rv32sim_host "$build_dir/vmlinux.sim.bin" "$build_dir/virt16m.dtb" \
  --disk-writeback "$disk" --no-progress
```

看到客体的 `#` 提示符后，写入一个文件、同步磁盘并关机。

```sh
printf '%s\n' 'saved' > /root/note
sync
poweroff -f
```

回到宿主终端后，用同一个 `$disk` 再执行一遍模拟器启动命令。在客体运行
`cat /root/note` 会打印 `saved`。写到 `/tmp` 和 `/run` 的文件保存在 tmpfs，
重启后不会保留。

## 在 Brainfuck 上运行同一内核

[编译器](../../../compiler.py)可以把模拟器编译成压缩的 Brainfuck 程序。
按上文构建好原生程序后，在仓库根目录执行以下命令。两次运行共用同一组
模拟器参数。可通过 `BFR` 指定[运行器](../../../stage0/bfr/README.zh.md)。

~~~bash
dir=examples/linux_kernel/build
python compiler.py examples/linux_kernel/sim/spike_rv32sim.c \
  --arch rv32im --linux-syscalls --ram-bytes 4096 -o "$dir/spike-linux.bfc"

set -- "$dir/vmlinux.sim.bin" "$dir/virt16m.dtb" --disk "$dir/rootfs.ext2" \
  --input examples/linux_kernel/scripts/test/poweroff.input \
  --progress-steps 10000 --max-steps 350000
/tmp/spike_rv32sim_host "$@"
"${BFR:-build/bfr}" --linux-syscalls --jit --max-tape 536870912 \
  "$dir/spike-linux.bfc" -- "$@"
~~~

`--` 后的 `--max-steps` 限制客体 RISC-V 指令数，放在 `--` 前则限制
运行器的 Brainfuck 步数。可对照两次运行相同步数下的 `pc`、`priv` 和
`mtime`。达到指令上限时，系统可能还未启动到 ash 读取
[关机脚本](../scripts/test/poweroff.input)的阶段。

客体指令上限非零时，BF 模拟器完整读取 DTB，内核和磁盘则在首次读写时
按 4 KiB 分页加载。运行期间请保持源文件不变。未限制指令数时，启动前会
完整读取镜像。磁盘写入仅保存在内存中。BF 磁盘须为非空镜像，大小不超过
4 MiB 且为 512 字节的整数倍。`--disk-writeback` 仅适用于原生版。

显式传入内核和 DTB 时，只有指定 `--disk` 才会挂载磁盘。省略这两个路径时，
BF 模拟器使用上面的三个默认路径，允许默认根盘缺失。`--input -` 选择标准
输入，`--no-progress` 关闭周期性客体进度输出。

要从启动运行到关机，沿用上面的 `dir` 和编译产物。脚本在 ash 首次显示
提示符后执行 `exec poweroff -f`。

```bash
"${BFR:-build/bfr}" --linux-syscalls --word --stats-json --max-tape 536870912 \
  "$dir/spike-linux.bfc" -- "$dir/vmlinux.sim.bin" "$dir/virt16m.dtb" \
  --disk "$dir/rootfs.ext2" --input examples/linux_kernel/scripts/test/poweroff.input \
  --progress-steps 1000000 --max-steps 0
```

关机时检查 `reason=power down code=00005555 mmio=00100000`。用停止时的
客体指令数除以从 `spike: starting guest` 到 `spike: stopped` 的秒数，
即可得到客体执行速度。启动耗时单独记录。字操作后端的 `steps_per_second`
为 `null`。检查 `"backend":"word"` 和大于零的 `jit_code_bytes`，确认使用了
原生字操作代码。需要对照 BF 步数时可用 `--jit`。

### 验证客体执行速度

在 x86-64 宿主上用 `python stage0/build.py` 构建执行器。沿用前面的原生
程序、BFC 和 ext2 镜像，在仓库根目录运行以下命令。

```bash
python tests/bench_spike.py /tmp/spike_rv32sim_host "$dir/spike-linux.bfc" "$dir" \
  --steps 3000000 --progress 100000
python tests/bench_spike.py /tmp/spike_rv32sim_host "$dir/spike-linux.bfc" "$dir" \
  --repeat 3
```

第一条命令验证按需分页。第二条命令执行三次完整启动和关机。每条命令都先
运行一次原生版作为参照，耗时不计入测量。[脚本](../../../tests/bench_spike.py)
核对进度行、去除回车后的串口字节、停止报告和客体退出状态，每次验证成功后
输出一条 JSON 记录。`--backend jit` 可将默认的 `word` 切换为 JIT。此基准
要求两种后端都能生成原生代码。计时方法见[性能实测](../../../FINDINGS.zh.md)。

## 退出协议

模拟器在收到第一笔匹配的 32 位 syscon 写入后退出。报告包含退出原因、
写入值、目标地址、客体 PC、特权级和定时器值。

| 地址 | 值 | 动作 |
| --- | --- | --- |
| `0x00100000` | `0x5555` | 关机 |
| `0x00100000` | `0x7777` | 重启 |
| `0x00100004` | `0x42465001` | 内核 panic |
| `0x00100004` | `0x42465002` | 显式停止 |

MMU 内核的 `CONFIG_BFVMN_SPIKE_EXIT` 通知器通过内核 MMU 映射 panic
邮箱。Shell 启动测试主动退出 PID 1 来验证这条路径。关机和重启测试使用
各自对应的 syscon 写入。
