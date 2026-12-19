/* probe_mul.c —— 变量乘法：rv32i 下 gcc 调用 __mulsi3（未链接）。 */
#include "vm_stdio.h"

int mul_(int a, int b) { return a * b; }

int main_(void) {
    int r = mul_(6, 7);
    if (r == 42) printf("mul ok\n");
    else printf("mul bad\n");
    return r;
}
