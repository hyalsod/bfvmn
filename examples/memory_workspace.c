/* 使用超过默认栈容量的缓冲区。编译时设置 --ram-bytes 2048。
 * 读取最多 512 字节，再将缓冲区中的小写字母改成大写并输出。
 */
#include "vm_stdio.h"

int main_(void) {
    volatile unsigned char line[512];
    int length = 0;
    while (length < 512) {
        int ch = vm_getbyte();
        if (ch == 0 || ch == '\n' || ch == '\r') break;
        line[length++] = (unsigned char)ch;
    }
    for (int i = 0; i < length; ++i) {
        unsigned char ch = line[i];
        if (ch >= 'a' && ch <= 'z') line[i] = (unsigned char)(ch - 'a' + 'A');
    }
    printf("upper: ");
    for (int i = 0; i < length; ++i) vm_putbyte(line[i]);
    vm_putbyte('\n');
    return length;
}
