/* float_arith.c -- runtime float / double add, subtract, multiply, divide.
 *
 * volatile operands prevent constant folding. Under the current rv32i/ilp32
 * soft-float target, gcc emits libgcc calls such as __addsf3 / __subsf3 /
 * __mulsf3 / __divsf3 and __adddf3, so the -nostdlib link reports
 * "undefined symbol" at assembly time; this is the expected capability boundary.
 *
 * Expected output if soft-float runtime support is added (double low word first):
 *   40700000          1.5f + 2.25f
 *   bf400000          1.5f - 2.25f = -0.75f
 *   40580000          1.5f * 2.25f
 *   3f2aaaab          1.5f / 2.25f
 *   00000000 400e0000 double 1.5 + 2.25 = 3.75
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

int main_(void) {
    volatile float a = 1.5f;
    volatile float b = 2.25f;
    volatile double x = 1.5;
    volatile double y = 2.25;
    union fb f;
    union db d;

    f.f = a + b;  puthex(f.u);
    f.f = a - b;  puthex(f.u);
    f.f = a * b;  puthex(f.u);
    f.f = a / b;  puthex(f.u);

    d.d = x + y;  puthex(d.u[0]); puthex(d.u[1]);
    return 0;
}
