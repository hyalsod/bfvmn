/* check_globals.c —— 可写全局自检：.data 初值、.bss 零初始化与静态全局写入。
 * 用 volatile 强制真正访存，避免 gcc -O2 常量折叠掩盖行为。
 * 期望输出 "init42=1 zero0=1 write99=1 static7=1"。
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
