/* boundary_stack_deep.c —— 更大的栈帧更快撞上默认工作区边界。
 * sumto 每层有 16 个 int 的局部数组，栈帧约 80 字节。
 * 默认 256 字节工作区：深度 1 输出 "deep ok"（默认输入即深度 1）；
 * 深度 2 起超出容量；用 --ram-bytes 1024 时深度 3 输出 "deep ok"。
 */
#include "vm_stdio.h"

static int expected(int n) {
    int s = 0;
    for (int i = 1; i <= n; ++i) s += i;
    return s;
}

__attribute__((noinline))
static int sumto(int n) {
    volatile int buf[16];
    buf[0] = n;
    if (n == 0) return 0;
    int r = sumto(n - 1);
    return r + buf[0];
}

int main_(void) {
    int ch = vm_getbyte();
    int n = (ch >= '0' && ch <= '9') ? ch - '0' : 1;
    int r = sumto(n);
    printf("%s", r == expected(n) ? "deep ok\n" : "deep bad\n");
    return r;
}
