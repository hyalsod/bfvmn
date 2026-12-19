#include "../../examples/vm_stdio.h"

int main_(void) {
    int ch;
    while ((ch = vm_getbyte()) != 0) vm_putbyte(ch);
    printf(":%s%c", "done", '\n');
    return 0;
}
