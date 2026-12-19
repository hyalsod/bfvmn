/* check_input.c —— 输入边界自检：getc 读到换行/EOF 为止，逐字节回显并转大写。
 * 例：printf 'abc' | python compiler.py examples/check_input.c --entry main_ --run
 * 输出 "ABC\n"。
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
