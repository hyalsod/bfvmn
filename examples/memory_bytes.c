/* Read and write a byte buffer in little-endian order; accesses may cross
 * 32-bit word boundaries. Input 0 to 3 selects the offset, defaulting to 1.
 * Byte pointers keep C accesses alignment-legal.
 */
#include "vm_stdio.h"

static void put_le32(unsigned char *p, unsigned int value) {
    p[0] = (unsigned char)value;
    p[1] = (unsigned char)(value >> 8);
    p[2] = (unsigned char)(value >> 16);
    p[3] = (unsigned char)(value >> 24);
}

static unsigned int get_le32(const unsigned char *p) {
    return (unsigned int)p[0] | ((unsigned int)p[1] << 8) |
           ((unsigned int)p[2] << 16) | ((unsigned int)p[3] << 24);
}

static void print_hex32(unsigned int value) {
    static const char digits[] = "0123456789abcdef";
    for (int shift = 28; shift >= 0; shift -= 4)
        vm_putbyte(digits[(value >> shift) & 15]);
}

int main_(void) {
    _Alignas(4) unsigned char buffer[8];
    int ch = vm_getbyte();
    int offset = ch >= '0' && ch <= '3' ? ch - '0' : 1;
    unsigned char *p = buffer + offset;
    put_le32(p, 0x12345678u);
    printf("before: 0x");
    print_hex32(get_le32(p));
    p[1] = 0xaa;
    printf("\nafter:  0x");
    print_hex32(get_le32(p));
    vm_putbyte('\n');
    return 0;
}
