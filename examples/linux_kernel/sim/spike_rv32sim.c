/*
 * spike_rv32sim.c - freestanding RV32IMA machine for booting the minimal
 * nommu Linux kernel, written in the C subset accepted by bfvmn.
 *
 * Machine model:
 *   - RV32IMA + Zicsr, M/S/U privilege, traps and interrupts
 *   - 4 MiB RAM at 0x80000000, kernel at RAM_BASE, DTB at 0x80200000
 *   - CLINT (0x02000000), PLIC (0x0c000000), 8250 UART (0x10000000, IRQ 10)
 *   - a0 = 0, a1 = DTB_ADDR, a2 = 0, entry 0x80000000 in M-mode
 *
 * BF build (without SPIKE_HOST):
 *   Without --linux-syscalls, the guest image is read from the BF input
 *   stream as ASCII hex: 8 hex digits with the kernel length in
 *   little-endian byte order, then the kernel bytes, then the DTB bytes
 *   until EOF (vm_getbyte returns 0).
 *   With --linux-syscalls (BFVMN_LINUX_SYSCALLS), kernel and DTB are read
 *   directly from SPIKE_KERNEL_PATH and SPIKE_DTB_PATH with openat/read;
 *   the default paths are relative to the repository root.
 *   Load and guest progress lines are written through vm_putbyte() (or
 *   Linux write(1)), prefixed with "spike: ".
 *   Console input is enabled after ash writes its first "# " prompt. The host
 *   build polls the terminal or an optional input file, while the BF build
 *   receives bytes through the Linux syscall transport.
 *   Between timer deadlines, counters are committed in batches. MMIO
 *   and SYSTEM instructions synchronize before observing machine state.
 *   UART THR writes call vm_putbyte(). The simulation runs until the guest
 *   writes the structured exit mailbox, unless an explicit host diagnostic
 *   instruction limit is supplied.
 *
 * Host build (-DSPIKE_HOST):
 *   gcc -O2 -DSPIKE_HOST spike_rv32sim.c -o spike_rv32sim_host
 *   spike_rv32sim_host kernel.bin dtb [--interactive] [--input FILE]
 *       [--max-steps N] [--progress-steps N | --no-progress]
 *   spike_rv32sim_host --hex spike_input.hex [--interactive] [--input FILE]
 *       [--max-steps N] [--progress-steps N | --no-progress]
 *   Guest UART output goes to stdout; diagnostics go to stderr.
 *   The BF Linux-syscall build accepts the progress options as guest arguments
 *   after `--`; the default interval is SPIKE_PROGRESS_STEPS.
 *
 * All 64-bit state is kept as low/high 32-bit word pairs because the bfvmn
 * subset has no 64-bit integer types.
 */

/* Keep long dispatch chains as branches: jump tables would add .rodata and
 * force every dispatch through the dynamic load/jump services. */
#pragma GCC optimize("no-jump-tables")

#ifdef SPIKE_HOST
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <conio.h>
#include <io.h>
#else
#include <errno.h>
#include <fcntl.h>
#include <sys/select.h>
#include <termios.h>
#include <unistd.h>
#endif

/* Host input is a hex stream file; EOF is reported as 0 like the BF VM. */
static FILE *host_hex_file;
static unsigned char *host_input_data;
static unsigned int host_input_len;
static unsigned int host_input_pos;
static unsigned int host_input_eof;
#ifndef _WIN32
static int host_stdin_flags = -1;
static struct termios host_stdin_termios;
static int host_stdin_termios_saved;
#endif

static int vm_getbyte(void) {
    int c;
    if (!host_hex_file)
        return 0;
    c = fgetc(host_hex_file);
    return (c == EOF) ? 0 : c;
}

static void vm_putbyte(int byte) {
    unsigned char ch = (unsigned char)byte;
    fputc(ch, stdout);
    if (ch == '\n')
        fflush(stdout);
}

/* Put the host terminal in a byte-at-a-time, no-echo mode. The guest tty
 * remains responsible for canonical input, echo and signal handling, so a
 * command is displayed exactly once and Ctrl-C reaches the guest shell. */
static void host_prepare_stdin(void) {
#ifdef _WIN32
    /* _getch() already bypasses console echo and waits for individual keys. */
#else
    int flags = fcntl(STDIN_FILENO, F_GETFL, 0);
    if (flags >= 0) {
        host_stdin_flags = flags;
        fcntl(STDIN_FILENO, F_SETFL, flags | O_NONBLOCK);
    }
    if (tcgetattr(STDIN_FILENO, &host_stdin_termios) == 0) {
        struct termios raw = host_stdin_termios;
        raw.c_lflag &= (tcflag_t)~(ICANON | ECHO | ISIG);
        raw.c_iflag &= (tcflag_t)~(IXON | ICRNL);
        raw.c_cc[VMIN] = 0;
        raw.c_cc[VTIME] = 0;
        if (tcsetattr(STDIN_FILENO, TCSANOW, &raw) == 0)
            host_stdin_termios_saved = 1;
    }
#endif
}

static void host_restore_stdin(void) {
#ifndef _WIN32
    if (host_stdin_termios_saved)
        tcsetattr(STDIN_FILENO, TCSANOW, &host_stdin_termios);
    if (host_stdin_flags >= 0)
        fcntl(STDIN_FILENO, F_SETFL, host_stdin_flags);
#endif
}

static int host_read_stdin(unsigned char *byte) {
#ifdef _WIN32
    int fd = _fileno(stdin);
    if (_isatty(fd)) {
        int c;
        if (!_kbhit())
            return 0;
        c = _getch();
        if (c == 0 || c == 0xe0) {
            if (_kbhit())
                (void)_getch();
            return 0;
        }
        /* Windows returns BS (0x08) for Backspace; the guest tty's default
         * VERASE is DEL (0x7f). */
        if (c == 0x08)
            c = 0x7f;
        *byte = (unsigned char)c;
        return 1;
    }
    return _read(fd, byte, 1) == 1;
#else
    fd_set readfds;
    struct timeval timeout;
    ssize_t n;
    FD_ZERO(&readfds);
    FD_SET(STDIN_FILENO, &readfds);
    timeout.tv_sec = 0;
    timeout.tv_usec = 0;
    if (select(STDIN_FILENO + 1, &readfds, NULL, NULL, &timeout) <= 0)
        return 0;
    n = read(STDIN_FILENO, byte, 1);
    if (n == 1)
        return 1;
    if (n == 0 || (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK))
        host_input_eof = 1u;
    return 0;
#endif
}
#else
#include "../../vm_stdio.h"
#endif

#include "exit_protocol.h"

#ifndef SPIKE_KERNEL_PATH
#define SPIKE_KERNEL_PATH "examples/linux_kernel/build/phase0/vmlinux.sim.bin"
#endif
#ifndef SPIKE_DTB_PATH
#define SPIKE_DTB_PATH "examples/linux_kernel/build/phase0/virt4m.dtb"
#endif

#ifndef SPIKE_PROGRESS_STEPS
#ifdef SPIKE_HOST
#define SPIKE_PROGRESS_STEPS 10000000u
#else
#define SPIKE_PROGRESS_STEPS 10000u
#endif
#endif
/* Zero disables periodic "spike: guest steps=" reports. */
static unsigned int spike_progress_steps = SPIKE_PROGRESS_STEPS;
#define SPIKE_INPUT_POLL_STEPS 100000u

#define RAM_BASE 0x80000000u
#define RAM_SIZE (4u * 1024u * 1024u)
#define DTB_ADDR (RAM_BASE + RAM_SIZE - 0x200000u)

#define SPIKE_STOP_NONE 0u
#define SPIKE_STOP_PANIC 1u
#define SPIKE_STOP_POWERDOWN 2u
#define SPIKE_STOP_HALTED 3u
#define SPIKE_STOP_LIMIT 4u
#define SPIKE_STOP_REBOOT 5u

/* ---- progress logging ---- */

static char spike_log_buf[256];
static unsigned int spike_log_len;

static void spike_log_reset(void) {
    spike_log_len = 0u;
}

static void spike_log_char(int c) {
    if (spike_log_len + 1u < (unsigned int)sizeof(spike_log_buf))
        spike_log_buf[spike_log_len++] = (char)c;
}

static void spike_log_str(const char *s) {
    while (*s)
        spike_log_char(*s++);
}

static void spike_log_dec(unsigned int value) {
    static const unsigned int powers[] = {
        1000000000u, 100000000u, 10000000u, 1000000u,
        100000u, 10000u, 1000u, 100u, 10u, 1u
    };
    int i;
    int started = 0;
    for (i = 0; i < 10; ++i) {
        unsigned int digit = 0u;
        while (value >= powers[i]) {
            value -= powers[i];
            ++digit;
        }
        if (digit || started || i == 9) {
            spike_log_char('0' + (int)digit);
            started = 1;
        }
    }
}

static void spike_log_hex32(unsigned int value) {
    static const char hex[] = "0123456789abcdef";
    int shift;
    for (shift = 28; shift >= 0; shift -= 4)
        spike_log_char(hex[(value >> shift) & 15u]);
}

static void spike_log_flush(void) {
    spike_log_char('\n');
#ifdef SPIKE_HOST
    spike_log_buf[spike_log_len] = '\0';
    fputs(spike_log_buf, stderr);
    fflush(stderr);
#elif defined(BFVMN_LINUX_SYSCALLS) && BFVMN_LINUX_SYSCALLS
    linux_write(1, spike_log_buf, spike_log_len);
#else
    {
        unsigned int i;
        for (i = 0u; i < spike_log_len; i++)
            vm_putbyte((unsigned char)spike_log_buf[i]);
    }
#endif
    spike_log_len = 0u;
}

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

#define CAUSE_MISALIGNED_FETCH 0u
#define CAUSE_INSTRUCTION_FAULT 1u
#define CAUSE_ILLEGAL_INSN 2u
#define CAUSE_BREAKPOINT 3u
#define CAUSE_ECALL_U 8u
#define CAUSE_ECALL_M 11u

/* Small CPU state first; guest_ram is the only large .bss array. */
static unsigned int regs[32];
static unsigned int pc;  /* Entry and stop PC. run_guest keeps the live PC local. */
static unsigned int priv;

static unsigned int mstatus;
static unsigned int mie;
static unsigned int mip_sw;
static unsigned int mtvec;
static unsigned int mscratch;
static unsigned int mepc;
static unsigned int mcause;
static unsigned int mtval;
static unsigned int mcounteren;
static unsigned int mcountinhibit;
static unsigned int pmpcfg[4];
static unsigned int pmpaddr[16];

static unsigned int sstatus;
static unsigned int sie;
static unsigned int stvec;
static unsigned int sscratch;
static unsigned int sepc;
static unsigned int scause;
static unsigned int stval;
static unsigned int satp;

static unsigned int mcycle_lo;
static unsigned int mcycle_hi;
static unsigned int minstret_lo;
static unsigned int minstret_hi;
static unsigned int mtime_lo;
static unsigned int mtime_hi;
static unsigned int mtimecmp_lo;
static unsigned int mtimecmp_hi;
static unsigned int msip;

/* Between device/CSR accesses, each enabled counter advances by exactly
 * one per guest instruction. guest_steps counts committed instructions.
 * The hot loop only decrements ticks_left, even for a long batch. */
static unsigned int guest_steps;
static unsigned int batch_size;
static unsigned int ticks_left;

static unsigned int reservation_valid;
static unsigned int reservation_addr;

static unsigned int uart_ier;
static unsigned int uart_lcr;
static unsigned int uart_mcr;
static unsigned int uart_scr;
static unsigned int uart_dll;
static unsigned int uart_dlm;
static unsigned int uart_rx_pending;
static unsigned int uart_thre_pending;
static unsigned int uart_rx_byte;
static unsigned int uart_input_armed;
static unsigned int uart_boot_match;
static unsigned int uart_boot_seen;
static unsigned int uart_prompt_pending;
static unsigned int stop_reason;
static unsigned int stop_code;
static unsigned int stop_mmio_addr;

static unsigned int plic_prio[96];
static unsigned int plic_enable[2][32];
static unsigned int plic_claimed[2][3];
static unsigned int plic_threshold[2];
static unsigned int plic_ext_pending;

#ifdef SPIKE_HOST
static void uart_feed_rx(void);
#elif defined(BFVMN_LINUX_SYSCALLS) && BFVMN_LINUX_SYSCALLS
static unsigned char uart_input_byte;
static unsigned int uart_input_eof;
static void uart_feed_rx(void);
#endif

/* 4 MiB guest RAM stored as 32-bit words so aligned fetches and input
 * loading touch one indexed cell instead of four byte accesses. */
static unsigned int guest_ram[RAM_SIZE / 4u];

static void plic_update(void);
static void uart_update(void);

/* ---- small helpers ---- */

static int sext12(unsigned int v) {
    return (int)(v << 20) >> 20;
}

static unsigned int mulhu32(unsigned int a, unsigned int b) {
    unsigned int al = a & 0xffffu;
    unsigned int ah = a >> 16;
    unsigned int bl = b & 0xffffu;
    unsigned int bh = b >> 16;
    unsigned int p0 = al * bl;
    unsigned int p1 = al * bh;
    unsigned int p2 = ah * bl;
    unsigned int p3 = ah * bh;
    unsigned int mid = (p0 >> 16) + (p1 & 0xffffu) + (p2 & 0xffffu);
    return p3 + (p1 >> 16) + (p2 >> 16) + (mid >> 16);
}

static int in_ram(unsigned int addr, unsigned int size) {
    /* Unsigned subtraction also rejects addresses below RAM_BASE. */
    return addr - RAM_BASE <= RAM_SIZE - size;
}

static unsigned int ram_read8(unsigned int off) {
    return (guest_ram[off >> 2] >> ((off & 3u) * 8u)) & 0xffu;
}

static void ram_write8(unsigned int off, unsigned int val) {
    unsigned int wi = off >> 2;
    unsigned int sh = (off & 3u) * 8u;
    unsigned int w = guest_ram[wi];
    w = (w & ~(0xffu << sh)) | ((val & 0xffu) << sh);
    guest_ram[wi] = w;
}

static unsigned int ram_read(unsigned int off, unsigned int size) {
    unsigned int v;
    unsigned int i;
    if (size == 4u && (off & 3u) == 0u)
        return guest_ram[off >> 2];
    if (size == 2u && (off & 1u) == 0u) {
        v = guest_ram[off >> 2] >> ((off & 2u) * 8u);
        return v & 0xffffu;
    }
    v = 0u;
    for (i = 0u; i < size; i++)
        v |= ram_read8(off + i) << (i * 8u);
    return v;
}

static void ram_write(unsigned int off, unsigned int size, unsigned int val) {
    unsigned int wi;
    unsigned int sh;
    unsigned int w;
    if (size == 4u && (off & 3u) == 0u) {
        guest_ram[off >> 2] = val;
        return;
    }
    if (size == 2u && (off & 1u) == 0u) {
        wi = off >> 2;
        sh = (off & 2u) * 8u;
        w = guest_ram[wi];
        w = (w & ~(0xffffu << sh)) | ((val & 0xffffu) << sh);
        guest_ram[wi] = w;
        return;
    }
    if (size == 1u) {
        ram_write8(off, val);
        return;
    }
    ram_write8(off, val);
    ram_write8(off + 1u, val >> 8);
    if (size >= 4u) {
        ram_write8(off + 2u, val >> 16);
        ram_write8(off + 3u, val >> 24);
    }
}

/* ---- CLINT timer helpers ---- */

/* Commit instructions preceding the current one. A device or CSR access
 * may change interrupt eligibility, the clock, or counter inhibition, so
 * re-evaluate the deadline before fetching another instruction. */
static void sync_counters(void) {
    unsigned int ticks = batch_size - ticks_left;
    guest_steps += ticks;
    /* The current instruction is still to retire. Multiple MMIO accesses
     * in that same instruction see zero further elapsed ticks. */
    batch_size = 1u;
    ticks_left = 1u;
    if (!(mcountinhibit & 1u)) {
        mcycle_lo += ticks;
        if (mcycle_lo < ticks)
            mcycle_hi++;
    }
    if (!(mcountinhibit & 4u)) {
        minstret_lo += ticks;
        if (minstret_lo < ticks)
            minstret_hi++;
    }
    mtime_lo += ticks;
    if (mtime_lo < ticks)
        mtime_hi++;
}

/* limit is the next progress report or the end of the execution budget. */
static void schedule_check(unsigned int limit) {
    unsigned int ticks = limit - guest_steps;
    /* Recheck on low-word rollover, including a full 64-bit wrap. */
    if (mtime_lo && 0u - mtime_lo < ticks)
        ticks = 0u - mtime_lo;
    if (mtime_hi == mtimecmp_hi && mtime_lo < mtimecmp_lo &&
        mtimecmp_lo - mtime_lo < ticks)
        ticks = mtimecmp_lo - mtime_lo;
    batch_size = ticks;
    ticks_left = ticks;
}

static int timer_pending(void) {
    if (mtime_hi != mtimecmp_hi)
        return mtime_hi > mtimecmp_hi;
    return mtime_lo >= mtimecmp_lo;
}

static int mtime_lt_mtimecmp(void) {
    if (mtime_hi != mtimecmp_hi)
        return mtime_hi < mtimecmp_hi;
    return mtime_lo < mtimecmp_lo;
}

static unsigned int get_mip(void) {
    unsigned int mip = mip_sw;
    if (timer_pending())
        mip |= MIP_MTIP;
    if (plic_ext_pending)
        mip |= MIP_MEIP;
    if (msip)
        mip |= MIP_MSIP;
    return mip;
}

/* ---- PLIC ---- */

static int uart_irq_line(void) {
    if (uart_rx_pending && (uart_ier & 1u))
        return 1;
    if (uart_thre_pending && (uart_ier & 2u))
        return 1;
    return 0;
}

/* UART is the only wired source. Its bit is in the first word of both
 * contexts, so a priority scan cannot select any other interrupt. */
static int plic_deliverable(unsigned int ctx) {
    unsigned int mask = 1u << UART_IRQ;
    return (plic_enable[ctx][0] & mask) && !(plic_claimed[ctx][0] & mask) &&
           plic_prio[UART_IRQ] > plic_threshold[ctx];
}

static unsigned int plic_claim(unsigned int ctx) {
    if (ctx > 1u || !uart_irq_line() || !plic_deliverable(ctx))
        return 0u;
    plic_claimed[ctx][0] |= 1u << UART_IRQ;
    return UART_IRQ;
}

static void plic_complete(unsigned int ctx, unsigned int irq) {
    unsigned int word;
    unsigned int bit;
    if (ctx > 1u || irq == 0u || irq >= 96u)
        return;
    word = irq >> 5;
    bit = 1u << (irq & 31u);
    plic_claimed[ctx][word] &= ~bit;
    plic_update();
}

static void plic_update(void) {
    plic_ext_pending = uart_irq_line() &&
                       (plic_deliverable(0u) || plic_deliverable(1u));
}

static unsigned int plic_read32(unsigned int addr) {
    unsigned int off = addr - PLIC_BASE;
    if (off < 0x1000u) {
        unsigned int irq = off >> 2;
        if (irq < 96u)
            return plic_prio[irq];
        return 0;
    }
    if (off >= 0x1000u && off < 0x1080u) {
        unsigned int word = (off - 0x1000u) >> 2;
        return word == 0u && uart_irq_line() ? 1u << UART_IRQ : 0u;
    }
    if (off >= 0x2000u && off < 0x4000u) {
        unsigned int rel = off - 0x2000u;
        unsigned int ctx = rel >> 7;
        unsigned int word = (rel & 0x7fu) >> 2;
        if (ctx < 2u && word < 32u)
            return plic_enable[ctx][word];
        return 0;
    }
    if (off >= 0x200000u) {
        unsigned int rel = off - 0x200000u;
        unsigned int ctx = rel >> 12;
        unsigned int reg = rel & 0xfffu;
        if (ctx > 1u)
            return 0;
        if (reg == 0u)
            return plic_threshold[ctx];
        if (reg == 4u)
            return plic_claim(ctx);
        return 0;
    }
    return 0;
}

static void plic_write32(unsigned int addr, unsigned int val) {
    unsigned int off = addr - PLIC_BASE;
    if (off < 0x1000u) {
        unsigned int irq = off >> 2;
        if (irq < 96u)
            plic_prio[irq] = val & 7u;
        plic_update();
        return;
    }
    if (off >= 0x2000u && off < 0x4000u) {
        unsigned int rel = off - 0x2000u;
        unsigned int ctx = rel >> 7;
        unsigned int word = (rel & 0x7fu) >> 2;
        if (ctx < 2u && word < 32u)
            plic_enable[ctx][word] = val;
        plic_update();
        return;
    }
    if (off >= 0x200000u) {
        unsigned int rel = off - 0x200000u;
        unsigned int ctx = rel >> 12;
        unsigned int reg = rel & 0xfffu;
        if (ctx > 1u)
            return;
        if (reg == 0u) {
            plic_threshold[ctx] = val & 7u;
            plic_update();
        } else if (reg == 4u) {
            plic_complete(ctx, val);
        }
    }
}

/* ---- 8250 UART ---- */

/* Arm scripted input only after ash has printed its first prompt. */
static void uart_note_tx(unsigned int ch) {
    static const char marker[] = "built-in shell (ash)";
    unsigned int marker_len = (unsigned int)(sizeof(marker) - 1u);
    if (uart_input_armed)
        return;
    if (!uart_boot_seen) {
        if (ch == (unsigned int)(unsigned char)marker[uart_boot_match])
            uart_boot_match++;
        else
            uart_boot_match = (ch == (unsigned int)(unsigned char)marker[0]) ? 1u : 0u;
        if (uart_boot_match == marker_len)
            uart_boot_seen = 1u;
    } else if (uart_prompt_pending) {
        /* Ash writes '# ' immediately before it starts reading a line.
         * Delay scripted input until that prompt so /init replacement and
         * tty setup cannot consume the first bytes of a command. */
        if (ch == (unsigned int)' ')
            uart_input_armed = 1u;
        uart_prompt_pending = 0u;
    } else if (ch == (unsigned int)'#') {
        uart_prompt_pending = 1u;
    }
}

/* Preserve the first guest-visible termination event.  A panic path can
 * print additional messages or reach a poweroff path after notifying us, and
 * the first mailbox write is the state that identifies the guest action. */
static void record_stop(unsigned int reason, unsigned int code,
                        unsigned int addr) {
    if (!stop_reason) {
        stop_reason = reason;
        stop_code = code;
        stop_mmio_addr = addr;
    }
}

static void uart_feed_rx(void) {
    unsigned int irq_bit = 1u << (UART_IRQ % 32u);
    /* Keep one byte in flight until the PLIC claim has been completed. */
    if (plic_claimed[0][UART_IRQ / 32u] & irq_bit)
        return;
#ifdef SPIKE_HOST
    if (uart_input_armed && !uart_rx_pending && host_input_data &&
        host_input_pos < host_input_len) {
        uart_rx_byte = host_input_data[host_input_pos++];
        uart_rx_pending = 1u;
    } else if (uart_input_armed && !uart_rx_pending && !host_input_eof) {
        unsigned char byte;
        if (host_read_stdin(&byte)) {
            uart_rx_byte = byte;
            uart_rx_pending = 1u;
        }
    }
#elif defined(BFVMN_LINUX_SYSCALLS) && BFVMN_LINUX_SYSCALLS
    if (uart_input_armed && !uart_rx_pending && !uart_input_eof) {
        long n = linux_read(0, &uart_input_byte, 1);
        if (n == 1) {
            /* Some terminals send BS (0x08) for Backspace; the guest tty's
             * default VERASE is DEL (0x7f). Translate only inside this
             * simulator so other bfr programs see the raw byte. */
            if (uart_input_byte == 0x08u)
                uart_input_byte = 0x7fu;
            uart_rx_byte = uart_input_byte;
            uart_rx_pending = 1u;
        } else if (n == 0) {
            uart_input_eof = 1u;
        }
    }
#endif
}

static void uart_update(void) {
    uart_feed_rx();
    plic_update();
}

static unsigned int uart_read8(unsigned int off) {
    if (uart_lcr & 0x80u) {
        if (off == 0u)
            return uart_dll & 0xffu;
        if (off == 1u)
            return uart_dlm & 0xffu;
    }
    if (off == 0u) {
        unsigned int v = uart_rx_pending ? uart_rx_byte : 0u;
        uart_rx_pending = 0u;
        plic_update();
        return v;
    }
    if (off == 1u)
        return uart_ier & 0xffu;
    if (off == 2u) {
        unsigned int iir = 0x01u;
        if (uart_rx_pending && (uart_ier & 1u)) {
            iir = 0x04u;
        } else if (uart_thre_pending && (uart_ier & 2u)) {
            iir = 0x02u;
            uart_thre_pending = 0u;
            uart_update();
        }
        return iir;
    }
    if (off == 3u)
        return uart_lcr & 0xffu;
    if (off == 4u)
        return uart_mcr & 0xffu;
    if (off == 5u)
        return 0x60u | (uart_rx_pending ? 1u : 0u);
    if (off == 6u)
        return 0x20u;
    if (off == 7u)
        return uart_scr & 0xffu;
    return 0;
}

static void uart_write8(unsigned int off, unsigned int val) {
    unsigned int ch = val & 0xffu;
    if (uart_lcr & 0x80u) {
        if (off == 0u) {
            uart_dll = ch;
            return;
        }
        if (off == 1u) {
            uart_dlm = ch;
            return;
        }
    }
    if (off == 0u) {
        uart_note_tx(ch);
        vm_putbyte((int)ch);
#ifdef SPIKE_HOST
        /* The ash prompt has no newline. Make it visible before polling the
         * terminal for the first command byte. */
        if (uart_input_armed && ch == (unsigned int)' ')
            fflush(stdout);
#endif
        uart_thre_pending = (uart_ier & 2u) ? 1u : 0u;
    } else if (off == 1u) {
        uart_ier = ch;
        uart_thre_pending = (ch & 2u) ? 1u : 0u;
    } else if (off == 2u) {
        /* FCR: the model has no real FIFO. */
    } else if (off == 3u) {
        uart_lcr = ch;
    } else if (off == 4u) {
        uart_mcr = ch;
    } else if (off == 7u) {
        uart_scr = ch;
    }
    uart_update();
}

/* ---- bus ---- */

static unsigned int mmio_read(unsigned int addr, unsigned int size) {
    sync_counters();
    if (addr >= CLINT_BASE && addr - CLINT_BASE <= CLINT_SIZE - size) {
        unsigned int off = addr - CLINT_BASE;
        if (size != 4u)
            return 0;
        if (off == 0x0000u)
            return msip;
        if (off == 0x4000u)
            return mtimecmp_lo;
        if (off == 0x4004u)
            return mtimecmp_hi;
        if (off == 0xbff8u)
            return mtime_lo;
        if (off == 0xbffcu)
            return mtime_hi;
        return 0;
    }
    if (addr >= PLIC_BASE && addr - PLIC_BASE <= PLIC_SIZE - size) {
        if (size == 4u)
            return plic_read32(addr);
        return 0;
    }
    if (addr >= UART_BASE && addr - UART_BASE <= UART_SIZE - size) {
        if (size == 1u)
            return uart_read8(addr - UART_BASE);
        return 0;
    }
    return 0;
}

static void mmio_write(unsigned int addr, unsigned int size, unsigned int val) {
    sync_counters();
    if (addr >= CLINT_BASE && addr - CLINT_BASE <= CLINT_SIZE - size) {
        unsigned int off = addr - CLINT_BASE;
        if (size != 4u)
            return;
        if (off == 0x0000u)
            msip = val & 1u;
        else if (off == 0x4000u)
            mtimecmp_lo = val;
        else if (off == 0x4004u)
            mtimecmp_hi = val;
        else if (off == 0xbff8u)
            mtime_lo = val;
        else if (off == 0xbffcu)
            mtime_hi = val;
        return;
    }
    if (addr >= PLIC_BASE && addr - PLIC_BASE <= PLIC_SIZE - size) {
        if (size == 4u)
            plic_write32(addr, val);
        return;
    }
    if (addr >= UART_BASE && addr - UART_BASE <= UART_SIZE - size) {
        if (size == 1u)
            uart_write8(addr - UART_BASE, val);
        return;
    }
    if (size == 4u && addr >= BFVMN_TEST_BASE &&
        addr - BFVMN_TEST_BASE < BFVMN_TEST_SIZE) {
        if (addr == BFVMN_TEST_BASE && val == BFVMN_TEST_POWEROFF)
            record_stop(SPIKE_STOP_POWERDOWN, val, addr);
        else if (addr == BFVMN_TEST_BASE && val == BFVMN_TEST_REBOOT)
            record_stop(SPIKE_STOP_REBOOT, val, addr);
        else if (addr == BFVMN_TEST_BASE + BFVMN_EXIT_OFFSET &&
                 val == BFVMN_EXIT_PANIC)
            record_stop(SPIKE_STOP_PANIC, val, addr);
        else if (addr == BFVMN_TEST_BASE + BFVMN_EXIT_OFFSET &&
                 val == BFVMN_EXIT_HALTED)
            record_stop(SPIKE_STOP_HALTED, val, addr);
        return;
    }
}

static unsigned int bus_read(unsigned int addr, unsigned int size) {
    if (in_ram(addr, size))
        return ram_read(addr - RAM_BASE, size);
    return mmio_read(addr, size);
}

static void bus_write(unsigned int addr, unsigned int size, unsigned int val) {
    if (in_ram(addr, size)) {
        ram_write(addr - RAM_BASE, size, val);
        return;
    }
    mmio_write(addr, size, val);
}

/* ---- CSRs ---- */

static unsigned int csr_read(unsigned int csr) {
    if (csr == 0x300u)
        return mstatus;
    if (csr == 0x301u)
        return 0x40141101u; /* RV32 IMA + S/U, MXL=1 */
    if (csr == 0x304u)
        return mie;
    if (csr == 0x305u)
        return mtvec;
    if (csr == 0x306u)
        return mcounteren;
    if (csr == 0x320u)
        return mcountinhibit;
    if (csr == 0x340u)
        return mscratch;
    if (csr == 0x341u)
        return mepc;
    if (csr == 0x342u)
        return mcause;
    if (csr == 0x343u)
        return mtval;
    if (csr == 0x344u)
        return get_mip();
    if (csr >= 0x3a0u && csr <= 0x3a3u)
        return pmpcfg[csr - 0x3a0u];
    if (csr >= 0x3b0u && csr <= 0x3bfu)
        return pmpaddr[csr - 0x3b0u];
    if (csr == 0xf11u || csr == 0xf12u || csr == 0xf13u ||
        csr == 0xf14u || csr == 0xf15u)
        return 0;
    if (csr == 0xb00u)
        return mcycle_lo;
    if (csr == 0xb02u)
        return minstret_lo;
    if (csr == 0xb80u)
        return mcycle_hi;
    if (csr == 0xb82u)
        return minstret_hi;
    if (csr == 0xc00u)
        return mcycle_lo;
    if (csr == 0xc01u)
        return mtime_lo;
    if (csr == 0xc02u)
        return minstret_lo;
    if (csr == 0xc80u)
        return mcycle_hi;
    if (csr == 0xc81u)
        return mtime_hi;
    if (csr == 0xc82u)
        return minstret_hi;
    if (csr == 0x100u)
        return sstatus;
    if (csr == 0x104u)
        return sie;
    if (csr == 0x105u)
        return stvec;
    if (csr == 0x140u)
        return sscratch;
    if (csr == 0x141u)
        return sepc;
    if (csr == 0x142u)
        return scause;
    if (csr == 0x143u)
        return stval;
    if (csr == 0x144u)
        return get_mip() & sie;
    if (csr == 0x180u)
        return satp;
    return 0;
}

static void csr_write(unsigned int csr, unsigned int val) {
    if (csr == 0x300u) {
        mstatus = val;
        return;
    }
    if (csr == 0x301u)
        return; /* misa read-only */
    if (csr == 0x304u) {
        mie = val;
        return;
    }
    if (csr == 0x305u) {
        mtvec = val;
        return;
    }
    if (csr == 0x306u) {
        mcounteren = val;
        return;
    }
    if (csr == 0x320u) {
        mcountinhibit = val;
        return;
    }
    if (csr == 0x340u) {
        mscratch = val;
        return;
    }
    if (csr == 0x341u) {
        mepc = val;
        return;
    }
    if (csr == 0x342u) {
        mcause = val;
        return;
    }
    if (csr == 0x343u) {
        mtval = val;
        return;
    }
    if (csr == 0x344u) {
        /* Only software-writable interrupt bits are writable. */
        mip_sw = val & 0x222u;
        return;
    }
    if (csr >= 0x3a0u && csr <= 0x3a3u) {
        pmpcfg[csr - 0x3a0u] = val;
        return;
    }
    if (csr >= 0x3b0u && csr <= 0x3bfu) {
        pmpaddr[csr - 0x3b0u] = val;
        return;
    }
    if (csr == 0xb00u) {
        mcycle_lo = val;
        return;
    }
    if (csr == 0xb02u) {
        minstret_lo = val;
        return;
    }
    if (csr == 0xb80u) {
        mcycle_hi = val;
        return;
    }
    if (csr == 0xb82u) {
        minstret_hi = val;
        return;
    }
    if (csr == 0x100u) {
        sstatus = val;
        return;
    }
    if (csr == 0x104u) {
        sie = val;
        return;
    }
    if (csr == 0x105u) {
        stvec = val;
        return;
    }
    if (csr == 0x140u) {
        sscratch = val;
        return;
    }
    if (csr == 0x141u) {
        sepc = val;
        return;
    }
    if (csr == 0x142u) {
        scause = val;
        return;
    }
    if (csr == 0x143u) {
        stval = val;
        return;
    }
    if (csr == 0x180u) {
        satp = val;
        return;
    }
}

/* ---- traps ---- */

/* Trap entry disables M-mode interrupts. Only a SYSTEM instruction can
 * enable them again, and it synchronizes counters before changing state. */
static unsigned int trap(unsigned int epc, unsigned int cause, unsigned int tval,
                         int interrupt) {
    unsigned int old_mie;
    mepc = epc;
    mcause = (interrupt ? 0x80000000u : 0u) | cause;
    mtval = tval;
    old_mie = (mstatus & MSTATUS_MIE) ? 1u : 0u;
    mstatus &= ~(MSTATUS_MIE | MSTATUS_MPIE);
    mstatus |= old_mie << 7;
    mstatus &= ~MSTATUS_MPP_MASK;
    mstatus |= (priv & 3u) << MSTATUS_MPP_SHIFT;
    priv = 3u;
    reservation_valid = 0u;
    if (interrupt && (mtvec & 3u) == 1u)
        return (mtvec & ~3u) + 4u * cause;
    return mtvec & ~3u;
}

/* ---- instruction execution ---- */

static void set_rd(unsigned int rd, unsigned int val) {
    if (rd)
        regs[rd] = val;
}

static unsigned int exec_insn(unsigned int insn, unsigned int cur_pc) {
    unsigned int opcode = insn & 0x7fu;
    unsigned int rd = (insn >> 7) & 0x1fu;
    unsigned int funct3 = (insn >> 12) & 7u;
    unsigned int rs1 = (insn >> 15) & 0x1fu;
    unsigned int rs2 = (insn >> 20) & 0x1fu;
    unsigned int funct7 = insn >> 25;
    unsigned int next_pc = cur_pc + 4u;

    /* Put arithmetic and memory operations first. Each failed opcode
     * comparison returns to the BF program's block dispatcher. */
    if (opcode == 0x13u) { /* OP-IMM */
        unsigned int a = regs[rs1];
        unsigned int imm = (unsigned int)sext12(insn >> 20);
        unsigned int shamt = (insn >> 20) & 0x1fu;
        unsigned int res;
        if (funct3 == 0u)
            res = a + imm;
        else if (funct3 == 2u)
            res = ((int)a < (int)imm) ? 1u : 0u;
        else if (funct3 == 3u)
            res = (a < imm) ? 1u : 0u;
        else if (funct3 == 4u)
            res = a ^ imm;
        else if (funct3 == 6u)
            res = a | imm;
        else if (funct3 == 7u)
            res = a & imm;
        else if (funct3 == 1u) {
            if (funct7 != 0u) {
                return trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
            }
            res = a << shamt;
        } else {
            if (funct7 == 0u)
                res = a >> shamt;
            else if (funct7 == 0x20u)
                res = (unsigned int)((int)a >> shamt);
            else {
                return trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
            }
        }
        set_rd(rd, res);
    } else if (opcode == 0x33u) { /* OP */
        unsigned int a = regs[rs1];
        unsigned int b = regs[rs2];
        unsigned int res;
        if (funct7 == 0x01u) { /* RV32M */
            if (funct3 == 0u) {
                res = a * b;
            } else if (funct3 == 1u) {
                res = mulhu32(a, b);
                if (a & 0x80000000u)
                    res -= b;
                if (b & 0x80000000u)
                    res -= a;
            } else if (funct3 == 2u) {
                res = mulhu32(a, b);
                if (a & 0x80000000u)
                    res -= b;
            } else if (funct3 == 3u) {
                res = mulhu32(a, b);
            } else if (funct3 == 4u) {
                if (b == 0u)
                    res = 0xffffffffu;
                else if (a == 0x80000000u && b == 0xffffffffu)
                    res = 0x80000000u;
                else
                    res = (unsigned int)((int)a / (int)b);
            } else if (funct3 == 5u) {
                res = (b == 0u) ? 0xffffffffu : (a / b);
            } else if (funct3 == 6u) {
                if (b == 0u)
                    res = a;
                else if (a == 0x80000000u && b == 0xffffffffu)
                    res = 0u;
                else
                    res = (unsigned int)((int)a % (int)b);
            } else {
                res = (b == 0u) ? a : (a % b);
            }
        } else {
            if (funct3 == 0u)
                res = (funct7 == 0x20u) ? (a - b) : (a + b);
            else if (funct3 == 1u)
                res = a << (b & 31u);
            else if (funct3 == 2u)
                res = ((int)a < (int)b) ? 1u : 0u;
            else if (funct3 == 3u)
                res = (a < b) ? 1u : 0u;
            else if (funct3 == 4u)
                res = a ^ b;
            else if (funct3 == 5u) {
                if (funct7 == 0u)
                    res = a >> (b & 31u);
                else if (funct7 == 0x20u)
                    res = (unsigned int)((int)a >> (b & 31u));
                else {
                    return trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
                }
            } else if (funct3 == 6u)
                res = a | b;
            else
                res = a & b;
        }
        set_rd(rd, res);
    } else if (opcode == 0x03u) { /* LOAD */
        unsigned int addr = regs[rs1] + (unsigned int)sext12(insn >> 20);
        unsigned int v;
        if (funct3 == 0u) {
            v = bus_read(addr, 1u);
            set_rd(rd, (unsigned int)((int)(v << 24) >> 24));
        } else if (funct3 == 1u) {
            v = bus_read(addr, 2u);
            set_rd(rd, (unsigned int)((int)(v << 16) >> 16));
        } else if (funct3 == 2u) {
            set_rd(rd, bus_read(addr, 4u));
        } else if (funct3 == 4u) {
            set_rd(rd, bus_read(addr, 1u) & 0xffu);
        } else if (funct3 == 5u) {
            set_rd(rd, bus_read(addr, 2u) & 0xffffu);
        } else {
            return trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
        }
    } else if (opcode == 0x23u) { /* STORE */
        unsigned int v = ((insn >> 25) << 5) | ((insn >> 7) & 0x1fu);
        unsigned int addr = regs[rs1] + (unsigned int)sext12(v);
        if (funct3 == 0u)
            bus_write(addr, 1u, regs[rs2]);
        else if (funct3 == 1u)
            bus_write(addr, 2u, regs[rs2]);
        else if (funct3 == 2u)
            bus_write(addr, 4u, regs[rs2]);
        else {
            return trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
        }
        if (reservation_valid && reservation_addr == addr)
            reservation_valid = 0u;
    } else if (opcode == 0x63u) { /* BRANCH */
        unsigned int a = regs[rs1];
        unsigned int b = regs[rs2];
        int take = 0;
        if (funct3 == 0u)
            take = (a == b);
        else if (funct3 == 1u)
            take = (a != b);
        else if (funct3 == 4u)
            take = ((int)a < (int)b);
        else if (funct3 == 5u)
            take = ((int)a >= (int)b);
        else if (funct3 == 6u)
            take = (a < b);
        else if (funct3 == 7u)
            take = (a >= b);
        else {
            return trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
        }
        if (take) {
            unsigned int v = ((insn >> 31) << 12) |
                             (((insn >> 7) & 1u) << 11) |
                             (((insn >> 25) & 0x3fu) << 5) |
                             (((insn >> 8) & 0xfu) << 1);
            next_pc = cur_pc + (unsigned int)((int)(v << 19) >> 19);
        }
    } else if (opcode == 0x6fu) { /* JAL */
        unsigned int v = ((insn >> 31) << 20) |
                         (((insn >> 12) & 0xffu) << 12) |
                         (((insn >> 20) & 1u) << 11) |
                         (((insn >> 21) & 0x3ffu) << 1);
        unsigned int target = cur_pc + (unsigned int)((int)(v << 11) >> 11);
        set_rd(rd, cur_pc + 4u);
        next_pc = target;
    } else if (opcode == 0x67u) { /* JALR */
        unsigned int target;
        if (funct3 != 0u) {
            return trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
        }
        target = (regs[rs1] + (unsigned int)sext12(insn >> 20)) & ~1u;
        set_rd(rd, cur_pc + 4u);
        next_pc = target;
    } else if (opcode == 0x37u) { /* LUI */
        set_rd(rd, insn & 0xfffff000u);
    } else if (opcode == 0x17u) { /* AUIPC */
        set_rd(rd, cur_pc + (insn & 0xfffff000u));
    } else if (opcode == 0x0fu) { /* MISC-MEM: FENCE / FENCE.I */
        /* no-op */
    } else if (opcode == 0x73u) { /* SYSTEM */
        sync_counters();
        if (funct3 == 0u) {
            if (insn == 0x00000073u) { /* ECALL */
                return trap(cur_pc, (priv == 3u) ? CAUSE_ECALL_M : CAUSE_ECALL_U, 0, 0);
            }
            if (insn == 0x00100073u) { /* EBREAK */
                return trap(cur_pc, CAUSE_BREAKPOINT, cur_pc, 0);
            }
            if (insn == 0x30200073u) { /* MRET */
                unsigned int mpp;
                unsigned int mpie;
                if (priv < 3u) {
                    return trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
                }
                mpp = (mstatus >> MSTATUS_MPP_SHIFT) & 3u;
                mpie = (mstatus & MSTATUS_MPIE) ? 1u : 0u;
                mstatus &= ~MSTATUS_MIE;
                mstatus |= mpie << 3;
                mstatus |= MSTATUS_MPIE;
                mstatus &= ~MSTATUS_MPP_MASK;
                priv = mpp;
                next_pc = mepc;
            } else if (insn == 0x10200073u) { /* SRET */
                unsigned int spp;
                unsigned int spie;
                if (priv < 1u) {
                    return trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
                }
                spp = (sstatus >> 8) & 1u;
                spie = (sstatus & (1u << 5)) ? 1u : 0u;
                sstatus &= ~(1u << 1);
                sstatus |= spie << 1;
                sstatus |= (1u << 5);
                sstatus &= ~(1u << 8);
                priv = spp;
                next_pc = sepc;
            } else if (insn == 0x10500073u) { /* WFI */
                if (!(get_mip() & mie)) {
                    if (mtime_lt_mtimecmp() &&
                        !(mtimecmp_lo == 0xffffffffu &&
                          mtimecmp_hi == 0xffffffffu)) {
                        mtime_lo = mtimecmp_lo;
                        mtime_hi = mtimecmp_hi;
                    } else {
                        mtime_lo += 1000u;
                        if (mtime_lo < 1000u)
                            mtime_hi++;
                    }
                }
            } else if (funct7 == 0x09u) {
                /* SFENCE.VMA and other fence-like system instructions. */
            } else {
                return trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
            }
        } else {
            unsigned int csr = (insn >> 20) & 0xfffu;
            unsigned int src = (funct3 & 4u) ? rs1 : regs[rs1];
            unsigned int old;
            unsigned int nv;
            int do_write = 1;
            if (((csr >> 8) & 3u) > priv) {
                return trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
            }
            old = csr_read(csr);
            nv = old;
            if ((funct3 & 3u) == 1u) {
                nv = src;
            } else if ((funct3 & 3u) == 2u) {
                nv = old | src;
                do_write = (src != 0u);
            } else if ((funct3 & 3u) == 3u) {
                nv = old & ~src;
                do_write = (src != 0u);
            } else {
                return trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
            }
            if (do_write)
                csr_write(csr, nv);
            set_rd(rd, old);
        }
    } else if (opcode == 0x2fu) { /* AMO */
        unsigned int funct5 = insn >> 27;
        unsigned int addr = regs[rs1];
        if (funct3 != 2u) {
            return trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
        }
        if (funct5 == 0x02u) { /* LR.W */
            unsigned int old = bus_read(addr, 4u);
            reservation_valid = 1u;
            reservation_addr = addr;
            set_rd(rd, old);
        } else if (funct5 == 0x03u) { /* SC.W */
            if (reservation_valid && reservation_addr == addr) {
                bus_write(addr, 4u, regs[rs2]);
                set_rd(rd, 0u);
            } else {
                set_rd(rd, 1u);
            }
            reservation_valid = 0u;
        } else {
            unsigned int old = bus_read(addr, 4u);
            unsigned int b = regs[rs2];
            unsigned int nv;
            if (funct5 == 0x01u)
                nv = b;
            else if (funct5 == 0x00u)
                nv = old + b;
            else if (funct5 == 0x04u)
                nv = old ^ b;
            else if (funct5 == 0x0cu)
                nv = old & b;
            else if (funct5 == 0x08u)
                nv = old | b;
            else if (funct5 == 0x10u)
                nv = ((int)old < (int)b) ? old : b;
            else if (funct5 == 0x14u)
                nv = ((int)old > (int)b) ? old : b;
            else if (funct5 == 0x18u)
                nv = (old < b) ? old : b;
            else if (funct5 == 0x1cu)
                nv = (old > b) ? old : b;
            else {
                return trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
            }
            bus_write(addr, 4u, nv);
            set_rd(rd, old);
        }
    } else {
        return trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
    }
    return next_pc;
}

static unsigned int highest_interrupt(unsigned int pending) {
    if (pending & MIE_MEIE)
        return 11u;
    if (pending & MIE_MSIE)
        return 3u;
    if (pending & MIE_MTIE)
        return 7u;
    return 0;
}

/* ---- reset and main loop ---- */

static void reset_cpu(void) {
    /* All other state is zero-initialized in .bss and this runs once. */
    pc = RAM_BASE;
    priv = 3u;
    mtimecmp_lo = 0xffffffffu;
    mtimecmp_hi = 0xffffffffu;
    regs[10] = 0u;          /* a0 = hartid */
    regs[11] = DTB_ADDR;    /* a1 = DTB */
    regs[12] = 0u;          /* a2 = 0 */
    uart_input_armed = 0u;
    uart_boot_match = 0u;
    uart_boot_seen = 0u;
    uart_prompt_pending = 0u;
    stop_reason = SPIKE_STOP_NONE;
    stop_code = 0u;
    stop_mmio_addr = 0u;
}

/* Keep formatting temporaries out of the instruction loop's stack frame. */
static __attribute__((noinline)) void log_progress(unsigned int cur_pc) {
    spike_log_reset();
    spike_log_str("spike: guest steps=");
    spike_log_dec(guest_steps);
    spike_log_str(" pc=");
    spike_log_hex32(cur_pc);
    spike_log_str(" priv=");
    spike_log_dec(priv);
    spike_log_str(" mtime=");
    spike_log_hex32(mtime_hi);
    spike_log_hex32(mtime_lo);
    spike_log_flush();
}

/* Run until the kernel announces panic/poweroff, or until an explicit
 * non-zero instruction limit is reached. A zero limit means interactive mode
 * and deliberately has no idle-shell timeout. */
static unsigned int run_guest(unsigned int max_steps) {
    unsigned int next_progress = spike_progress_steps;
    unsigned int cur_pc = pc;
    guest_steps = 0u;
    batch_size = 0u;
    ticks_left = 0u;
    for (;;) {
        unsigned int insn;
        if (!ticks_left) {
            unsigned int pending;
            uart_update();
            sync_counters();
            if (spike_progress_steps && guest_steps == next_progress) {
                log_progress(cur_pc);
                next_progress += spike_progress_steps;
                if (next_progress < guest_steps)
                    next_progress = 0xffffffffu;
            }
            if (stop_reason) {
                pc = cur_pc;
                return guest_steps;
            }
            if (max_steps && guest_steps >= max_steps) {
                stop_reason = SPIKE_STOP_LIMIT;
                pc = cur_pc;
                return guest_steps;
            }
            pending = get_mip() & mie;
            if (pending && ((mstatus & MSTATUS_MIE) || priv < 3u)) {
                unsigned int cause = highest_interrupt(pending);
                if (cause) {
                    cur_pc = trap(cur_pc, cause, 0, 1);
                    continue;
                }
            }
            {
                unsigned int limit = spike_progress_steps ? next_progress
                                                          : 0xffffffffu;
                if (uart_input_armed &&
                    SPIKE_INPUT_POLL_STEPS < limit - guest_steps)
                    limit = guest_steps + SPIKE_INPUT_POLL_STEPS;
                if (max_steps && max_steps < limit)
                    limit = max_steps;
                schedule_check(limit);
            }
        }
        if (cur_pc & 3u) {
            cur_pc = trap(cur_pc, CAUSE_MISALIGNED_FETCH, cur_pc, 0);
            continue;
        }
        if (!in_ram(cur_pc, 4u)) {
            cur_pc = trap(cur_pc, CAUSE_INSTRUCTION_FAULT, cur_pc, 0);
            continue;
        }
        insn = ram_read(cur_pc - RAM_BASE, 4u);
        cur_pc = exec_insn(insn, cur_pc);
        ticks_left--;
        if (stop_reason) {
            sync_counters();
            pc = cur_pc;
            return guest_steps;
        }
    }
}

static const char *stop_reason_name(void) {
    if (stop_reason == SPIKE_STOP_PANIC)
        return "kernel panic";
    if (stop_reason == SPIKE_STOP_POWERDOWN)
        return "power down";
    if (stop_reason == SPIKE_STOP_REBOOT)
        return "reboot";
    if (stop_reason == SPIKE_STOP_HALTED)
        return "system halted";
    if (stop_reason == SPIKE_STOP_LIMIT)
        return "instruction limit";
    return "unknown";
}

/* ---- input loading ---- */

static int hex_nibble(int c) {
    if (c >= '0' && c <= '9')
        return c - '0';
    if (c >= 'a' && c <= 'f')
        return c - 'a' + 10;
    if (c >= 'A' && c <= 'F')
        return c - 'A' + 10;
    return -1;
}

static int read_hex_byte(void) {
    int hi = hex_nibble(vm_getbyte());
    int lo;
    if (hi < 0)
        return -1;
    lo = hex_nibble(vm_getbyte());
    if (lo < 0)
        return -1;
    return (hi << 4) | lo;
}

/* Read the hex stream: 8 length digits, kernel bytes, then DTB bytes. */
static unsigned int load_hex_stream(void) {
    int c0;
    int c1;
    int c2;
    int c3;
    int b0;
    int b1;
    int b2;
    int b3;
    unsigned int klen;
    unsigned int off;
    unsigned int dtb_off;
    unsigned int dtb_bytes;
    unsigned int next_report;
    int b;

    spike_log_reset();
    spike_log_str("spike: loading hex input");
    spike_log_flush();

    c0 = read_hex_byte();
    c1 = read_hex_byte();
    c2 = read_hex_byte();
    c3 = read_hex_byte();
    if (c0 < 0 || c1 < 0 || c2 < 0 || c3 < 0) {
        spike_log_reset();
        spike_log_str("spike: hex input header missing");
        spike_log_flush();
        return 0;
    }
    klen = (unsigned int)c0 | ((unsigned int)c1 << 8) |
           ((unsigned int)c2 << 16) | ((unsigned int)c3 << 24);
    if (klen > RAM_SIZE)
        klen = RAM_SIZE;
    spike_log_reset();
    spike_log_str("spike: kernel bytes=");
    spike_log_dec(klen);
    spike_log_flush();

    off = 0u;
    next_report = 65536u;
    while (off + 4u <= klen) {
        b0 = read_hex_byte();
        b1 = read_hex_byte();
        b2 = read_hex_byte();
        b3 = read_hex_byte();
        if (b0 < 0 || b1 < 0 || b2 < 0 || b3 < 0) {
            spike_log_reset();
            spike_log_str("spike: hex input truncated at ");
            spike_log_dec(off);
            spike_log_str(" bytes");
            spike_log_flush();
            return klen;
        }
        guest_ram[off >> 2] = (unsigned int)b0 |
            ((unsigned int)b1 << 8) | ((unsigned int)b2 << 16) |
            ((unsigned int)b3 << 24);
        off += 4u;
        if (off >= next_report && off < klen) {
            spike_log_reset();
            spike_log_str("spike: kernel ");
            spike_log_dec(off);
            spike_log_str(" / ");
            spike_log_dec(klen);
            spike_log_str(" bytes");
            spike_log_flush();
            while (next_report <= off)
                next_report += 65536u;
        }
    }
    while (off < klen) {
        b = read_hex_byte();
        if (b < 0)
            break;
        ram_write8(off, (unsigned int)b);
        off++;
    }
    spike_log_reset();
    spike_log_str("spike: kernel loaded ");
    spike_log_dec(off);
    spike_log_str(" bytes");
    spike_log_flush();

    dtb_off = DTB_ADDR - RAM_BASE;
    off = dtb_off;
    next_report = dtb_off + 65536u;
    while (off + 4u <= RAM_SIZE) {
        b0 = read_hex_byte();
        if (b0 < 0)
            break;
        b1 = read_hex_byte();
        if (b1 < 0) {
            ram_write8(off, (unsigned int)b0);
            off++;
            break;
        }
        b2 = read_hex_byte();
        if (b2 < 0) {
            ram_write8(off, (unsigned int)b0);
            ram_write8(off + 1u, (unsigned int)b1);
            off += 2u;
            break;
        }
        b3 = read_hex_byte();
        if (b3 < 0) {
            ram_write8(off, (unsigned int)b0);
            ram_write8(off + 1u, (unsigned int)b1);
            ram_write8(off + 2u, (unsigned int)b2);
            off += 3u;
            break;
        }
        guest_ram[off >> 2] = (unsigned int)b0 |
            ((unsigned int)b1 << 8) | ((unsigned int)b2 << 16) |
            ((unsigned int)b3 << 24);
        off += 4u;
        if (off >= next_report) {
            spike_log_reset();
            spike_log_str("spike: dtb ");
            spike_log_dec(off - dtb_off);
            spike_log_str(" bytes");
            spike_log_flush();
            while (next_report <= off)
                next_report += 65536u;
        }
    }
    while (off < RAM_SIZE) {
        b = read_hex_byte();
        if (b < 0)
            break;
        ram_write8(off, (unsigned int)b);
        off++;
    }
    dtb_bytes = off - dtb_off;
    spike_log_reset();
    spike_log_str("spike: dtb loaded ");
    spike_log_dec(dtb_bytes);
    spike_log_str(" bytes");
    spike_log_flush();
    return klen;
}

#if !defined(SPIKE_HOST) && defined(BFVMN_LINUX_SYSCALLS) && BFVMN_LINUX_SYSCALLS
/* Load a file directly into guest_ram using Linux openat/read/close.
 * Each read is capped at 4096 bytes by the BFSC2 transport. */
static unsigned int load_file_syscalls(const char *path, unsigned int off,
                                       unsigned int maxlen) {
    long fd;
    unsigned int total = 0u;
    unsigned int next_report = 65536u;

    spike_log_reset();
    spike_log_str("spike: open ");
    spike_log_str(path);
    spike_log_flush();
    fd = linux_openat(LINUX_AT_FDCWD, path, LINUX_O_RDONLY, 0);
    if (fd < 0) {
        spike_log_reset();
        spike_log_str("spike: open failed errno=");
        spike_log_dec((unsigned int)(-fd));
        spike_log_str(" path=");
        spike_log_str(path);
        spike_log_flush();
        return 0u;
    }
    while (total < maxlen) {
        unsigned int want = maxlen - total;
        long n;
        if (want > 4096u)
            want = 4096u;
        n = linux_read((int)fd, (unsigned char *)guest_ram + off + total, want);
        if (n < 0) {
            spike_log_reset();
            spike_log_str("spike: read failed errno=");
            spike_log_dec((unsigned int)(-n));
            spike_log_flush();
            linux_close((int)fd);
            return 0u;
        }
        if (n == 0)
            break;
        total += (unsigned int)n;
        if (total >= next_report && total < maxlen) {
            spike_log_reset();
            spike_log_str("spike: loaded ");
            spike_log_dec(total);
            spike_log_str(" bytes");
            spike_log_flush();
            while (next_report <= total)
                next_report += 65536u;
        }
    }
    linux_close((int)fd);
    spike_log_reset();
    spike_log_str("spike: loaded ");
    spike_log_dec(total);
    spike_log_str(" bytes from ");
    spike_log_str(path);
    spike_log_flush();
    return total;
}
#endif

#ifdef SPIKE_HOST
static unsigned int host_load_file(const char *path, unsigned int off,
                                   unsigned int maxlen) {
    FILE *f = fopen(path, "rb");
    unsigned int n;
    if (!f) {
        fprintf(stderr, "cannot open %s\n", path);
        return 0;
    }
    n = (unsigned int)fread((unsigned char *)guest_ram + off, 1, maxlen, f);
    fclose(f);
    spike_log_reset();
    spike_log_str("spike: loaded ");
    spike_log_dec(n);
    spike_log_str(" bytes from ");
    spike_log_str(path);
    spike_log_flush();
    return n;
}

static int host_load_input(const char *path) {
    FILE *f;
    long size;
    if (strcmp(path, "-") == 0) {
        host_input_eof = 0u;
        return 1;
    }
    f = fopen(path, "rb");
    if (!f)
        return 0;
    if (fseek(f, 0, SEEK_END) != 0) {
        fclose(f);
        return 0;
    }
    size = ftell(f);
    if (size < 0 || size > 65536L) {
        fclose(f);
        return 0;
    }
    host_input_eof = 1u;
    rewind(f);
    if (size > 0) {
        host_input_data = (unsigned char *)malloc((unsigned int)size);
        if (!host_input_data) {
            fclose(f);
            return 0;
        }
        host_input_len = (unsigned int)fread(host_input_data, 1,
                                             (unsigned int)size, f);
    }
    fclose(f);
    return 1;
}

int main(int argc, char **argv) {
    unsigned int max_steps = 0u;
    unsigned int steps;
    const char *input_path = NULL;
    int argi;
    if (argc >= 3 && strcmp(argv[1], "--hex") == 0) {
        host_hex_file = fopen(argv[2], "rb");
        if (!host_hex_file) {
            fprintf(stderr, "cannot open %s\n", argv[2]);
            return 1;
        }
        argi = 3;
        while (argi < argc) {
            if (strcmp(argv[argi], "--input") == 0 && argi + 1 < argc)
                input_path = argv[++argi];
            else if ((strcmp(argv[argi], "--max-steps") == 0 ||
                      strcmp(argv[argi], "--max-insn") == 0) &&
                     argi + 1 < argc)
                max_steps = (unsigned int)strtoul(argv[++argi], NULL, 0);
            else if (strcmp(argv[argi], "--progress-steps") == 0 &&
                     argi + 1 < argc)
                spike_progress_steps =
                    (unsigned int)strtoul(argv[++argi], NULL, 0);
            else if (strcmp(argv[argi], "--no-progress") == 0)
                spike_progress_steps = 0u;
            else if (strcmp(argv[argi], "--interactive") == 0)
                ;
            else if (argv[argi][0] != '-')
                max_steps = (unsigned int)strtoul(argv[argi], NULL, 0);
            else
                goto usage;
            argi++;
        }
        reset_cpu();
        load_hex_stream();
        fclose(host_hex_file);
        host_hex_file = NULL;
    } else if (argc >= 3) {
        argi = 3;
        while (argi < argc) {
            if (strcmp(argv[argi], "--input") == 0 && argi + 1 < argc)
                input_path = argv[++argi];
            else if ((strcmp(argv[argi], "--max-steps") == 0 ||
                      strcmp(argv[argi], "--max-insn") == 0) &&
                     argi + 1 < argc)
                max_steps = (unsigned int)strtoul(argv[++argi], NULL, 0);
            else if (strcmp(argv[argi], "--progress-steps") == 0 &&
                     argi + 1 < argc)
                spike_progress_steps =
                    (unsigned int)strtoul(argv[++argi], NULL, 0);
            else if (strcmp(argv[argi], "--no-progress") == 0)
                spike_progress_steps = 0u;
            else if (strcmp(argv[argi], "--interactive") == 0)
                ;
            else if (argv[argi][0] != '-')
                max_steps = (unsigned int)strtoul(argv[argi], NULL, 0);
            else
                goto usage;
            argi++;
        }
        reset_cpu();
        if (!host_load_file(argv[1], 0u, DTB_ADDR - RAM_BASE))
            return 1;
        if (!host_load_file(argv[2], DTB_ADDR - RAM_BASE, 0x100000u))
            return 1;
    } else {
        fprintf(stderr,
                "usage: %s kernel.bin dtb [--interactive] [--input FILE] "
                "[--max-steps N] [--progress-steps N | --no-progress]\n"
                "       %s --hex input.hex [--interactive] [--input FILE] "
                "[--max-steps N] [--progress-steps N | --no-progress]\n",
                argv[0], argv[0]);
        return 2;
    }
    if (input_path && !host_load_input(input_path)) {
        fprintf(stderr, "cannot load input %s\n", input_path);
        return 1;
    }
    if (!host_input_eof) {
        atexit(host_restore_stdin);
        host_prepare_stdin();
    }
    uart_update();
    spike_log_reset();
    spike_log_str("spike: starting guest ");
    if (max_steps) {
        spike_log_str("max_steps=");
        spike_log_dec(max_steps);
    } else {
        spike_log_str("until kernel stop");
    }
    spike_log_flush();
    steps = run_guest(max_steps);
    fflush(stdout);
    fprintf(stderr,
            "[spike_rv32sim] stopped after %u instructions\n"
            "reason=%s\n"
            "code=%08x\n"
            "mmio=%08x\n"
            "pc=%08x\n"
            "priv=%u\n"
            "mtime=%08x%08x\n",
            steps, stop_reason_name(), stop_code, stop_mmio_addr, pc, priv,
            mtime_hi, mtime_lo);
    return 0;

usage:
    fprintf(stderr,
            "usage: %s kernel.bin dtb [--interactive] [--input FILE] "
            "[--max-steps N] [--progress-steps N | --no-progress]\n"
            "       %s --hex input.hex [--interactive] [--input FILE] "
            "[--max-steps N] [--progress-steps N | --no-progress]\n"
            "       --progress-steps N reports guest steps every N instructions "
            "(0 disables); --no-progress disables reports\n"
            "       --input - reads console bytes from stdin; without it, "
            "stdin is interactive\n",
            argv[0], argv[0]);
    return 2;
}
#else
#if defined(BFVMN_LINUX_SYSCALLS) && BFVMN_LINUX_SYSCALLS
static int spike_streq(const char *a, const char *b) {
    while (*a && *a == *b) {
        ++a;
        ++b;
    }
    return *a == *b;
}

static unsigned int spike_parse_uint(const char *s) {
    unsigned int value = 0u;
    while (*s >= '0' && *s <= '9') {
        value = value * 10u + (unsigned int)(*s - '0');
        ++s;
    }
    return value;
}

int main_(int argc, char **argv) {
    int argi;
    for (argi = 1; argi < argc; ++argi) {
        if (spike_streq(argv[argi], "--progress-steps") && argi + 1 < argc)
            spike_progress_steps = spike_parse_uint(argv[++argi]);
        else if (spike_streq(argv[argi], "--no-progress"))
            spike_progress_steps = 0u;
    }
#else
int main_(void) {
#endif
    unsigned int steps;
    reset_cpu();
#if defined(BFVMN_LINUX_SYSCALLS) && BFVMN_LINUX_SYSCALLS
    {
        long flags = linux_fcntl(0, LINUX_F_GETFL, 0);
        if (flags >= 0)
            linux_fcntl(0, LINUX_F_SETFL, flags | LINUX_O_NONBLOCK);
    }
    spike_log_reset();
    spike_log_str("spike: loading kernel via Linux syscalls");
    spike_log_flush();
    if (!load_file_syscalls(SPIKE_KERNEL_PATH, 0u, DTB_ADDR - RAM_BASE)) {
        spike_log_reset();
        spike_log_str("spike: kernel load failed");
        spike_log_flush();
        linux_exit(1);
    }
    if (!load_file_syscalls(SPIKE_DTB_PATH, DTB_ADDR - RAM_BASE,
                            RAM_SIZE - (DTB_ADDR - RAM_BASE))) {
        spike_log_reset();
        spike_log_str("spike: dtb load failed");
        spike_log_flush();
        linux_exit(1);
    }
    uart_update();
#else
    load_hex_stream();
#endif
    spike_log_reset();
    spike_log_str("spike: starting guest until kernel stop");
    spike_log_flush();
    steps = run_guest(0u);
    spike_log_reset();
    spike_log_str("spike: stopped steps=");
    spike_log_dec(steps);
    spike_log_str(" reason=");
    spike_log_str(stop_reason_name());
    spike_log_str(" code=");
    spike_log_hex32(stop_code);
    spike_log_str(" mmio=");
    spike_log_hex32(stop_mmio_addr);
    spike_log_str(" pc=");
    spike_log_hex32(pc);
    spike_log_str(" priv=");
    spike_log_dec(priv);
    spike_log_str(" mtime=");
    spike_log_hex32(mtime_hi);
    spike_log_hex32(mtime_lo);
    spike_log_flush();
    /* The Linux syscall runner uses a0 as the process exit status. */
    return 0;
}
#endif
