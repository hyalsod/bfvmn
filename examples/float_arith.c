/* float_arith.c —— 运行期 float / double 加减乘除。
 *
 * volatile 操作数阻止常量折叠。当前 rv32i/ilp32 软浮点下 gcc 发出
 * __addsf3 / __subsf3 / __mulsf3 / __divsf3 及 __adddf3 等 libgcc 调用，
 * -nostdlib 链路在汇编阶段报「未定义的符号」；这是预期的能力边界。
 *
 * 若补齐软浮点运行时的期望输出（double 先低字后高字）：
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
