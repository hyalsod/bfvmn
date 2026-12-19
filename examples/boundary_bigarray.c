/* boundary_bigarray.c —— 工作区容量边界：100 个 int 的局部数组 = 400 字节。
 * 默认 256 字节工作区：编译器在 stage2 静态报错（预期行为，不会生成错码）。
 * 放宽到 --ram-bytes 1024 可编译运行，输出 "big ok"。
 */
#include "vm_stdio.h"

int main_(void) {
    int buf[100];
    for (int i = 0; i < 100; ++i) buf[i] = i;
    int s = 0;
    for (int i = 0; i < 100; ++i) s += buf[i];
    printf("%s", s == 4950 ? "big ok\n" : "big bad\n");
    return s;
}
