/* check_printf_format.c —— 精简 printf 的格式边界：支持 %s / %c / %%，%d 返回 -1。
 * 期望输出（%d 前已写出的字面量仍保留）：
 *   num=r1neg=1
 *   s=hi c=X pct=%
 *   r2pos=1
 */
#include "vm_stdio.h"

int main_(void) {
    int r1 = printf("num=%d\n", 42);      /* 期望遇到 %d 返回 -1 */
    printf("r1neg=%c\n", '0' + (r1 != 0 ? 1 : 0));
    int r2 = printf("s=%s c=%c pct=%%\n", "hi", 'X');
    printf("r2pos=%c\n", '0' + (r2 != 0 ? 1 : 0));
    return 0;
}
