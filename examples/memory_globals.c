/* 可写全局数据：库存从 .data 初始化，销量从 .bss 的零值开始。
 * 输入 A 到 D 选择商品；其他输入或 EOF 选择 B。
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
