/* demo.c —— 端到端示例：循环 + 函数调用 + printf。
 *
 * 编译运行：
 *     python compiler.py demo.c --entry main_ --run
 *
 * vm_stdio.h 提供精简 printf（%s / %c / %%），在 VM 里用 ecall 输出。
 * 注意：M 扩展只实现了 mul，div/rem 未实现，所以这里不做数字转字符串，
 * 直接按字符输出（结果 36 = '3' '6'）。
 */
#include "examples/vm_stdio.h"

int a3(int a, int b, int c) { return a + b + c; }

int main_(void) {
    int i, s = 0;
    for (i = 0; i < 5; i = i + 1) { s = s + i * i; }
    int a = s + a3(1, 2, 3);          /* 30 + 6 = 36 */
    printf("%s", "result: ");
    printf("%c%c", '0' + 3, '0' + 6);
    printf("%s", "\n");
    return a;
}
