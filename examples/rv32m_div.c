/* rv32m_div.c —— 除法/取余示例：C 的 / 与 % 在 --arch rv32im 下生成 div/rem。
 * rv32i 下 gcc 会调用 __divsi3/__modsi3，本项目的 -nostdlib 链路会明确报错。
 * Run: python compiler.py examples/rv32m_div.c --entry main_ --arch rv32im --run
 * 期望输出 "div ok"。
 */
#include "vm_stdio.h"

int div_(int a, int b) { return a / b; }
int mod_(int a, int b) { return a % b; }

int main_(void) {
    int q = div_(42, 6);
    int m = mod_(43, 6);
    if (q == 7 && m == 1) printf("div ok\n");
    else printf("div bad\n");
    return q + m;
}
