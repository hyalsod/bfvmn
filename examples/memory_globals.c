/* Writable global data: stock is initialized from .data, while sold starts at
 * zero in .bss. Input A to D selects the item; other input or EOF selects B.
 */
#include "vm_stdio.h"

static volatile unsigned char stock[4] = {2, 4, 1, 3};
static volatile unsigned char sold[4];

int main_(void) {
    int ch = vm_getbyte();
    int index = ch >= 'A' && ch <= 'D' ? ch - 'A' : 1;
    volatile unsigned char *item = &stock[index];
    if (*item != 0) {
        --*item;
        ++sold[index];
    }
    printf("item %c, remaining %c, sold %c\n",
           'A' + index, '0' + *item, '0' + sold[index]);
    return 0;
}
