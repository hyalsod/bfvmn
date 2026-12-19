/* check_recursion.c —— 递归自检：fib(10)，期望输出 "fib ok"（返回 55）。
 * 生成 BF 约 106 MB 文本 / 压缩后约 1.3 MB，运行约 562 亿步（本机约 2–3 秒）。
 */
#include "vm_stdio.h"

static int fib(int n) { return n < 2 ? n : fib(n - 1) + fib(n - 2); }

int main_(void) {
    int r = fib(10);
    printf("%s", r == 55 ? "fib ok\n" : "fib bad\n");
    return r;
}
