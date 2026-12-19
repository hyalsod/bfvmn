/* probe_printf_basic.c —— 最小 printf 用例：无参数、单 %s、%c、%% */
#include "vm_stdio.h"

int main_(void) {
    printf("A\n");
    printf("%s\n", "B");
    printf("%c\n", 'C');
    printf("D%%E\n");
    return 0;
}
