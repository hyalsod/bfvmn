# Tapelet Linux on the RV32 Spike simulator

[简体中文](README.zh.md)

The native [Spike simulator](sim/spike_rv32sim.c) runs Linux 6.12 with a
single RV32IMA hart and 16 MiB of RAM. Linux runs in supervisor mode with
Sv32 address translation. The guest mounts a writable ext2 or ext4 root disk over
virtio-mmio and runs a soft-float RV32 BusyBox ELF. The shell can start
separate processes, run pipelines, and execute other compatible guest ELF
programs.

The kernel mounts devtmpfs on `/dev`. `/sbin/init` mounts procfs at `/proc`,
sysfs at `/sys`, devpts at `/dev/pts`, and tmpfs at `/tmp`, `/run` and
`/dev/shm` before starting interactive ash on the serial console.

## Build the images

Use a Linux or WSL shell with a host C compiler and build tools, the
`riscv64-linux-gnu-` cross tools, `dtc` and e2fsprogs. The scripts expect a
Linux 6.12 source tree, musl 1.2.5 source tree, `riscv32-linux-musl-cross`
toolchain, and `busybox-1.36.1.tar.bz2` under `WORK` (default `/root/linux_kernel`).
The kernel builds also need the Linux build dependencies, including make,
bc, bison, flex, and the libelf and OpenSSL development packages.

```bash
bash examples/linux_kernel/scripts/build/build_musl_soft.sh
bash examples/linux_kernel/scripts/build/build_busybox_mmu.sh
bash examples/linux_kernel/scripts/build/make_rootfs.sh
bash examples/linux_kernel/scripts/build/build_sim_kernel.sh
```

The outputs are `vmlinux.sim.bin`, `virt16m.dtb`, and `rootfs.ext2` under
`examples/linux_kernel/build/`. To use a different directory, set `BUILD_DIR`
to the same path for the kernel builder, root disk builder and tests. The
root disk defaults to 4 MiB. Set `ROOTFS_MIB` on `make_rootfs.sh` to make
room for additional programs and data.

### Tapelet Linux release

The distribution version (`1.0.0`) is independent of the Linux kernel version.
Set `TAPELET_VERSION` in [tapelet_release.sh](scripts/build/tapelet_release.sh)
to change it. Build the root disk and kernel from the same bfvmn commit so
their suffixes match. Each suffix starts with `-g` followed by the first
eight characters of the commit hash. If Git cannot resolve the project's
`HEAD`, both omit this suffix. The initramfs and root disk use the same
`/etc/os-release` fields.

A nonempty `LOCALVERSION` replaces only the kernel's Git suffix. For a
custom build, pass the same value to the kernel builder and
[fastfetch test](scripts/test/test_spike_fastfetch.sh) so the test can
check the expected suffix.

For example, a guest built from commit `38c5d6ca` reports the following
values. Fastfetch displays them in its OS and Kernel lines, respectively.

```console
# grep '^PRETTY_NAME=' /etc/os-release
PRETTY_NAME="Tapelet Linux 1.0.0-g38c5d6ca"
# uname -r
6.12.0-tapelet-1.0.0-g38c5d6ca
```

### Journaled ext4 root disk

The default uses a 4 MiB ext2 image and a smaller kernel. At equal image sizes,
ext2 leaves more space for programs because it has no journal. For ext4 with
its journal enabled, set
`ROOTFS_TYPE=ext4` for the kernel builder, root disk builder and tests. The ext4
image defaults to 8 MiB. The example below uses `build/ext4/` to keep the
ext4 kernel, DTB and root disk together and preserve the ext2 images.

~~~bash
export ROOTFS_TYPE=ext4
export BUILD_DIR="$PWD/examples/linux_kernel/build/ext4"
bash examples/linux_kernel/scripts/build/build_sim_kernel.sh
bash examples/linux_kernel/scripts/build/make_rootfs.sh
bash examples/linux_kernel/scripts/test/test_spike_storage.sh
~~~

The native simulator keeps the disk outside guest RAM. The freestanding disk
buffer holds at most 4 MiB. The 8 MiB ext4 configuration is tested with the native
simulator.

## Run fastfetch

Build the upstream fastfetch for RV32IMA with the soft-float ABI. The build
uses CMake 3.21 or later, a cross GCC with C23 support, curl for the source
download, and RV32IMA soft-float `libgcc` from `gcc-riscv64-unknown-elf`.
Run `build_musl_soft.sh` first. The binary is saved to `$WORK/fastfetch.riscv32`.

~~~bash
bash examples/linux_kernel/scripts/build/build_fastfetch.sh
bash examples/linux_kernel/scripts/build/make_rootfs.sh
bash examples/linux_kernel/scripts/test/test_spike_fastfetch.sh
~~~

The root image builder includes fastfetch when the binary is available. Set
`FASTFETCH` on `make_rootfs.sh` to package an ELF from another path. To run
fastfetch by hand, boot the image using the [simulator manual](docs/SPIKE.md)
and enter `fastfetch` at the guest shell.

The build applies a [compatibility patch](scripts/build/fastfetch-statvfs.patch)
that reads the actual read-only mount flag from `statvfs`.

## Run and verify

```bash
bash examples/linux_kernel/scripts/test/test_spike.sh
bash examples/linux_kernel/scripts/test/test_spike_storage.sh
bash examples/linux_kernel/scripts/test/test_spike_poweroff.sh
bash examples/linux_kernel/scripts/test/test_spike_reboot.sh
```

The smoke test checks boot, filesystem mounts, a pipeline, and temporary
file I/O. The storage test runs an independent RV32 ELF to check `mmap`,
copy-on-write after cloning, and `mprotect`. It writes through a temporary
copy of the root disk, reboots, and checks the data on the next boot. It
also checks that temporary files disappear and that snapshot writes leave
the backing image intact. These tests run the native simulator.

See the [simulator manual](docs/SPIKE.md) for interactive runs, disk options,
and the exit protocol. The [MMU kernel configuration](configs/sim-mmu-rv32.config)
and [device tree](configs/virt16m.dts) define the guest machine. The
[Linux plan](docs/PLAN.md) and [reports](docs/reports) describe the machine
model, native milestones and Brainfuck work.
