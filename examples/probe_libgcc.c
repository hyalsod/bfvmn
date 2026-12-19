/* probe_libgcc.c —— 强制 64 位变量乘法，触发 __muldi3（未链接）。 */
#include "vm_stdio.h"

int main_(void) {
    volatile long long a = 100000;
    volatile long long b = 100000;
    long long p = a * b;          /* 需要 __muldi3 */
    printf("%s", p == 10000000000LL ? "ll mul ok\n" : "ll mul bad\n");
    return 0;
}
