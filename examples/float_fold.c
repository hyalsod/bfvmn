/* float_fold.c -- compile-time constant-folded IEEE 754 floating point:
 * arithmetic, special values, conversions, and comparisons.
 *
 * rv32i/ilp32 is a soft-float target, so runtime operations need libgcc
 * helpers; however, constant expressions are evaluated at compile time by
 * gcc -O2 according to IEEE 754 and produce no runtime calls. At runtime only
 * the resulting bit patterns are printed in hex (double low word first,
 * little-endian).
 *
 * Expected output:
 *   40700000          1.5f + 2.25f = 3.75f
 *   40580000          1.5f * 2.25f = 3.375f
 *   3eaaaaab          1.0f / 3.0f
 *   40600000          7 / 2.0f = 3.5f
 *   7f800000          +Inf
 *   ff800000          -Inf
 *   7fc00000          quiet NaN
 *   00000000 3ffc0000 double 1.75
 *   33333334 3fd33333 double 0.1 * 3.0
 *   00000003          (int)3.75
 *   fffffffe          (int)-2.75 = -2
 *   cmp=111           2.5f<3.5f, 0.0f==-0.0f, 3.5>=3.5
 */
#include "vm_stdio.h"

union fb { float f; unsigned u; };
union db { double d; unsigned u[2]; };

static void puthex(unsigned v) {
    int i;
    for (i = 28; i >= 0; i -= 4) {
        int d = (int)((v >> i) & 15u);
        vm_putbyte(d < 10 ? '0' + d : 'a' + d - 10);
    }
    vm_putbyte('\n');
}

static void show_f(float v) {
    union fb x;
    x.f = v;
    puthex(x.u);
}

static void show_d(double v) {
    union db x;
    x.d = v;
    puthex(x.u[0]);
    puthex(x.u[1]);
}

int main_(void) {
    show_f(1.5f + 2.25f);
    show_f(1.5f * 2.25f);
    show_f(1.0f / 3.0f);
    show_f(7 / 2.0f);

    show_f(__builtin_inff());
    show_f(-__builtin_inff());
    show_f(__builtin_nanf(""));

    show_d(1.5 + 0.25);
    show_d(0.1 * 3.0);

    puthex((unsigned)(int)3.75);
    puthex((unsigned)(int)-2.75);

    printf("cmp=%c%c%c\n",
           '0' + (2.5f < 3.5f),
           '0' + (0.0f == -0.0f),
           '0' + (3.5 >= 3.5));
    return 0;
}
