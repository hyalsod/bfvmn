/* probe_stack.c —— 栈容量边界：递归深度由输入字符 '0'..'9' 决定。
 * 每层 sumto 栈帧 32 字节，main 栈帧 32 字节；工作区默认 256 字节。
 * 默认工作区下深度 4/5 输出 "stack ok"，深度 6 起越界后步数上限截断（rc=3）。
 */
#include "vm_stdio.h"

static int expected(int n) {
    int s = 0;
    for (int i = 1; i <= n; ++i) s += i;
    return s;
}

__attribute__((noinline))
static int sumto(int n) {
    volatile int a = n;
    if (n == 0) return 0;
    int r = sumto(n - 1);
    return r + a;
}

int main_(void) {
    int ch = vm_getbyte();
    int n = (ch >= '0' && ch <= '9') ? ch - '0' : 4;
    int r = sumto(n);
    printf("%s", r == expected(n) ? "stack ok\n" : "stack bad\n");
    return r;
}
