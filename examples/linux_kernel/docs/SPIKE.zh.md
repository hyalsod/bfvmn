# 原生 Spike 模拟器

[English](SPIKE.md)

[spike_rv32sim.c](../sim/spike_rv32sim.c) 模拟单核 RV32IMA，包含 M/S/U
特权级、按指令推进的定时器、PLIC 和 8250 UART。MMU 内核在 S 态从
`0x80400000` 启动，并通过 SBI 使用定时器。Sv32 支持两级页表、
4 KiB 页与 4 MiB 大页、权限检查以及硬件更新访问位和脏位。模拟器缓存
成功的指令和数据地址转换，写入 `satp` 或执行 `sfence.vma` 时清空缓存。
机器有 16 MiB 内存，指令集为 RV32IMA，未实现网卡、C 压缩指令或硬件浮点。

## 控制台和块设备

[构建镜像](../README.zh.md)后，在仓库根目录执行以下命令。

```bash
gcc -O2 -Wall -Wextra -DSPIKE_HOST \
  examples/linux_kernel/sim/spike_rv32sim.c -o /tmp/spike_rv32sim_host

/tmp/spike_rv32sim_host examples/linux_kernel/build/phase0/vmlinux.sim.bin \
  examples/linux_kernel/build/phase0/virt16m.dtb \
  --disk examples/linux_kernel/build/phase0/rootfs.ext2 --no-progress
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
phase0=examples/linux_kernel/build/phase0
disk="$(mktemp -d)/rootfs.ext2"
cp "$phase0/rootfs.ext2" "$disk"

/tmp/spike_rv32sim_host "$phase0/vmlinux.sim.bin" "$phase0/virt16m.dtb" \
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
