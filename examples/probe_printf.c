/* probe_printf.c —— 精简 printf 的格式边界：只支持 %s / %c / %%，不支持 %d。 */
#include "vm_stdio.h"

int main_(void) {
    int r1 = printf("num=%d\n", 42);      /* 期望遇到 %d 返回 -1 */
    printf("r1neg=%c\n", '0' + (r1 != 0 ? 1 : 0));
    int r2 = printf("s=%s c=%c pct=%%\n", "hi", 'X');
    printf("r2pos=%c\n", '0' + (r2 != 0 ? 1 : 0));
    return 0;
}
