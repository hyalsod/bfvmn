/* check_printf_format.c -- format boundaries of the reduced printf: supports
 * %s / %c / %%, while %d returns -1.
 * Expected output (the literal text written before %d is still kept):
 *   num=r1neg=1
 *   s=hi c=X pct=%
 *   r2pos=1
 */
#include "vm_stdio.h"

int main_(void) {
    int r1 = printf("num=%d\n", 42);      /* expect -1 when %d is encountered */
    printf("r1neg=%c\n", '0' + (r1 != 0 ? 1 : 0));
    int r2 = printf("s=%s c=%c pct=%%\n", "hi", 'X');
    printf("r2pos=%c\n", '0' + (r2 != 0 ? 1 : 0));
    return 0;
}
