/* check_longlong.c —— 64 位整数自检：加法与小常数乘法（gcc 展开为移位/加法，
 * 不调用 libgcc）。真正的 64 位变量乘法见 rv32m_wide_mul.c。
 * 期望输出 "ll add ok" 与 "ll mul ok"。
 */
#include "vm_stdio.h"

int main_(void) {
    long long a = 0x100000000LL;
    long long b = a + 7;
    int ok = (b == 0x100000007LL);
    printf("%s", ok ? "ll add ok\n" : "ll add bad\n");
    long long p = b * 3;          /* 需要 __muldi3 */
    printf("%s", p == 0x300000015LL ? "ll mul ok\n" : "ll mul bad\n");
    return ok;
}
