/* float_compare.c —— 运行期浮点比较（含 NaN 与负零）。
 *
 * volatile 操作数阻止常量折叠。当前软浮点下 gcc 发出 __nesf2 / __eqsf2 /
 * __ltsf2 / __lesf2 / __gtsf2 / __gesf2 及 double 对应辅助函数调用，
 * 在汇编阶段报「未定义的符号」（首个报错通常是 __nesf2）；这是预期的能力边界。
 *
 * 若补齐软浮点运行时的期望输出（每行 6 个 0/1：lt le gt ge eq ne）：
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

    int d = (x < y) && (x != y);   /* 同时覆盖 double 比较辅助函数 */
    vm_putbyte('0' + d);
    vm_putbyte('\n');
    return 0;
}
