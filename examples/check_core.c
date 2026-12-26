/* check_core.c - basic capability check: arrays, structs, switch, function pointers, string constants.
 * Prints each result (total 105).
 * fib(10) is intentionally omitted (see check_recursion.c): combining them would
 * stack main's 64-byte frame with fib's 144-byte frame and exceed the default 256-byte workspace.
 */
#include "vm_stdio.h"

struct pair { int a; int b; };

static int sum(int *p, int n) {
    int s = 0;
    for (int i = 0; i < n; ++i) s += p[i];
    return s;
}

static int twice(int x) { return x + x; }
static int apply(int (*f)(int), int x) { return f(x); }

static int pick(int x) {
    switch (x) {
    case 0: return 10;
    case 1: return 11;
    case 2: return 12;
    case 3: return 13;
    case 4: return 14;
    case 5: return 15;
    case 6: return 16;
    case 7: return 17;
    case 8: return 18;
    case 9: return 19;
    default: return -1;
    }
}

int main_(void) {
    int arr[8] = {1, 2, 3, 4, 5, 6, 7, 8};
    struct pair p = {20, 22};
    int arr_sum = sum(arr, 8);
    int picked = pick(7);
    int applied = apply(twice, 5);
    int pair_sum = p.a + p.b;
    int r = arr_sum + picked + applied + pair_sum;
    printf("sum=");
    vm_putdec((unsigned long)arr_sum);
    printf(" pick=");
    vm_putdec((unsigned long)picked);
    printf(" apply=");
    vm_putdec((unsigned long)applied);
    printf(" pair=");
    vm_putdec((unsigned long)pair_sum);
    printf(" total=");
    vm_putdec((unsigned long)r);
    vm_putbyte('\n');
    return r;
}
