/* check_globals.c - writable globals: .data initial values, .bss zeroing, static global writes.
 * volatile forces real memory accesses so gcc -O2 cannot fold them away.
 * Prints initial, written, and static global values.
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
