/* rv32m_wide_mul.c —— 64 位变量乘法：--arch rv32im 下由 GCC 展开为 M 指令序列，
 * 不依赖 libgcc；rv32i 下会需要 __muldi3 而报错。
 * Run: python compiler.py examples/rv32m_wide_mul.c --entry main_ --arch rv32im --run
 * 期望输出 "ll mul ok"。
 */
#include "vm_stdio.h"

int main_(void) {
    volatile long long a = 100000;
    volatile long long b = 100000;
    long long p = a * b;          /* 需要 __muldi3 */
    printf("%s", p == 10000000000LL ? "ll mul ok\n" : "ll mul bad\n");
    return 0;
}
