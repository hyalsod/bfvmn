/* float_compare.c -- runtime floating-point comparisons (including NaN and
 * negative zero).
 *
 * volatile operands prevent constant folding. Under the current soft-float
 * target, gcc emits __nesf2 / __eqsf2 / __ltsf2 / __lesf2 / __gtsf2 / __gesf2
 * and the corresponding double helpers, so the assembly stage reports
 * "undefined symbol" (the first error is usually __nesf2); this is the
 * expected capability boundary.
 *
 * Expected output if soft-float runtime support is added (six 0/1 per line:
 * lt le gt ge eq ne):
 *   1.5 vs 2.25  -> 110001
 *   -0.0 vs 0.0  -> 010111
 *   NaN vs NaN   -> 000001
 */
#include "vm_stdio.h"

static void show6(int lt, int le, int gt, int ge, int eq, int ne) {
    vm_putbyte('0' + (lt != 0));
    vm_putbyte('0' + (le != 0));
    vm_putbyte('0' + (gt != 0));
    vm_putbyte('0' + (ge != 0));
    vm_putbyte('0' + (eq != 0));
    vm_putbyte('0' + (ne != 0));
    vm_putbyte('\n');
}

int main_(void) {
    volatile float a = 1.5f;
    volatile float b = 2.25f;
    volatile float nz = -0.0f;
    volatile float pz = 0.0f;
    volatile float nan = __builtin_nanf("");
    volatile double x = 1.5;
    volatile double y = 2.25;

    show6(a < b, a <= b, a > b, a >= b, a == b, a != b);
    show6(nz < pz, nz <= pz, nz > pz, nz >= pz, nz == pz, nz != pz);
    show6(nan < nan, nan <= nan, nan > nan, nan >= nan, nan == nan, nan != nan);

    int d = (x < y) && (x != y);   /* also covers the double comparison helpers */
    vm_putbyte('0' + d);
    vm_putbyte('\n');
    return 0;
}
