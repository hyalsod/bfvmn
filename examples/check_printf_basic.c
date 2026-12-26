/* check_printf_basic.c -- minimal reduced printf self-test: no arguments,
 * a single %s, %c, and %%.
 * Expected output:
 *   A
 *   B
 *   C
 *   D%E
 */
#include "vm_stdio.h"

int main_(void) {
    printf("A\n");
    printf("%s\n", "B");
    printf("%c\n", 'C');
    printf("D%%E\n");
    return 0;
}
