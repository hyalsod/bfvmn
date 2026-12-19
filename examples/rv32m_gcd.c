/* Read two decimal numbers; print their quotient, remainder and GCD.
 * Compile with --arch rv32im so C / and % use M instructions.
 * Run: echo 84 30 | python compiler.py examples/rv32m_gcd.c --entry main_ --arch rv32im --run
 */
#include "vm_stdio.h"

static unsigned read_number(void) {
    int c;
    unsigned n = 0;
    do {
        c = vm_getbyte();
    } while (c == ' ' || c == '\n' || c == '\r' || c == '\t');
    while (c >= '0' && c <= '9') {
        n = n * 10 + (unsigned)(c - '0');
        c = vm_getbyte();
    }
    return n;
}

static void put_number(unsigned n) {
    char digits[10];
    int count = 0;
    do {
        digits[count++] = (char)('0' + n % 10);
        n /= 10;
    } while (n);
    while (count) vm_putbyte(digits[--count]);
    vm_putbyte('\n');
}

static unsigned gcd(unsigned a, unsigned b) {
    while (b) {
        unsigned r = a % b;
        a = b;
        b = r;
    }
    return a;
}

int main_(void) {
    unsigned a = read_number(), b = read_number();
    if (b) {
        printf("quotient: ");
        put_number(a / b);
        printf("remainder: ");
        put_number(a % b);
    } else {
        printf("division by zero\n");
    }
    printf("gcd: ");
    put_number(gcd(a, b));
    return 0;
}
