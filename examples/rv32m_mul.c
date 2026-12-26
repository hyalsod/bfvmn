/* rv32m_mul.c - variable multiply: C * emits mul under --arch rv32im.
 * On rv32i gcc calls __mulsi3, which fails in the -nostdlib link.
 * Run: python compiler.py examples/rv32m_mul.c --entry main_ --arch rv32im --run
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
