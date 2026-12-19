/* float_convert.c —— 运行期整数与 float / double 的相互转换。
 *
 * volatile 操作数阻止常量折叠。当前软浮点下 gcc 发出 __floatsisf /
 * __floatunsisf / __fixsfsi / __fixunssfsi / __extendsfdf2 / __truncdfsf2
 * 等 libgcc 调用，在汇编阶段报「未定义的符号」；这是预期的能力边界。
 *
 * 若补齐软浮点运行时的期望输出（double 先低字后高字）：
 *   40e00000          (float)7
 *   4b800000          (float)16777217（就近舍入到偶数）
 *   00000001          (int)1.5
 *   fffffffe          (int)-2.75 = -2
 *   00000003          (unsigned)3.75f
 *   4f6e6b28          (float)4000000000u
 *   00000000 401c0000 (double)7
 *   3fc00000          (float)1.5（由 double 收窄）
 *   00000000 c0220000 (double)(int)-9.0 = -9.0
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
    volatile int n = 7;
    volatile unsigned un = 4000000000u;
    volatile float f = 1.5f;
    volatile float neg = -2.75f;
    volatile float frac = 3.75f;
    volatile double d = 1.5;
    volatile double dn = -9.0;

    union fb fb;
    union db db;

    fb.f = (float)n;             puthex(fb.u);
    fb.f = (float)16777217;      puthex(fb.u);
    puthex((unsigned)(int)f);
    puthex((unsigned)(int)neg);
    puthex((unsigned)frac);
    fb.f = (float)un;            puthex(fb.u);

    db.d = (double)n;            puthex(db.u[0]); puthex(db.u[1]);
    fb.f = (float)d;             puthex(fb.u);
    db.d = (double)(int)dn;      puthex(db.u[0]); puthex(db.u[1]);
    return 0;
}
