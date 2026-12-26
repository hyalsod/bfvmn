/* check_longlong.c -- 64-bit integer self-test: addition and multiplication by
 * a small constant (gcc expands these to shifts/adds without calling libgcc).
 * Real 64-bit variable multiplication is covered in rv32m_wide_mul.c.
 * Prints the 64-bit results of the addition and multiplication.
 */
#include "vm_stdio.h"

int main_(void) {
    long long a = 0x100000000LL;
    long long b = a + 7;
    printf("add=0x");
    vm_puthex64((unsigned long long)b);
    vm_putbyte('\n');
    long long p = b * 3;          /* requires __muldi3 */
    printf("mul=0x");
    vm_puthex64((unsigned long long)p);
    vm_putbyte('\n');
    return (b == 0x100000007LL && p == 0x300000015LL) ? 0 : 1;
}
