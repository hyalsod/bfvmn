/* rv32m_div.c -- division/remainder example: C / and % generate div/rem under
 * --arch rv32im. Under rv32i, gcc calls __divsi3/__modsi3, which this project's
 * -nostdlib link rejects with an explicit error.
 * Run: python compiler.py examples/rv32m_div.c --entry main_ --arch rv32im --run
 * Prints the quotient and remainder.
 */
#include "vm_stdio.h"

int div_(int a, int b) { return a / b; }
int mod_(int a, int b) { return a % b; }

int main_(void) {
    int q = div_(42, 6);
    int m = mod_(43, 6);
    printf("42 / 6 = %c, 43 %% 6 = %c\n", '0' + q, '0' + m);
    return q + m;
}
