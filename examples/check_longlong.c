/* check_longlong.c —— 64 位整数自检：加法与小常数乘法（gcc 展开为移位/加法，
 * 不调用 libgcc）。真正的 64 位变量乘法见 rv32m_wide_mul.c。
 * 输出加法和乘法的 64 位结果。
 */
#include "vm_stdio.h"

int main_(void) {
    long long a = 0x100000000LL;
    long long b = a + 7;
    printf("add=0x");
    vm_puthex64((unsigned long long)b);
    vm_putbyte('\n');
    long long p = b * 3;          /* 需要 __muldi3 */
    printf("mul=0x");
    vm_puthex64((unsigned long long)p);
    vm_putbyte('\n');
    return (b == 0x100000007LL && p == 0x300000015LL) ? 0 : 1;
}
