/* probe_recursion.c —— 递归：fib(10)，期望 55。
 * gcc -O2 给 fib 生成的栈帧有 144 字节；调用方 main 的栈帧只有 16 字节，
 * 默认 256 字节工作区可以容纳，但需要放宽 --max-steps（约 1125 亿步）。
 */
#include "vm_stdio.h"

static int fib(int n) { return n < 2 ? n : fib(n - 1) + fib(n - 2); }

int main_(void) {
    int r = fib(10);
    printf("%s", r == 55 ? "fib ok\n" : "fib bad\n");
    return r;
}
