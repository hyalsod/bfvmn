/* Uses a buffer larger than the default stack capacity. Set --ram-bytes 2048
 * when compiling. Reads up to 512 bytes, converts lowercase letters in the
 * buffer to uppercase, and prints the result.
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
