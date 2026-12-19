#ifndef LINUX_DEMO_H
#define LINUX_DEMO_H

#include "vm_stdio.h"

__attribute__((noinline)) static void demo_puts(const char *s)
{
    while (*s) vm_putbyte((unsigned char)*s++);
}

__attribute__((noinline)) static void demo_putc(int c)
{
    vm_putbyte(c);
}

__attribute__((noinline)) static void demo_puthex32(unsigned long v)
{
    static const char hex[] = "0123456789abcdef";
    int shift;
    demo_puts("0x");
    for (shift = 28; shift >= 0; shift -= 4)
        vm_putbyte(hex[(v >> shift) & 15u]);
}

static void demo_puthex64(unsigned long long v)
{
    demo_puthex32((unsigned long)(v >> 32));
    /* print low 32 bits without the prefix */
    {
        static const char hex[] = "0123456789abcdef";
        int shift;
        for (shift = 28; shift >= 0; shift -= 4)
            vm_putbyte(hex[(v >> shift) & 15u]);
    }
}

__attribute__((noinline)) static int demo_streq(const char *a, const char *b)
{
    while (*a && *b) {
        if (*a != *b) return 0;
        ++a;
        ++b;
    }
    return *a == *b;
}

__attribute__((noinline)) static int demo_endswith(const char *s, const char *suffix)
{
    unsigned long slen = 0, xlen = 0;
    while (s[slen]) ++slen;
    while (suffix[xlen]) ++xlen;
    if (xlen > slen) return 0;
    while (xlen > 0) {
        --xlen;
        --slen;
        if (s[slen] != suffix[xlen]) return 0;
    }
    return 1;
}

/* Return 1 on success; exit with code on failure. */
__attribute__((noinline)) static void demo_check(long ok, const char *what, int code)
{
    if (!ok) {
        demo_puts("FAIL: ");
        demo_puts(what);
        demo_puts(" err=");
        demo_puthex32((unsigned long)ok);
        demo_puts("\n");
        linux_exit(code);
    }
}

#endif
