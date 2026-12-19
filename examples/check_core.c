/* check_core.c —— 基础能力自检：数组 / 结构体 / switch / 函数指针 / 字符串常量。
 * 输出各个操作的结果（总和为 105）。
 * 注意：这里刻意不放 fib(10) —— 它单独有 check_recursion.c；把两者放一起会
 * 让 main 的 64 字节栈帧叠上 fib 的 144 字节栈帧，默认 256 字节工作区装不下。
 */
#include "vm_stdio.h"

struct pair { int a; int b; };

static int sum(int *p, int n) {
    int s = 0;
    for (int i = 0; i < n; ++i) s += p[i];
    return s;
}

static int twice(int x) { return x + x; }
static int apply(int (*f)(int), int x) { return f(x); }

static int pick(int x) {
    switch (x) {
    case 0: return 10;
    case 1: return 11;
    case 2: return 12;
    case 3: return 13;
    case 4: return 14;
    case 5: return 15;
    case 6: return 16;
    case 7: return 17;
    case 8: return 18;
    case 9: return 19;
    default: return -1;
    }
}

int main_(void) {
    int arr[8] = {1, 2, 3, 4, 5, 6, 7, 8};
    struct pair p = {20, 22};
    int arr_sum = sum(arr, 8);
    int picked = pick(7);
    int applied = apply(twice, 5);
    int pair_sum = p.a + p.b;
    int r = arr_sum + picked + applied + pair_sum;
    printf("sum=");
    vm_putdec((unsigned long)arr_sum);
    printf(" pick=");
    vm_putdec((unsigned long)picked);
    printf(" apply=");
    vm_putdec((unsigned long)applied);
    printf(" pair=");
    vm_putdec((unsigned long)pair_sum);
    printf(" total=");
    vm_putdec((unsigned long)r);
    vm_putbyte('\n');
    return r;
}
