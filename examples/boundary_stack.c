/* boundary_stack.c - stack capacity boundary: recursion depth from input '0'..'9'.
 * Each sumto frame is ~32 bytes; default 256-byte workspace handles depths 1..4.
 * Depth 5+ overflows the stack and corrupts state (use --max-steps or larger RAM).
 * Example: printf '4' | python compiler.py examples/boundary_stack.c --entry main_ --run
 */
#include "vm_stdio.h"

static int expected(int n) {
    int s = 0;
    for (int i = 1; i <= n; ++i) s += i;
    return s;
}

__attribute__((noinline))
static int sumto(int n) {
    volatile int a = n;
    if (n == 0) return 0;
    int r = sumto(n - 1);
    return r + a;
}

int main_(void) {
    int ch = vm_getbyte();
    int n = (ch >= '0' && ch <= '9') ? ch - '0' : 4;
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
