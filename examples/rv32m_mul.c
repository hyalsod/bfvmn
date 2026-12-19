/* rv32m_mul.c —— 变量乘法示例：C 的 * 在 --arch rv32im 下生成 mul 指令。
 * rv32i 下 gcc 会调用 __mulsi3，本项目的 -nostdlib 链路会明确报错。
 * Run: python compiler.py examples/rv32m_mul.c --entry main_ --arch rv32im --run
 * 输出乘法结果。
 */
#include "vm_stdio.h"

int mul_(int a, int b) { return a * b; }

int main_(void) {
    int r = mul_(6, 7);
    printf("6 * 7 = ");
    vm_putdec((unsigned long)r);
    vm_putbyte('\n');
    return r;
}
