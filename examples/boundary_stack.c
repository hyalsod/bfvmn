/* boundary_stack.c —— 栈容量边界：递归深度由输入字符 '0'..'9' 决定。
 * 每层 sumto 栈帧约 32 字节；默认 256 字节工作区下深度 1..4 可计算结果，
 * 深度 5 起超出栈容量后会破坏运行状态（需自己加 --max-steps 或换大 RAM）。
 * 例：printf '4' | python compiler.py examples/boundary_stack.c --entry main_ --run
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
    printf("depth=");
    vm_putdec((unsigned long)n);
    printf(" sum=");
    vm_putdec((unsigned long)r);
    printf(" expected=");
    vm_putdec((unsigned long)expected(n));
    vm_putbyte('\n');
    return r;
}
