/* float_bits.c -- IEEE 754 bit layout, floating-point variable memory access,
 * and sign-bit negation.
 *
 * No runtime arithmetic/comparison/conversion: volatile variables force real
 * memory reads/writes, and negation only flips the sign bit, so no libgcc
 * soft-float helper is needed. double prints its low 32 bits first
 * (little-endian).
 *
 * Expected output:
 *   3fc00000          1.5f
 *   00000000          0.0f
 *   80000000          -0.0f
 *   3dcccccd          0.1f
 *   3dcccccd          (float)0.1
 *   00000001          smallest positive subnormal float
 *   80000001          -smallest positive subnormal float
 *   7f7fffff          largest finite float
 *   7f800000          +Inf
 *   7fc00000          quiet NaN
 *   3e800000          0.25f in .data
 *   bfc00000          runtime negation of volatile 1.5f
 *   9999999a 3fb99999 double 0.1
 *   00000000 80000000 double -0.0
 *   00000001 00000000 smallest positive subnormal double
 *   ffffffff 7fefffff largest finite double
 *   00000000 bff80000 runtime negation of volatile 1.5
 */
#include "vm_stdio.h"

union fb { float f; unsigned u; };
union db { double d; unsigned u[2]; };

static const float table[3] = {-2.0f, 0.25f, 3.5f};

static void puthex(unsigned v) {
    int i;
    for (i = 28; i >= 0; i -= 4) {
        int d = (int)((v >> i) & 15u);
        vm_putbyte(d < 10 ? '0' + d : 'a' + d - 10);
    }
    vm_putbyte('\n');
}

static float flip_f(float x) { return -x; }
static double flip_d(double x) { return -x; }

int main_(void) {
    union fb f;
    union db d;
    volatile float vf = 1.5f;
    volatile double vd = 1.5;

    f.f = 1.5f;                 puthex(f.u);
    f.f = 0.0f;                 puthex(f.u);
    f.f = -0.0f;                puthex(f.u);
    f.f = 0.1f;                 puthex(f.u);
    f.f = (float)0.1;           puthex(f.u);
    f.f = 0x1p-149f;            puthex(f.u);
    f.f = -0x1p-149f;           puthex(f.u);
    f.f = 0x1.fffffep127f;      puthex(f.u);
    f.f = __builtin_inff();     puthex(f.u);
    f.f = __builtin_nanf("");   puthex(f.u);

    f.f = table[1];             puthex(f.u);
    f.f = flip_f(vf);           puthex(f.u);

    d.d = 0.1;                  puthex(d.u[0]); puthex(d.u[1]);
    d.d = -0.0;                 puthex(d.u[0]); puthex(d.u[1]);
    d.d = 0x1p-1074;            puthex(d.u[0]); puthex(d.u[1]);
    d.d = 0x1.fffffffffffffp1023; puthex(d.u[0]); puthex(d.u[1]);
    d.d = flip_d(vd);           puthex(d.u[0]); puthex(d.u[1]);
    return 0;
}
