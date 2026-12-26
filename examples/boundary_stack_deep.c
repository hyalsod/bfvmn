/* boundary_stack_deep.c - larger stack frames hit the default workspace limit sooner.
 * sumto has a 16-int local array per frame (~80-byte frame).
 * Default 256-byte workspace: depth 1 prints the result, depth 2+ overflows;
 * depth 3 runs with --ram-bytes 1024.
 */
#include "vm_stdio.h"

static int expected(int n) {
    int s = 0;
    for (int i = 1; i <= n; ++i) s += i;
    return s;
}

__attribute__((noinline))
static int sumto(int n) {
    volatile int buf[16];
    buf[0] = n;
    if (n == 0) return 0;
    int r = sumto(n - 1);
    return r + buf[0];
}

int main_(void) {
    int ch = vm_getbyte();
    int n = (ch >= '0' && ch <= '9') ? ch - '0' : 1;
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
