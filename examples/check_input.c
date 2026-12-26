/* check_input.c -- input boundary self-test: read with getc until newline/EOF,
 * echo each byte and convert it to uppercase.
 * Example: printf 'abc' | python compiler.py examples/check_input.c --entry main_ --run
 * Outputs "ABC\n".
 */
#include "vm_stdio.h"

int main_(void) {
    int n = 0;
    for (;;) {
        int ch = vm_getbyte();
        if (ch == 0 || ch == '\n' || ch == '\r') break;
        if (ch >= 'a' && ch <= 'z') ch = ch - 'a' + 'A';
        vm_putbyte(ch);
        ++n;
    }
    vm_putbyte('\n');
    return n;
}
