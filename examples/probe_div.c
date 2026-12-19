/* probe_div.c —— 除法/取余：rv32i 下调用 __divsi3/__modsi3（未链接）。 */
#include "vm_stdio.h"

int div_(int a, int b) { return a / b; }
int mod_(int a, int b) { return a % b; }

int main_(void) {
    int q = div_(42, 6);
    int m = mod_(43, 6);
    if (q == 7 && m == 1) printf("div ok\n");
    else printf("div bad\n");
    return q + m;
}
