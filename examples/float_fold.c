/* float_fold.c —— 编译期常量折叠的 IEEE 754 浮点：算术、特殊值、转换与比较。
 *
 * rv32i/ilp32 是软浮点目标，运行期运算需要 libgcc 辅助函数；但常量表达式由
 * gcc -O2 在编译期按 IEEE 754 求值，不产生任何运行时调用。运行时只把结果的
 * 位模式按十六进制输出（double 按小端序先低字后高字）。
 *
 * 期望输出：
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
