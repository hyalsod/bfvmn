# 在 RV32 Spike 模拟器上运行 Tapelet Linux

[English](README.md)

原生 [Spike 模拟器](sim/spike_rv32sim.c) 使用单核 RV32IMA 和 16 MiB
内存运行 Linux 6.12。内核在 S 态运行，通过 Sv32 做地址转换。客体通过
virtio-mmio 挂载可写的 ext2 或 ext4 根盘，并运行 RV32 软浮点 BusyBox ELF。
Shell 可以启动独立进程、运行管道，以及执行兼容的客体 ELF 程序。

内核把 devtmpfs 挂载到 `/dev`。`/sbin/init` 将 procfs、sysfs 和 devpts
分别挂载到 `/proc`、`/sys` 和 `/dev/pts`，再将 tmpfs 挂载到 `/tmp`、
`/run` 和 `/dev/shm`，随后在串口启动交互式 ash。

## 构建镜像

在 Linux 或 WSL 中准备宿主 C 编译器、构建工具、`riscv64-linux-gnu-`
交叉工具链、`dtc` 和 e2fsprogs。脚本从 `WORK` 查找 Linux 6.12 和
musl 1.2.5 源码树、`riscv32-linux-musl-cross` 工具链以及
`busybox-1.36.1.tar.bz2`，默认目录是 `/root/linux_kernel`。编译内核还需要
make、bc、bison、flex、libelf 和 OpenSSL 开发包等依赖。

```bash
bash examples/linux_kernel/scripts/build/build_musl_soft.sh
bash examples/linux_kernel/scripts/build/build_busybox_mmu.sh
bash examples/linux_kernel/scripts/build/make_rootfs.sh
bash examples/linux_kernel/scripts/build/build_sim_kernel.sh
```

`vmlinux.sim.bin`、`virt16m.dtb` 和 `rootfs.ext2` 默认生成在
`examples/linux_kernel/build/`。要更改输出目录，请将内核构建、根盘构建和
测试脚本的 `BUILD_DIR` 设为同一路径。根盘默认 4 MiB，可通过 `make_rootfs.sh`
的 `ROOTFS_MIB` 给额外程序和数据留出空间。

### Tapelet Linux 版本号

Tapelet Linux 的版本号 `1.0.0` 独立于 Linux 内核版本号，可在
[tapelet_release.sh](scripts/build/tapelet_release.sh) 中修改 `TAPELET_VERSION`。
根盘和内核的版本号都以 `-g` 加提交哈希的前 8 位作为后缀。使用 bfvmn 的同一次
提交构建根盘和内核可使后缀一致。如果 Git 无法解析项目的 `HEAD`，二者都会省略该后缀。
initramfs 和根盘使用相同的 `/etc/os-release` 字段。

非空的 `LOCALVERSION` 只替换内核版本的 Git 后缀，不影响根盘。自定义后缀时，
请给内核构建脚本和 [fastfetch 测试](scripts/test/test_spike_fastfetch.sh)
传入相同的 `LOCALVERSION` 值，便于测试核对后缀。

以提交 `38c5d6ca` 为例，在客体中运行以下命令即可查看 fastfetch 的 OS 和
Kernel 行所用的系统名称和内核版本号。

```console
# grep '^PRETTY_NAME=' /etc/os-release
PRETTY_NAME="Tapelet Linux 1.0.0-g38c5d6ca"
# uname -r
6.12.0-tapelet-1.0.0-g38c5d6ca
```

### 启用带日志的 ext4 根盘

默认配置使用 4 MiB 的 ext2 镜像和体积更小的内核。镜像容量相同时，ext2 没有日志，
因此能为应用留出更多空间。
需要 ext4 日志时，给内核构建、根盘构建和测试脚本设置 `ROOTFS_TYPE=ext4`。
ext4 镜像默认 8 MiB。下面的示例将配套的内核、DTB 和根盘放到 `build/ext4/`，
以保留 ext2 镜像。

~~~bash
export ROOTFS_TYPE=ext4
export BUILD_DIR="$PWD/examples/linux_kernel/build/ext4"
bash examples/linux_kernel/scripts/build/build_sim_kernel.sh
bash examples/linux_kernel/scripts/build/make_rootfs.sh
bash examples/linux_kernel/scripts/test/test_spike_storage.sh
~~~

原生模拟器在客体 RAM 之外保存磁盘数据。独立运行构建中的磁盘缓冲区最多容纳
4 MiB。8 MiB ext4 配置使用原生模拟器测试。

## 运行 fastfetch

将上游 fastfetch 构建为使用软浮点 ABI 的 RV32IMA ELF。构建需要 CMake
3.21 或更新版本、支持 C23 的交叉 GCC、用于下载源码的 curl，以及
`gcc-riscv64-unknown-elf` 提供的 RV32IMA 软浮点 `libgcc`。先执行
`build_musl_soft.sh`，fastfetch 的默认输出是 `$WORK/fastfetch.riscv32`。

~~~bash
bash examples/linux_kernel/scripts/build/build_fastfetch.sh
bash examples/linux_kernel/scripts/build/make_rootfs.sh
bash examples/linux_kernel/scripts/test/test_spike_fastfetch.sh
~~~

检测到二进制文件时，根盘构建脚本会将 fastfetch 装入镜像。可通过设置
`make_rootfs.sh` 的 `FASTFETCH` 指定其他位置的 ELF。要手动运行，按
[模拟器手册](docs/SPIKE.zh.md)启动镜像，然后在客体 shell 输入 `fastfetch`。

构建时应用[兼容性补丁](scripts/build/fastfetch-statvfs.patch)，通过 `statvfs`
读取实际的只读挂载标志。

## 运行与验证

```bash
bash examples/linux_kernel/scripts/test/test_spike.sh
bash examples/linux_kernel/scripts/test/test_spike_storage.sh
bash examples/linux_kernel/scripts/test/test_spike_poweroff.sh
bash examples/linux_kernel/scripts/test/test_spike_reboot.sh
```

启动测试检查文件系统挂载、管道和临时文件读写。存储测试运行独立的
RV32 ELF，检查 `mmap`、子进程写时复制和 `mprotect`。测试把数据写入
根盘的临时副本，再启动一次检查数据是否保留，同时确认临时文件消失，
且快照模式下的写入没有改变宿主镜像。这些测试均运行原生模拟器。

交互运行、磁盘选项和退出协议见[模拟器手册](docs/SPIKE.zh.md)。
[MMU 内核配置](configs/sim-mmu-rv32.config)和[设备树](configs/virt16m.dts)
定义客体机器。[Linux 运行方案](docs/PLAN.zh.md)和[报告](docs/reports)
说明机器模型、原生验证和 Brainfuck 路线。
