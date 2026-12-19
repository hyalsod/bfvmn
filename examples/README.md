# 示例程序

在项目根目录运行以下 PowerShell 命令。示例使用 `vm_stdio.h` 的字节输入输出；
编译器需要项目的 RISC-V GCC 工具链。

## 可写全局变量

`memory_globals.c` 用初始化数组保存库存，用零初始化数组记录销量。输入 `A` 到 `D`
选择商品；其他输入和 EOF 选择 `B`。

```powershell
'B' | python compiler.py examples/memory_globals.c --entry main_ --run
# item B, remaining 3, sold 1
```

## 链表指针

`memory_list.c` 从固定节点池构造链表，沿指针遍历，再原地反转。最多读取四个字符。

```powershell
'abcd' | python compiler.py examples/memory_list.c --entry main_ --run
# pushed: dcba
# reversed: abcd
```

## 跨字节缓冲区

`memory_bytes.c` 根据输入选择缓冲区偏移，以小端序读写四字节值。偏移 `1` 到 `3`
会跨越 32 位字边界；使用字节指针避免 C 中的未对齐类型转换。

```powershell
'3' | python compiler.py examples/memory_bytes.c --entry main_ --run
# before: 0x12345678
# after:  0x1234aa78
```

## 扩大栈空间

`memory_workspace.c` 用 512 字节的局部缓冲区保存输入，转为大写后输出。
默认栈空间不足，运行时设置较大的 RAM。

```powershell
'Hello, VM' | python compiler.py examples/memory_workspace.c --entry main_ --ram-bytes 2048 --run
# upper: HELLO, VM
```

更大的 RAM 会增加生成的 Brainfuck 体积和编译时间。

## RV32M 乘除

`m_extension.c` 展示有符号和无符号除法、取余以及三种高位乘法，也展示除零结果。
示例用内联汇编明确指定指令，以便观察 RISC-V 对零除数的定义。

```powershell
python compiler.py examples/m_extension.c --entry main_ --arch rv32im --run
```

`div(-7, 3)` 输出 `0xfffffffe`，`rem(-7, 3)` 输出 `0xffffffff`；
`div(7, 0)` 输出 `0xffffffff`，`rem(7, 0)` 输出 `0x00000007`。

`m_gcd.c` 用 C 的 `/` 和 `%` 计算商、余数和最大公约数。输入两个十进制数：

```powershell
'84 30' | python compiler.py examples/m_gcd.c --entry main_ --arch rv32im --run
# quotient: 2
# remainder: 24
# gcd: 6
```
