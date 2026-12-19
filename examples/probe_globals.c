/* probe_globals.c —— 可写全局：.data / .bss 在 BF VM 里是否有存储？
 *
 * 用 volatile 强制每次都真正访存（否则 gcc -O2 会把 g_zero = 99 之后的
 * 读取常量折叠成 99，掩盖真实行为）。
 *
 * RV32I 参考模拟器：读写正常（init42=1 zero0=1 write99=1 static7=1）。
 * BF VM：数据节按属性映射到地址空间，全局变量读写正常，
 *   期望输出 "init42=1 zero0=1 write99=1 static7=1"。
 */
#include "vm_stdio.h"

volatile int g_init = 42;   /* .sdata */
volatile int g_zero;        /* .sbss  */
static volatile int s_init = 7;

int main_(void) {
    int a = g_init;
    int b = g_zero;
    g_zero = 99;
    int c = g_zero;
    int d = s_init;
    printf("init42=%c zero0=%c write99=%c static7=%c\n",
           '0' + (a == 42), '0' + (b == 0), '0' + (c == 99), '0' + (d == 7));
    return 0;
}
