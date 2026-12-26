/* check_recursion.c - recursion self-check: computes and prints fib(10). */
#include "vm_stdio.h"

static int fib(int n) { return n < 2 ? n : fib(n - 1) + fib(n - 2); }

int main_(void) {
    int r = fib(10);
    printf("fib(10)=");
    vm_putdec((unsigned long)r);
    vm_putbyte('\n');
    return r;
}
