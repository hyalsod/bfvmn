/* rv32m_wide_mul.c - 64-bit variable multiply: GCC expands it to M instructions
 * under --arch rv32im without libgcc; rv32i needs __muldi3 and fails.
 * Run: python compiler.py examples/rv32m_wide_mul.c --entry main_ --arch rv32im --run
 */
#include "vm_stdio.h"

int main_(void) {
    volatile long long a = 100000;
    volatile long long b = 100000;
    long long p = a * b;          /* needs __muldi3 on rv32i */
    printf("100000 * 100000 = 0x");
    vm_puthex64((unsigned long long)p);
    vm_putbyte('\n');
    return 0;
}
