#ifndef VM_STDIO_H
#define VM_STDIO_H
#include <stdarg.h>

#if defined(BFVMN_LINUX_SYSCALLS) && BFVMN_LINUX_SYSCALLS
#include "linux_syscall.h"

/* The VM reserves byte zero for EOF. Treat read errors as EOF as well. */
static inline int vm_getbyte(void) {
    unsigned char ch;
    return linux_read(0, &ch, 1) == 1 ? ch : 0;
}

static inline void vm_putbyte(int byte) {
    unsigned char ch = (unsigned char)byte;
    linux_write(1, &ch, 1);
}
#else
/* The VM reserves byte zero for EOF. */
static inline int vm_getbyte(void) {
    register int ch asm("a0");
    register int service asm("a7") = 3;
    asm volatile("ecall" : "=r"(ch) : "r"(service) : "memory");
    return ch;
}

static inline void vm_putbyte(int byte) {
    register int ch asm("a0") = byte;
    register int service asm("a7") = 2;
    asm volatile("ecall" : : "r"(ch), "r"(service) : "memory");
}
#endif

static void vm_puthex8(unsigned int value) {
    static const char hex[] = "0123456789abcdef";
    vm_putbyte(hex[(value >> 4) & 15]);
    vm_putbyte(hex[value & 15]);
}

static void vm_puthex32(unsigned long value) {
    static const char hex[] = "0123456789abcdef";
    int shift;
    for (shift = 28; shift >= 0; shift -= 4)
        vm_putbyte(hex[(value >> shift) & 15u]);
}

static void vm_puthex64(unsigned long long value) {
    vm_puthex32((unsigned long)(value >> 32));
    vm_puthex32((unsigned long)value);
}

static void vm_putdec(unsigned long value) {
    static const unsigned long powers[] = {
        1000000000ul, 100000000ul, 10000000ul, 1000000ul,
        100000ul, 10000ul, 1000ul, 100ul, 10ul, 1ul
    };
    int i, started = 0;
    for (i = 0; i < 10; ++i) {
        unsigned int digit = 0;
        while (value >= powers[i]) {
            value -= powers[i];
            ++digit;
        }
        if (digit || started || i == 9) {
            vm_putbyte('0' + digit);
            started = 1;
        }
    }
}

/* Freestanding printf subset: literals, %%, %s and %c. */
static int printf(const char *fmt, ...) {
    va_list args;
    va_start(args, fmt);
    int n = 0;
    while (*fmt) {
        int c = *fmt++;
        if (c == '%') {
            c = *fmt++;
            if (c == 's') {
                const char *s = va_arg(args, char *);
                while (*s) {
                    vm_putbyte(*s++);
                    ++n;
                }
                continue;
            }
            if (c == 'c') c = va_arg(args, int);
            else if (c != '%') {
                n = -1;
                break;
            }
        }
        vm_putbyte(c);
        ++n;
    }
    va_end(args);
    return n;
}
#endif
