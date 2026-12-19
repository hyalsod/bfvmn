/* check_printf_basic.c —— 最小精简 printf 自检：无参数、单 %s、%c、%%。
 * 期望输出：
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
