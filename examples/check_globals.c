/* check_globals.c —— 可写全局自检：.data 初值、.bss 零初始化与静态全局写入。
 * 用 volatile 强制真正访存，避免 gcc -O2 常量折叠掩盖行为。
 * 输出初始化值、写入后的值和静态全局值。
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
    printf("init=");
    vm_putdec((unsigned long)a);
    printf(" zero=");
    vm_putdec((unsigned long)b);
    printf(" write=");
    vm_putdec((unsigned long)c);
    printf(" static=");
    vm_putdec((unsigned long)d);
    vm_putbyte('\n');
    return 0;
}
