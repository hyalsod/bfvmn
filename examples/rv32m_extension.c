/* RV32M: signed and unsigned division, remainder and high products.
 * Values are raw 32-bit words; inline assembly also defines divide by zero.
 * Run: python compiler.py examples/rv32m_extension.c --entry main_ --arch rv32im --run
 */
#include "vm_stdio.h"

#define M_OP(name) \
    static inline unsigned op_##name(unsigned a, unsigned b) { \
        unsigned result; \
        __asm__ volatile(#name " %0, %1, %2" \
                         : "=r"(result) : "r"(a), "r"(b)); \
        return result; \
    }

M_OP(div)
M_OP(divu)
M_OP(rem)
M_OP(remu)
M_OP(mulh)
M_OP(mulhsu)
M_OP(mulhu)

static void show(const char *label, unsigned value) {
    while (*label) vm_putbyte(*label++);
    for (int shift = 28; shift >= 0; shift -= 4) {
        unsigned digit = (value >> shift) & 15;
        vm_putbyte(digit < 10 ? '0' + digit : 'a' + digit - 10);
    }
    vm_putbyte('\n');
}

int main_(void) {
    unsigned minus_seven = 0xfffffff9u;
    show("div(-7, 3)       = 0x", op_div(minus_seven, 3));
    show("divu(0xfffffff9, 3) = 0x", op_divu(minus_seven, 3));
    show("rem(-7, 3)       = 0x", op_rem(minus_seven, 3));
    show("remu(0xfffffff9, 3) = 0x", op_remu(minus_seven, 3));
    show("mulh(-7, 3)      = 0x", op_mulh(minus_seven, 3));
    show("mulhsu(-7, 0xffffffff) = 0x", op_mulhsu(minus_seven, 0xffffffffu));
    show("mulhu(0xfffffff9, 3) = 0x", op_mulhu(minus_seven, 3));
    show("div(7, 0)        = 0x", op_div(7, 0));
    show("rem(7, 0)        = 0x", op_rem(7, 0));
    return 0;
}
