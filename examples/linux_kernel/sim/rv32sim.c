/*
 * rv32sim - a small reference RV32IMA machine for booting the minimal
 * nommu Linux kernel used by examples/linux_kernel.
 *
 * The model implements:
 *   - RV32IMA + Zicsr, M and U privilege modes, trap/interrupt handling
 *   - CLINT timer (mtime/mtimecmp at 0x02000000)
 *   - PLIC (0x0c000000), used by the 8250 UART at 0x10000000
 *   - 128 MiB RAM at 0x80000000, DTB passed in a1, kernel loaded at 0x80000000
 *
 * It is intentionally a reference model for bring-up: it is not a fast
 * replacement for the eventual Brainfuck-compiled core.  Usage:
 *
 *   rv32sim kernel.bin virt.dtb [--max-insn N] [--input FILE] [--debug]
 */
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define RAM_BASE 0x80000000u
#define RAM_SIZE (128u * 1024u * 1024u)
#define DTB_ADDR (RAM_BASE + RAM_SIZE - 0x200000u)

#define CLINT_BASE 0x02000000u
#define CLINT_SIZE 0x00010000u
#define PLIC_BASE 0x0c000000u
#define PLIC_SIZE 0x00400000u
#define UART_BASE 0x10000000u
#define UART_SIZE 0x00000100u

#define UART_IRQ 10u

#define MSTATUS_MIE (1u << 3)
#define MSTATUS_MPIE (1u << 7)
#define MSTATUS_MPP_SHIFT 11
#define MSTATUS_MPP_MASK (3u << 11)

#define MIP_MSIP (1u << 3)
#define MIP_MTIP (1u << 7)
#define MIP_MEIP (1u << 11)

#define MIE_MSIE (1u << 3)
#define MIE_MTIE (1u << 7)
#define MIE_MEIE (1u << 11)

#define CAUSE_MISALIGNED_FETCH 0
#define CAUSE_INSTRUCTION_FAULT 1
#define CAUSE_ILLEGAL_INSN 2
#define CAUSE_BREAKPOINT 3
#define CAUSE_MISALIGNED_LOAD 4
#define CAUSE_LOAD_FAULT 5
#define CAUSE_MISALIGNED_STORE 6
#define CAUSE_STORE_FAULT 7
#define CAUSE_ECALL_U 8
#define CAUSE_ECALL_M 11

typedef struct {
    uint32_t x[32];
    uint32_t pc;
    uint32_t priv; /* 0 = U, 1 = S, 3 = M */

    uint32_t mstatus;
    uint32_t mie;
    uint32_t mip_sw;
    uint32_t mtvec;
    uint32_t mscratch;
    uint32_t mepc;
    uint32_t mcause;
    uint32_t mtval;
    uint32_t mcounteren;
    uint32_t mcountinhibit;
    uint32_t pmpcfg[4];
    uint32_t pmpaddr[16];

    uint32_t sstatus;
    uint32_t sie;
    uint32_t stvec;
    uint32_t sscratch;
    uint32_t sepc;
    uint32_t scause;
    uint32_t stval;
    uint32_t satp;

    uint64_t mcycle;
    uint64_t minstret;
    uint64_t mtime;
    uint64_t mtimecmp;
    uint32_t msip;

    bool reservation_valid;
    uint32_t reservation_addr;

    /* 8250 UART state (single port). */
    uint32_t uart_ier;
    uint32_t uart_lcr;
    uint32_t uart_mcr;
    uint32_t uart_scr;
    uint32_t uart_dll;
    uint32_t uart_dlm;
    bool uart_rx_pending;
    bool uart_thre_pending;
    uint8_t uart_rx_byte;
    unsigned int uart_input_armed;
    unsigned int uart_boot_match;
    unsigned int uart_boot_seen;
    unsigned int uart_prompt_pending;

    /* PLIC state: two contexts sharing the same source lines. */
    uint32_t plic_prio[96];
    uint32_t plic_enable[2][32];
    uint32_t plic_claimed[2][3];
    uint32_t plic_threshold[2];
    bool plic_ext_pending;
} CPU;

static uint8_t *ram;
static CPU cpu;
static bool debug_trace;

static const char *input_data;
static size_t input_len;
static size_t input_pos;

static void plic_update(void);
static void uart_update(void);

static inline bool in_ram(uint32_t addr, uint32_t size)
{
    return addr >= RAM_BASE && (uint64_t)addr + size <= (uint64_t)RAM_BASE + RAM_SIZE;
}

static inline uint8_t *ram_ptr(uint32_t addr)
{
    return ram + (addr - RAM_BASE);
}

static void trap(CPU *c, uint32_t epc, uint32_t cause, uint32_t tval, bool interrupt)
{
    c->mepc = epc;
    c->mcause = (interrupt ? 0x80000000u : 0u) | cause;
    c->mtval = tval;

    uint32_t mstatus = c->mstatus;
    uint32_t old_mie = (mstatus & MSTATUS_MIE) ? 1u : 0u;
    mstatus &= ~MSTATUS_MIE;
    mstatus &= ~MSTATUS_MPIE;
    mstatus |= old_mie << 7;
    mstatus &= ~MSTATUS_MPP_MASK;
    mstatus |= (c->priv & 3u) << MSTATUS_MPP_SHIFT;
    c->mstatus = mstatus;
    c->priv = 3;
    c->reservation_valid = false;

    uint32_t tvec = c->mtvec;
    uint32_t base = tvec & ~3u;
    if (interrupt && (tvec & 3u) == 1u)
        c->pc = base + 4u * cause;
    else
        c->pc = base;

    if (debug_trace)
        fprintf(stderr, "[trap] %s cause=%u epc=%08x tval=%08x -> pc=%08x\n",
                interrupt ? "irq" : "exc", cause, epc, tval, c->pc);
}

static uint32_t csr_read(CPU *c, uint32_t csr);
static void csr_write(CPU *c, uint32_t csr, uint32_t val);

static bool csr_accessible(CPU *c, uint32_t csr)
{
    return ((csr >> 8) & 3u) <= c->priv;
}

/* ---- PLIC ---- */

static bool uart_irq_line(void)
{
    if (cpu.uart_rx_pending && (cpu.uart_ier & 1u))
        return true;
    if (cpu.uart_thre_pending && (cpu.uart_ier & 2u))
        return true;
    return false;
}

static bool plic_pending_bit(unsigned irq)
{
    if (irq == UART_IRQ)
        return uart_irq_line();
    return false;
}

static int plic_claim(CPU *c, int ctx)
{
    if (ctx < 0 || ctx > 1)
        return 0;
    uint32_t best_irq = 0;
    uint32_t best_prio = 0;
    for (unsigned irq = 1; irq < 96; irq++) {
        uint32_t word = irq / 32;
        uint32_t bit = 1u << (irq % 32);
        if (!plic_pending_bit(irq))
            continue;
        if (!(c->plic_enable[ctx][word] & bit))
            continue;
        if (c->plic_claimed[ctx][word] & bit)
            continue;
        uint32_t prio = c->plic_prio[irq];
        if (prio == 0 || prio <= c->plic_threshold[ctx])
            continue;
        if (prio > best_prio) {
            best_prio = prio;
            best_irq = irq;
        }
    }
    if (best_irq) {
        uint32_t word = best_irq / 32;
        uint32_t bit = 1u << (best_irq % 32);
        c->plic_claimed[ctx][word] |= bit;
    }
    return (int)best_irq;
}

static void plic_complete(CPU *c, int ctx, uint32_t irq)
{
    if (ctx < 0 || ctx > 1 || irq == 0 || irq >= 96)
        return;
    uint32_t word = irq / 32;
    uint32_t bit = 1u << (irq % 32);
    c->plic_claimed[ctx][word] &= ~bit;
    plic_update();
}

static void plic_update(void)
{
    bool any = false;
    for (int ctx = 0; ctx < 2 && !any; ctx++) {
        for (unsigned irq = 1; irq < 96; irq++) {
            uint32_t word = irq / 32;
            uint32_t bit = 1u << (irq % 32);
            if (!plic_pending_bit(irq))
                continue;
            if (!(cpu.plic_enable[ctx][word] & bit))
                continue;
            if (cpu.plic_claimed[ctx][word] & bit)
                continue;
            if (cpu.plic_prio[irq] == 0 || cpu.plic_prio[irq] <= cpu.plic_threshold[ctx])
                continue;
            any = true;
            break;
        }
    }
    cpu.plic_ext_pending = any;
}

static uint32_t plic_read32(CPU *c, uint32_t addr)
{
    uint32_t off = addr - PLIC_BASE;
    if (off < 0x1000u) {
        unsigned irq = off / 4u;
        if (irq < 96)
            return c->plic_prio[irq];
        return 0;
    }
    if (off >= 0x1000u && off < 0x1080u) {
        unsigned word = (off - 0x1000u) / 4u;
        uint32_t v = 0;
        if (word < 3) {
            for (unsigned irq = 1; irq < 96; irq++) {
                if (irq / 32 == word && plic_pending_bit(irq))
                    v |= 1u << (irq % 32);
            }
        }
        return v;
    }
    if (off >= 0x2000u && off < 0x2000u + 0x2000u) {
        uint32_t rel = off - 0x2000u;
        int ctx = (int)(rel / 0x80u);
        unsigned word = (rel % 0x80u) / 4u;
        if (ctx < 2 && word < 32)
            return c->plic_enable[ctx][word];
        return 0;
    }
    if (off >= 0x200000u) {
        uint32_t rel = off - 0x200000u;
        int ctx = (int)(rel / 0x1000u);
        uint32_t reg = rel % 0x1000u;
        if (ctx > 1)
            return 0;
        if (reg == 0)
            return c->plic_threshold[ctx];
        if (reg == 4)
            return (uint32_t)plic_claim(c, ctx);
        return 0;
    }
    return 0;
}

static void plic_write32(CPU *c, uint32_t addr, uint32_t val)
{
    uint32_t off = addr - PLIC_BASE;
    if (off < 0x1000u) {
        unsigned irq = off / 4u;
        if (irq < 96)
            c->plic_prio[irq] = val & 7u;
        plic_update();
        return;
    }
    if (off >= 0x2000u && off < 0x2000u + 0x2000u) {
        uint32_t rel = off - 0x2000u;
        int ctx = (int)(rel / 0x80u);
        unsigned word = (rel % 0x80u) / 4u;
        if (ctx < 2 && word < 32)
            c->plic_enable[ctx][word] = val;
        plic_update();
        return;
    }
    if (off >= 0x200000u) {
        uint32_t rel = off - 0x200000u;
        int ctx = (int)(rel / 0x1000u);
        uint32_t reg = rel % 0x1000u;
        if (ctx > 1)
            return;
        if (reg == 0) {
            c->plic_threshold[ctx] = val & 7u;
            plic_update();
        } else if (reg == 4) {
            plic_complete(c, ctx, val);
        }
        return;
    }
}

/* ---- UART 8250 ---- */

static void uart_update(void)
{
    plic_update();
}

static void uart_putc(uint8_t ch)
{
    fputc(ch, stdout);
    if (ch == '\n')
        fflush(stdout);
}

static void uart_note_tx(uint8_t ch)
{
    static const char marker[] = "built-in shell (ash)";
    unsigned int marker_len = (unsigned int)(sizeof(marker) - 1u);
    if (cpu.uart_input_armed)
        return;
    if (!cpu.uart_boot_seen) {
        if (ch == (uint8_t)marker[cpu.uart_boot_match])
            cpu.uart_boot_match++;
        else
            cpu.uart_boot_match = (ch == (uint8_t)marker[0]) ? 1u : 0u;
        if (cpu.uart_boot_match == marker_len)
            cpu.uart_boot_seen = 1u;
    } else if (cpu.uart_prompt_pending) {
        /* Ash writes '# ' immediately before it starts reading a line.
         * Waiting for the prompt avoids delivering scripted input while
         * the shell is still replacing /init and configuring its tty. */
        if (ch == ' ')
            cpu.uart_input_armed = 1u;
        cpu.uart_prompt_pending = 0u;
    } else if (ch == '#') {
        cpu.uart_prompt_pending = 1u;
    }
}

static void uart_feed_rx(void)
{
    uint32_t irq_bit = 1u << (UART_IRQ % 32u);
    /* Do not replace a byte while the PLIC handler still owns the source.
     * The 8250 driver completes the claim after it drains the FIFO. */
    if (cpu.plic_claimed[0][UART_IRQ / 32u] & irq_bit)
        return;
    if (cpu.uart_input_armed && !cpu.uart_rx_pending &&
        input_data && input_pos < input_len) {
        cpu.uart_rx_byte = (uint8_t)input_data[input_pos++];
        cpu.uart_rx_pending = true;
        uart_update();
    }
}

static uint32_t uart_read8(CPU *c, uint32_t off)
{
    if (c->uart_lcr & 0x80u) {
        if (off == 0)
            return c->uart_dll & 0xffu;
        if (off == 1)
            return c->uart_dlm & 0xffu;
    }
    switch (off) {
    case 0: {
        uint32_t v = c->uart_rx_pending ? c->uart_rx_byte : 0;
        c->uart_rx_pending = false;
        uart_update();
        return v;
    }
    case 1:
        return c->uart_ier & 0xffu;
    case 2: {
        uint32_t iir = 0x01u;
        if (c->uart_rx_pending && (c->uart_ier & 1u)) {
            iir = 0x04u;
        } else if (c->uart_thre_pending && (c->uart_ier & 2u)) {
            iir = 0x02u;
            c->uart_thre_pending = false;
            uart_update();
        }
        return iir;
    }
    case 3:
        return c->uart_lcr & 0xffu;
    case 4:
        return c->uart_mcr & 0xffu;
    case 5:
        return 0x60u | (c->uart_rx_pending ? 0x01u : 0x00u);
    case 6:
        return 0x20u;
    case 7:
        return c->uart_scr & 0xffu;
    default:
        return 0;
    }
}

static void uart_write8(CPU *c, uint32_t off, uint32_t val)
{
    uint8_t ch = (uint8_t)val;
    if (c->uart_lcr & 0x80u) {
        if (off == 0) { c->uart_dll = ch; return; }
        if (off == 1) { c->uart_dlm = ch; return; }
    }
    switch (off) {
    case 0:
        uart_note_tx(ch);
        uart_putc(ch);
        c->uart_thre_pending = (c->uart_ier & 2u) ? true : false;
        break;
    case 1:
        c->uart_ier = ch;
        c->uart_thre_pending = (ch & 2u) ? true : false;
        break;
    case 2:
        /* FCR: FIFO control; the model has no real FIFO. */
        break;
    case 3:
        c->uart_lcr = ch;
        break;
    case 4:
        c->uart_mcr = ch;
        break;
    case 7:
        c->uart_scr = ch;
        break;
    default:
        break;
    }
    uart_update();
}

/* ---- bus ---- */

static bool mmio_read(uint32_t addr, uint32_t size, uint32_t *out)
{
    *out = 0;
    if (addr >= CLINT_BASE && addr + size <= CLINT_BASE + CLINT_SIZE) {
        uint32_t off = addr - CLINT_BASE;
        if (size != 4)
            return false;
        if (off == 0x0000u) {
            *out = cpu.msip;
            return true;
        }
        if (off == 0x4000u) {
            *out = (uint32_t)cpu.mtimecmp;
            return true;
        }
        if (off == 0x4004u) {
            *out = (uint32_t)(cpu.mtimecmp >> 32);
            return true;
        }
        if (off == 0xbff8u) {
            *out = (uint32_t)cpu.mtime;
            return true;
        }
        if (off == 0xbffcu) {
            *out = (uint32_t)(cpu.mtime >> 32);
            return true;
        }
        return true;
    }
    if (addr >= PLIC_BASE && addr + size <= PLIC_BASE + PLIC_SIZE) {
        if (size == 4) {
            *out = plic_read32(&cpu, addr);
            return true;
        }
        return false;
    }
    if (addr >= UART_BASE && addr + size <= UART_BASE + UART_SIZE) {
        if (size == 1) {
            *out = uart_read8(&cpu, addr - UART_BASE);
            return true;
        }
        return false;
    }
    return false;
}

static bool mmio_write(uint32_t addr, uint32_t size, uint32_t val)
{
    if (addr >= CLINT_BASE && addr + size <= CLINT_BASE + CLINT_SIZE) {
        uint32_t off = addr - CLINT_BASE;
        if (size != 4)
            return false;
        if (off == 0x0000u) {
            cpu.msip = val & 1u;
            return true;
        }
        if (off == 0x4000u) {
            cpu.mtimecmp = (cpu.mtimecmp & 0xffffffff00000000ULL) | val;
            return true;
        }
        if (off == 0x4004u) {
            cpu.mtimecmp = (cpu.mtimecmp & 0x00000000ffffffffULL) | ((uint64_t)val << 32);
            return true;
        }
        if (off == 0xbff8u) {
            cpu.mtime = (cpu.mtime & 0xffffffff00000000ULL) | val;
            return true;
        }
        if (off == 0xbffcu) {
            cpu.mtime = (cpu.mtime & 0x00000000ffffffffULL) | ((uint64_t)val << 32);
            return true;
        }
        return true;
    }
    if (addr >= PLIC_BASE && addr + size <= PLIC_BASE + PLIC_SIZE) {
        if (size == 4) {
            plic_write32(&cpu, addr, val);
            return true;
        }
        return false;
    }
    if (addr >= UART_BASE && addr + size <= UART_BASE + UART_SIZE) {
        if (size == 1) {
            uart_write8(&cpu, addr - UART_BASE, val);
            return true;
        }
        return false;
    }
    return false;
}

static inline uint32_t bus_read(CPU *c, uint32_t addr, uint32_t size)
{
    (void)c;
    if (in_ram(addr, size)) {
        uint32_t v = 0;
        memcpy(&v, ram_ptr(addr), size);
        return v;
    }
    uint32_t v = 0;
    mmio_read(addr, size, &v);
    return v;
}

static inline void bus_write(CPU *c, uint32_t addr, uint32_t size, uint32_t val)
{
    (void)c;
    if (in_ram(addr, size)) {
        memcpy(ram_ptr(addr), &val, size);
        return;
    }
    mmio_write(addr, size, val);
}

static bool fetch32(uint32_t addr, uint32_t *insn)
{
    if (!in_ram(addr, 4))
        return false;
    memcpy(insn, ram_ptr(addr), 4);
    return true;
}

/* ---- CSRs ---- */

static uint32_t get_mip(CPU *c)
{
    uint32_t mip = c->mip_sw;
    if (c->mtime >= c->mtimecmp)
        mip |= MIP_MTIP;
    if (c->plic_ext_pending)
        mip |= MIP_MEIP;
    if (c->msip)
        mip |= MIP_MSIP;
    return mip;
}

static uint32_t csr_read(CPU *c, uint32_t csr)
{
    switch (csr) {
    case 0x300: return c->mstatus;
    case 0x301: return 0x40141101u; /* RV32 IMA + S/U, MXL=1 */
    case 0x304: return c->mie;
    case 0x305: return c->mtvec;
    case 0x306: return c->mcounteren;
    case 0x320: return c->mcountinhibit;
    case 0x340: return c->mscratch;
    case 0x341: return c->mepc;
    case 0x342: return c->mcause;
    case 0x343: return c->mtval;
    case 0x344: return get_mip(c);
    case 0x3a0: case 0x3a1: case 0x3a2: case 0x3a3:
        return c->pmpcfg[csr - 0x3a0];
    case 0x3b0: case 0x3b1: case 0x3b2: case 0x3b3:
    case 0x3b4: case 0x3b5: case 0x3b6: case 0x3b7:
    case 0x3b8: case 0x3b9: case 0x3ba: case 0x3bb:
    case 0x3bc: case 0x3bd: case 0x3be: case 0x3bf:
        return c->pmpaddr[csr - 0x3b0];
    case 0xf11: return 0; /* mvendorid */
    case 0xf12: return 0; /* marchid */
    case 0xf13: return 0; /* mimpid */
    case 0xf14: return 0; /* mhartid */
    case 0xf15: return 0; /* mconfigptr */
    case 0xb00: return (uint32_t)c->mcycle;
    case 0xb02: return (uint32_t)c->minstret;
    case 0xb80: return (uint32_t)(c->mcycle >> 32);
    case 0xb82: return (uint32_t)(c->minstret >> 32);
    case 0xc00: return (uint32_t)c->mcycle;
    case 0xc01: return (uint32_t)c->mtime;
    case 0xc02: return (uint32_t)c->minstret;
    case 0xc80: return (uint32_t)(c->mcycle >> 32);
    case 0xc81: return (uint32_t)(c->mtime >> 32);
    case 0xc82: return (uint32_t)(c->minstret >> 32);
    case 0x100: return c->sstatus;
    case 0x104: return c->sie;
    case 0x105: return c->stvec;
    case 0x140: return c->sscratch;
    case 0x141: return c->sepc;
    case 0x142: return c->scause;
    case 0x143: return c->stval;
    case 0x144: return get_mip(c) & c->sie;
    case 0x180: return c->satp;
    default: return 0;
    }
}

static void csr_write(CPU *c, uint32_t csr, uint32_t val)
{
    switch (csr) {
    case 0x300: c->mstatus = val; break;
    case 0x301: break; /* misa read-only */
    case 0x304: c->mie = val; break;
    case 0x305: c->mtvec = val; break;
    case 0x306: c->mcounteren = val; break;
    case 0x320: c->mcountinhibit = val; break;
    case 0x340: c->mscratch = val; break;
    case 0x341: c->mepc = val; break;
    case 0x342: c->mcause = val; break;
    case 0x343: c->mtval = val; break;
    case 0x344:
        /* Only software-writable interrupt bits are writable. */
        c->mip_sw = val & ((1u << 1) | (1u << 5) | (1u << 9));
        break;
    case 0x3a0: case 0x3a1: case 0x3a2: case 0x3a3:
        c->pmpcfg[csr - 0x3a0] = val; break;
    case 0x3b0: case 0x3b1: case 0x3b2: case 0x3b3:
    case 0x3b4: case 0x3b5: case 0x3b6: case 0x3b7:
    case 0x3b8: case 0x3b9: case 0x3ba: case 0x3bb:
    case 0x3bc: case 0x3bd: case 0x3be: case 0x3bf:
        c->pmpaddr[csr - 0x3b0] = val; break;
    case 0xb00: c->mcycle = (c->mcycle & 0xffffffff00000000ULL) | val; break;
    case 0xb02: c->minstret = (c->minstret & 0xffffffff00000000ULL) | val; break;
    case 0xb80: c->mcycle = (c->mcycle & 0x00000000ffffffffULL) | ((uint64_t)val << 32); break;
    case 0xb82: c->minstret = (c->minstret & 0x00000000ffffffffULL) | ((uint64_t)val << 32); break;
    case 0x100: c->sstatus = val; break;
    case 0x104: c->sie = val; break;
    case 0x105: c->stvec = val; break;
    case 0x140: c->sscratch = val; break;
    case 0x141: c->sepc = val; break;
    case 0x142: c->scause = val; break;
    case 0x143: c->stval = val; break;
    case 0x144: break;
    case 0x180: c->satp = val; break;
    default: break;
    }
}

/* ---- instruction execution ---- */

static inline int32_t sext(uint32_t v, int bits)
{
    uint32_t m = 1u << (bits - 1);
    return (int32_t)((v ^ m) - m);
}

static inline uint32_t imm_i(uint32_t insn) { return (uint32_t)sext(insn >> 20, 12); }
static inline uint32_t imm_s(uint32_t insn)
{
    uint32_t v = ((insn >> 25) << 5) | ((insn >> 7) & 0x1fu);
    return (uint32_t)sext(v, 12);
}
static inline uint32_t imm_b(uint32_t insn)
{
    uint32_t v = ((insn >> 31) << 12) | (((insn >> 7) & 1u) << 11) |
                 (((insn >> 25) & 0x3fu) << 5) | (((insn >> 8) & 0xfu) << 1);
    return (uint32_t)sext(v, 13);
}
static inline uint32_t imm_u(uint32_t insn) { return insn & 0xfffff000u; }
static inline uint32_t imm_j(uint32_t insn)
{
    uint32_t v = ((insn >> 31) << 20) | (((insn >> 12) & 0xffu) << 12) |
                 (((insn >> 20) & 1u) << 11) | (((insn >> 21) & 0x3ffu) << 1);
    return (uint32_t)sext(v, 21);
}

static inline void set_rd(CPU *c, uint32_t rd, uint32_t val)
{
    if (rd)
        c->x[rd] = val;
}

static void exec_insn(CPU *c, uint32_t insn, uint32_t pc)
{
    uint32_t opcode = insn & 0x7fu;
    uint32_t rd = (insn >> 7) & 0x1fu;
    uint32_t funct3 = (insn >> 12) & 7u;
    uint32_t rs1 = (insn >> 15) & 0x1fu;
    uint32_t rs2 = (insn >> 20) & 0x1fu;
    uint32_t funct7 = insn >> 25;
    uint32_t next_pc = pc + 4u;

    switch (opcode) {
    case 0x37: /* LUI */
        set_rd(c, rd, imm_u(insn));
        break;
    case 0x17: /* AUIPC */
        set_rd(c, rd, pc + imm_u(insn));
        break;
    case 0x6f: { /* JAL */
        uint32_t target = pc + imm_j(insn);
        set_rd(c, rd, pc + 4u);
        next_pc = target;
        break;
    }
    case 0x67: { /* JALR */
        if (funct3 != 0) { trap(c, pc, CAUSE_ILLEGAL_INSN, insn, false); return; }
        uint32_t target = (c->x[rs1] + imm_i(insn)) & ~1u;
        set_rd(c, rd, pc + 4u);
        next_pc = target;
        break;
    }
    case 0x63: { /* BRANCH */
        uint32_t a = c->x[rs1], b = c->x[rs2];
        bool take = false;
        switch (funct3) {
        case 0: take = (a == b); break;
        case 1: take = (a != b); break;
        case 4: take = ((int32_t)a < (int32_t)b); break;
        case 5: take = ((int32_t)a >= (int32_t)b); break;
        case 6: take = (a < b); break;
        case 7: take = (a >= b); break;
        default: trap(c, pc, CAUSE_ILLEGAL_INSN, insn, false); return;
        }
        if (take)
            next_pc = pc + imm_b(insn);
        break;
    }
    case 0x03: { /* LOAD */
        uint32_t addr = c->x[rs1] + imm_i(insn);
        uint32_t v;
        switch (funct3) {
        case 0: v = (uint32_t)(int32_t)(int8_t)bus_read(c, addr, 1); break;
        case 1: v = (uint32_t)(int32_t)(int16_t)bus_read(c, addr, 2); break;
        case 2: v = bus_read(c, addr, 4); break;
        case 4: v = bus_read(c, addr, 1); break;
        case 5: v = bus_read(c, addr, 2); break;
        default: trap(c, pc, CAUSE_ILLEGAL_INSN, insn, false); return;
        }
        set_rd(c, rd, v);
        break;
    }
    case 0x23: { /* STORE */
        uint32_t addr = c->x[rs1] + imm_s(insn);
        uint32_t v = c->x[rs2];
        switch (funct3) {
        case 0: bus_write(c, addr, 1, v); break;
        case 1: bus_write(c, addr, 2, v); break;
        case 2: bus_write(c, addr, 4, v); break;
        default: trap(c, pc, CAUSE_ILLEGAL_INSN, insn, false); return;
        }
        if (c->reservation_valid && c->reservation_addr == addr)
            c->reservation_valid = false;
        break;
    }
    case 0x13: { /* OP-IMM */
        uint32_t a = c->x[rs1];
        uint32_t imm = imm_i(insn);
        uint32_t shamt = (insn >> 20) & 0x1fu;
        uint32_t res = 0;
        switch (funct3) {
        case 0: res = a + imm; break;
        case 2: res = ((int32_t)a < (int32_t)imm) ? 1u : 0u; break;
        case 3: res = (a < imm) ? 1u : 0u; break;
        case 4: res = a ^ imm; break;
        case 6: res = a | imm; break;
        case 7: res = a & imm; break;
        case 1:
            if (funct7 != 0) { trap(c, pc, CAUSE_ILLEGAL_INSN, insn, false); return; }
            res = a << shamt;
            break;
        case 5:
            if (funct7 == 0)
                res = a >> shamt;
            else if (funct7 == 0x20)
                res = (uint32_t)((int32_t)a >> shamt);
            else { trap(c, pc, CAUSE_ILLEGAL_INSN, insn, false); return; }
            break;
        }
        set_rd(c, rd, res);
        break;
    }
    case 0x33: { /* OP */
        uint32_t a = c->x[rs1], b = c->x[rs2];
        uint32_t res = 0;
        if (funct7 == 0x01) {
            switch (funct3) {
            case 0: res = (uint32_t)((uint64_t)a * b); break;
            case 1: {
                int64_t p = (int64_t)(int32_t)a * (int32_t)b;
                res = (uint32_t)((uint64_t)p >> 32);
                break;
            }
            case 2: {
                int64_t p = (int64_t)(int32_t)a * (int64_t)b;
                res = (uint32_t)((uint64_t)p >> 32);
                break;
            }
            case 3: {
                uint64_t p = (uint64_t)a * b;
                res = (uint32_t)(p >> 32);
                break;
            }
            case 4:
                if (b == 0) res = 0xffffffffu;
                else if ((int32_t)a == INT32_MIN && (int32_t)b == -1) res = (uint32_t)INT32_MIN;
                else res = (uint32_t)((int32_t)a / (int32_t)b);
                break;
            case 5:
                res = (b == 0) ? 0xffffffffu : a / b;
                break;
            case 6:
                if (b == 0) res = a;
                else if ((int32_t)a == INT32_MIN && (int32_t)b == -1) res = 0;
                else res = (uint32_t)((int32_t)a % (int32_t)b);
                break;
            case 7:
                res = (b == 0) ? a : a % b;
                break;
            }
        } else {
            switch (funct3) {
            case 0: res = (funct7 == 0x20) ? (a - b) : (a + b); break;
            case 1: res = a << (b & 31u); break;
            case 2: res = ((int32_t)a < (int32_t)b) ? 1u : 0u; break;
            case 3: res = (a < b) ? 1u : 0u; break;
            case 4: res = a ^ b; break;
            case 5:
                if (funct7 == 0) res = a >> (b & 31u);
                else if (funct7 == 0x20) res = (uint32_t)((int32_t)a >> (b & 31u));
                else { trap(c, pc, CAUSE_ILLEGAL_INSN, insn, false); return; }
                break;
            case 6: res = a | b; break;
            case 7: res = a & b; break;
            default: trap(c, pc, CAUSE_ILLEGAL_INSN, insn, false); return;
            }
        }
        set_rd(c, rd, res);
        break;
    }
    case 0x0f: /* MISC-MEM: FENCE / FENCE.I */
        break;
    case 0x73: { /* SYSTEM */
        if (funct3 == 0) {
            if (insn == 0x00000073u) { /* ECALL */
                trap(c, pc, c->priv == 3 ? CAUSE_ECALL_M : CAUSE_ECALL_U, 0, false);
                return;
            }
            if (insn == 0x00100073u) { /* EBREAK */
                trap(c, pc, CAUSE_BREAKPOINT, pc, false);
                return;
            }
            if (insn == 0x30200073u) { /* MRET */
                if (c->priv < 3) { trap(c, pc, CAUSE_ILLEGAL_INSN, insn, false); return; }
                uint32_t mstatus = c->mstatus;
                uint32_t mpp = (mstatus >> MSTATUS_MPP_SHIFT) & 3u;
                uint32_t mpie = (mstatus & MSTATUS_MPIE) ? 1u : 0u;
                mstatus &= ~MSTATUS_MIE;
                mstatus |= mpie << 3;
                mstatus |= MSTATUS_MPIE;
                mstatus &= ~MSTATUS_MPP_MASK;
                c->mstatus = mstatus;
                c->priv = mpp;
                next_pc = c->mepc;
                break;
            }
            if (insn == 0x10200073u) { /* SRET */
                if (c->priv < 1) { trap(c, pc, CAUSE_ILLEGAL_INSN, insn, false); return; }
                uint32_t sstatus = c->sstatus;
                uint32_t spp = (sstatus >> 8) & 1u;
                uint32_t spie = (sstatus & (1u << 5)) ? 1u : 0u;
                sstatus &= ~(1u << 1);
                sstatus |= spie << 1;
                sstatus |= (1u << 5);
                sstatus &= ~(1u << 8);
                c->sstatus = sstatus;
                c->priv = spp;
                next_pc = c->sepc;
                break;
            }
            if (insn == 0x10500073u) { /* WFI */
                if (!(get_mip(c) & c->mie)) {
                    if (c->mtime < c->mtimecmp && c->mtimecmp != UINT64_MAX)
                        c->mtime = c->mtimecmp;
                    else
                        c->mtime += 1000;
                }
                break;
            }
            /* SFENCE.VMA and other fence-like system instructions. */
            if (funct7 == 0x09) {
                break;
            }
            trap(c, pc, CAUSE_ILLEGAL_INSN, insn, false);
            return;
        }
        uint32_t csr = (insn >> 20) & 0xfffu;
        uint32_t src = (funct3 & 4u) ? rs1 : c->x[rs1];
        if (!csr_accessible(c, csr)) {
            trap(c, pc, CAUSE_ILLEGAL_INSN, insn, false);
            return;
        }
        uint32_t old = csr_read(c, csr);
        bool do_write = true;
        uint32_t nv = old;
        switch (funct3 & 3u) {
        case 1: nv = src; break;
        case 2: nv = old | src; do_write = (src != 0); break;
        case 3: nv = old & ~src; do_write = (src != 0); break;
        default: trap(c, pc, CAUSE_ILLEGAL_INSN, insn, false); return;
        }
        if (do_write)
            csr_write(c, csr, nv);
        set_rd(c, rd, old);
        break;
    }
    case 0x2f: { /* AMO */
        if (funct3 != 2) { trap(c, pc, CAUSE_ILLEGAL_INSN, insn, false); return; }
        uint32_t addr = c->x[rs1];
        uint32_t funct5 = insn >> 27;
        uint32_t old;
        if (funct5 == 0x02) { /* LR.W */
            old = bus_read(c, addr, 4);
            c->reservation_valid = true;
            c->reservation_addr = addr;
            set_rd(c, rd, old);
            break;
        }
        if (funct5 == 0x03) { /* SC.W */
            if (c->reservation_valid && c->reservation_addr == addr) {
                bus_write(c, addr, 4, c->x[rs2]);
                set_rd(c, rd, 0);
            } else {
                set_rd(c, rd, 1);
            }
            c->reservation_valid = false;
            break;
        }
        old = bus_read(c, addr, 4);
        uint32_t b = c->x[rs2];
        uint32_t nv = old;
        switch (funct5) {
        case 0x01: nv = b; break;                 /* AMOSWAP */
        case 0x00: nv = old + b; break;           /* AMOADD */
        case 0x04: nv = old ^ b; break;           /* AMOXOR */
        case 0x0c: nv = old & b; break;           /* AMOAND */
        case 0x08: nv = old | b; break;           /* AMOOR */
        case 0x10: nv = ((int32_t)old < (int32_t)b) ? old : b; break; /* AMOMIN */
        case 0x14: nv = ((int32_t)old > (int32_t)b) ? old : b; break; /* AMOMAX */
        case 0x18: nv = (old < b) ? old : b; break; /* AMOMINU */
        case 0x1c: nv = (old > b) ? old : b; break; /* AMOMAXU */
        default: trap(c, pc, CAUSE_ILLEGAL_INSN, insn, false); return;
        }
        bus_write(c, addr, 4, nv);
        set_rd(c, rd, old);
        break;
    }
    default:
        trap(c, pc, CAUSE_ILLEGAL_INSN, insn, false);
        return;
    }
    c->pc = next_pc;
}

static uint32_t highest_interrupt(uint32_t pending)
{
    if (pending & MIE_MEIE) return 11;
    if (pending & MIE_MSIE) return 3;
    if (pending & MIE_MTIE) return 7;
    return 0;
}

int main(int argc, char **argv)
{
    const char *kernel_path = NULL;
    const char *dtb_path = NULL;
    const char *input_path = NULL;
    uint64_t max_insn = 200000000ULL;

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--max-insn") && i + 1 < argc) {
            max_insn = strtoull(argv[++i], NULL, 0);
        } else if (!strcmp(argv[i], "--input") && i + 1 < argc) {
            input_path = argv[++i];
        } else if (!strcmp(argv[i], "--debug")) {
            debug_trace = true;
        } else if (!kernel_path) {
            kernel_path = argv[i];
        } else if (!dtb_path) {
            dtb_path = argv[i];
        } else {
            fprintf(stderr, "usage: %s kernel.bin dtb [--max-insn N] [--input FILE] [--debug]\n", argv[0]);
            return 2;
        }
    }
    if (!kernel_path || !dtb_path) {
        fprintf(stderr, "usage: %s kernel.bin dtb [--max-insn N] [--input FILE] [--debug]\n", argv[0]);
        return 2;
    }

    ram = calloc(1, RAM_SIZE);
    if (!ram) {
        fprintf(stderr, "out of memory\n");
        return 1;
    }

    FILE *f = fopen(kernel_path, "rb");
    if (!f) { perror(kernel_path); return 1; }
    size_t ksize = fread(ram, 1, RAM_SIZE - 0x200000u, f);
    fclose(f);
    if (ksize == 0) {
        fprintf(stderr, "empty kernel\n");
        return 1;
    }

    f = fopen(dtb_path, "rb");
    if (!f) { perror(dtb_path); return 1; }
    size_t dsize = fread(ram_ptr(DTB_ADDR), 1, 0x100000u, f);
    fclose(f);
    if (dsize == 0) {
        fprintf(stderr, "empty dtb\n");
        return 1;
    }

    if (input_path) {
        f = fopen(input_path, "rb");
        if (f) {
            fseek(f, 0, SEEK_END);
            long sz = ftell(f);
            fseek(f, 0, SEEK_SET);
            if (sz > 0) {
                char *buf = malloc((size_t)sz);
                if (buf) {
                    input_len = fread(buf, 1, (size_t)sz, f);
                    input_data = buf;
                }
            }
            fclose(f);
        }
    }

    memset(&cpu, 0, sizeof(cpu));
    cpu.pc = RAM_BASE;
    cpu.priv = 3;
    cpu.mtimecmp = UINT64_MAX;
    cpu.x[10] = 0;          /* a0 = hartid */
    cpu.x[11] = DTB_ADDR;   /* a1 = DTB */
    cpu.x[12] = 0;          /* a2 = 0 */
    uart_feed_rx();

    uint64_t steps = 0;
    while (steps < max_insn) {
        /* Poll scripted console input while the guest is idle in WFI. */
        uart_feed_rx();
        /* Interrupts are taken between instructions. */
        uint32_t pending = get_mip(&cpu) & cpu.mie;
        if (pending && ((cpu.mstatus & MSTATUS_MIE) || cpu.priv < 3)) {
            uint32_t cause = highest_interrupt(pending);
            if (cause) {
                trap(&cpu, cpu.pc, cause, 0, true);
                continue;
            }
        }

        uint32_t pc = cpu.pc;
        if (pc & 3u) {
            trap(&cpu, pc, CAUSE_MISALIGNED_FETCH, pc, false);
            continue;
        }
        uint32_t insn;
        if (!fetch32(pc, &insn)) {
            trap(&cpu, pc, CAUSE_INSTRUCTION_FAULT, pc, false);
            continue;
        }

        cpu.pc = pc + 4u;
        exec_insn(&cpu, insn, pc);
        if (!(cpu.mcountinhibit & 1u))
            cpu.mcycle++;
        if (!(cpu.mcountinhibit & 4u))
            cpu.minstret++;
        cpu.mtime++;
        steps++;
    }

    fflush(stdout);
    fprintf(stderr, "[rv32sim] stopped after %llu instructions, pc=%08x priv=%u mtime=%llu\n",
            (unsigned long long)steps, cpu.pc, cpu.priv,
            (unsigned long long)cpu.mtime);
    return 0;
}
