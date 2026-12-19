/* probe_bigarray.c —— 静态访问越界：100 个 int 的局部数组 = 400 字节，
 * 超出默认 256 字节工作区。编译器应在 stage2 静态报错，而不是静默生成错码。 */
#include "vm_stdio.h"

int main_(void) {
    int buf[100];
    for (int i = 0; i < 100; ++i) buf[i] = i;
    int s = 0;
    for (int i = 0; i < 100; ++i) s += buf[i];
    printf("%s", s == 4950 ? "big ok\n" : "big bad\n");
    return s;
}
