/*
 * spike_rv32sim.c - freestanding RV32IMA machine for booting Linux.
 *
 * Machine model:
 *   - RV32IMA + Zicsr, M/S/U privilege, traps and Sv32 address translation
 *   - 16 MiB RAM at 0x80000000, DTB at 0x80e00000
 *   - CLINT (0x02000000), PLIC (0x0c000000), 8250 UART (0x10000000, IRQ 10)
 *   - virtio-mmio block device (0x10001000, IRQ 1) when a disk is attached
 *   - a0 = 0, a1 = DTB_ADDR, a2 = 0 at entry; the S-mode Image starts at
 *     the offset in its RISC-V boot header, and M-mode starts at RAM_BASE
 *
 * BF build (without SPIKE_HOST):
 *   Without --linux-syscalls, the guest image is read from the BF input
 *   stream as ASCII hex: 8 hex digits with the kernel length in
 *   little-endian byte order, then the kernel bytes, then the DTB bytes
 *   until EOF (vm_getbyte returns 0).
 *   With --linux-syscalls, pass kernel.bin dtb [--disk FILE] [--input FILE]
 *   after bfr's "--". Without positional paths the SPIKE_*_PATH defaults
 *   are relative to the repository root.
 *   Load and guest progress lines are written through vm_putbyte() (or
 *   Linux write(1)), prefixed with "spike: ".
 *   Console input is enabled after ash writes its first "# " prompt. The host
 *   build polls the terminal or an optional input file, while the BF build
 *   receives bytes through the Linux syscall transport.
 *   Between timer deadlines, counters are committed in batches. MMIO
 *   and SYSTEM instructions synchronize before observing machine state.
 *   UART THR writes call vm_putbyte(). The simulation runs until the guest
 *   writes the structured exit mailbox, unless an explicit diagnostic
 *   instruction limit is supplied.
 *
 * Host build (-DSPIKE_HOST):
 *   gcc -O2 -DSPIKE_HOST spike_rv32sim.c -o spike_rv32sim_host
 *   spike_rv32sim_host kernel.bin dtb [--disk FILE | --disk-writeback FILE]
 *       [--interactive] [--input FILE]
 *       [--max-steps N] [--progress-steps N | --no-progress]
 *   spike_rv32sim_host --hex spike_input.hex [--interactive] [--input FILE]
 *       [--max-steps N] [--progress-steps N | --no-progress]
 *   Guest UART output goes to stdout; diagnostics go to stderr.
 *   The BF Linux-syscall build also accepts the step and progress options.
 *   The default interval is SPIKE_PROGRESS_STEPS.
 *
 * All 64-bit state is kept as low/high 32-bit word pairs because the bfvmn
 * subset has no 64-bit integer types.
 */

/* Keep long dispatch chains as branches: jump tables would add .rodata and
 * force every dispatch through the dynamic load/jump services. */
#pragma GCC optimize("no-jump-tables")
#ifndef SPIKE_HOST
/* Keep the TLB clear loop freestanding. The BF assembler cannot link memset. */
#pragma GCC optimize("no-tree-loop-distribute-patterns")
#endif

#ifdef SPIKE_HOST
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <conio.h>
#include <io.h>
#include <windows.h>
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
#ifdef _WIN32
static int host_stdin_fd;
static HANDLE host_stdin_handle;
static DWORD host_stdin_type;
static int host_stdin_console;
#else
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
    DWORD mode;
    host_stdin_fd = _fileno(stdin);
    if (host_stdin_fd < 0) {
        host_input_eof = 1u;
        return;
    }
    host_stdin_handle = (HANDLE)_get_osfhandle(host_stdin_fd);
    host_stdin_type = GetFileType(host_stdin_handle);
    host_stdin_console = GetConsoleMode(host_stdin_handle, &mode) != 0;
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
        raw.c_cc[VMIN] = 1;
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
    if (host_stdin_console) {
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
    if (host_stdin_type == FILE_TYPE_PIPE) {
        DWORD available;
        DWORD bytes_read;
        /* The guest must keep running while the writer waits for its output. */
        if (PeekNamedPipe(host_stdin_handle, NULL, 0, NULL, &available, NULL)) {
            if (available == 0)
                return 0;
            if (ReadFile(host_stdin_handle, byte, 1, &bytes_read, NULL) && bytes_read == 1)
                return 1;
        }
    } else if (_read(host_stdin_fd, byte, 1) == 1) {
        return 1;
    }
    host_input_eof = 1u;
    return 0;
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
    if (n == 0 || (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR))
        host_input_eof = 1u;
    return 0;
#endif
}
#else
#include "../../vm_stdio.h"
#endif

#include "exit_protocol.h"

#ifndef SPIKE_KERNEL_PATH
#define SPIKE_KERNEL_PATH "examples/linux_kernel/build/vmlinux.sim.bin"
#endif
#ifndef SPIKE_DTB_PATH
#define SPIKE_DTB_PATH "examples/linux_kernel/build/virt16m.dtb"
#endif
#ifndef SPIKE_DISK_PATH
#define SPIKE_DISK_PATH "examples/linux_kernel/build/rootfs.ext2"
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
#define RAM_SIZE (16u * 1024u * 1024u)
#define DTB_ADDR (RAM_BASE + RAM_SIZE - 0x200000u)
#define DISK_SIZE (4u * 1024u * 1024u)
#define VIRTIO_BASE 0x10001000u
#define VIRTIO_SIZE 0x00001000u
#define VIRTIO_IRQ 1u
#define VIRTIO_QUEUE_MAX 64u
#define VIRTIO_SECTOR_SIZE 512u
#define VIRTIO_BLK_F_FLUSH (1u << 9)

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

#define MSTATUS_SIE (1u << 1)
#define MSTATUS_SPIE (1u << 5)
#define MSTATUS_SPP (1u << 8)
#define MSTATUS_SUM (1u << 18)
#define MSTATUS_MXR (1u << 19)
#define MSTATUS_MIE (1u << 3)
#define MSTATUS_MPIE (1u << 7)
#define MSTATUS_MPP_SHIFT 11
#define MSTATUS_MPP_MASK (3u << 11)
#define MSTATUS_MPRV (1u << 17)
#define SSTATUS_MASK (MSTATUS_SIE | MSTATUS_SPIE | MSTATUS_SPP | \
                      MSTATUS_SUM | MSTATUS_MXR)

#define MIP_SSIP (1u << 1)
#define MIP_MSIP (1u << 3)
#define MIP_STIP (1u << 5)
#define MIP_MTIP (1u << 7)
#define MIP_SEIP (1u << 9)
#define MIP_MEIP (1u << 11)

#define MIE_SSIE (1u << 1)
#define MIE_MSIE (1u << 3)
#define MIE_STIE (1u << 5)
#define MIE_MTIE (1u << 7)
#define MIE_SEIE (1u << 9)
#define MIE_MEIE (1u << 11)

#define CAUSE_MISALIGNED_FETCH 0u
#define CAUSE_INSTRUCTION_FAULT 1u
#define CAUSE_ILLEGAL_INSN 2u
#define CAUSE_BREAKPOINT 3u
#define CAUSE_MISALIGNED_LOAD 4u
#define CAUSE_LOAD_ACCESS 5u
#define CAUSE_MISALIGNED_STORE 6u
#define CAUSE_STORE_ACCESS 7u
#define CAUSE_ECALL_U 8u
#define CAUSE_ECALL_S 9u
#define CAUSE_ECALL_M 11u
#define CAUSE_INST_PAGE_FAULT 12u
#define CAUSE_LOAD_PAGE_FAULT 13u
#define CAUSE_STORE_PAGE_FAULT 15u

#define ACCESS_READ 1u
#define ACCESS_WRITE 2u
#define ACCESS_EXEC 4u

#define PTE_V 0x001u
#define PTE_R 0x002u
#define PTE_W 0x004u
#define PTE_X 0x008u
#define PTE_U 0x010u
#define PTE_G 0x020u
#define PTE_A 0x040u
#define PTE_D 0x080u

/* Keep the register file in the small writable bank on the BF target.
 * Isolate slow paths so the RV32 compiler can keep the PC and decode
 * temporaries in registers across successive instructions. */
#ifdef SPIKE_HOST
#define SPIKE_COLD_PATH
#define SPIKE_INLINE inline
static unsigned int regs[32];
#else
#define SPIKE_COLD_PATH __attribute__((noinline))
#define SPIKE_INLINE inline __attribute__((always_inline))
static unsigned int regs[32] __attribute__((section(".sbss")));
#endif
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

static unsigned int medeleg;
static unsigned int mideleg;
static unsigned int stvec;
static unsigned int sscratch;
static unsigned int sepc;
static unsigned int scause;
static unsigned int stval;
static unsigned int satp;
static unsigned int scounteren;
static unsigned int sbi_timer_armed;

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

/* Virtio-mmio block device state.  Only queue 0 is implemented. */
static unsigned int virtio_status;
static unsigned int virtio_features_sel;
static unsigned int virtio_driver_features_sel;
static unsigned int virtio_driver_features_lo;
static unsigned int virtio_driver_features_hi;
static unsigned int virtio_queue_sel;
static unsigned int virtio_queue_num;
static unsigned int virtio_queue_ready;
static unsigned int virtio_queue_desc_lo;
static unsigned int virtio_queue_desc_hi;
static unsigned int virtio_queue_avail_lo;
static unsigned int virtio_queue_avail_hi;
static unsigned int virtio_queue_used_lo;
static unsigned int virtio_queue_used_hi;
static unsigned int virtio_interrupt_status;
static unsigned int virtio_last_avail;
static unsigned int virtio_disk_sectors;
#ifdef SPIKE_HOST
static unsigned char *host_disk_snapshot;
static FILE *host_disk_file;
#else
static unsigned int disk_ram[DISK_SIZE / 4u];
#endif

static unsigned int kernel_load_offset;

#ifdef SPIKE_HOST
static void uart_feed_rx(void);
#elif defined(BFVMN_LINUX_SYSCALLS) && BFVMN_LINUX_SYSCALLS
static unsigned char uart_input_byte;
static unsigned int uart_input_eof;
static int uart_input_fd;  /* Zero selects nonblocking stdin. */
static void uart_feed_rx(void);
#endif

/* Guest RAM stored as 32-bit words so aligned fetches and input loading
 * touch one indexed cell instead of four byte accesses. */
static unsigned int guest_ram[RAM_SIZE / 4u];

/* Both TLBs use the low virtual page number bits as a direct index.
 * Data tags include effective privilege, SUM/MXR and checked accesses.
 * Fetch permissions depend only on privilege within one satp epoch.
 * The page offset holds the epoch and a nonzero privilege code, leaving
 * tag zero invalid even for U-mode at address zero. */
#define PAGE_SIZE 4096u
#define PAGE_MASK (~(PAGE_SIZE - 1u))
#define WORD_PAGE_MASK (PAGE_MASK | 3u)
#define INVALID_PAGE 0xffffffffu
#define FETCH_EPOCH_STEP 4u
#define TLB_ENTRIES 16u
#define TLB_MASK (TLB_ENTRIES - 1u)
#define TLB_VALID (1u << 5)
#define TLB_PERMISSIONS (ACCESS_READ | ACCESS_WRITE | ACCESS_EXEC)
#define FETCH_ENTRIES 64u
static unsigned int fetch_tags[FETCH_ENTRIES];
static unsigned int fetch_biases[FETCH_ENTRIES];
static unsigned int fetch_epoch;
static unsigned int tlb_tag[TLB_ENTRIES];
static unsigned int tlb_base[TLB_ENTRIES];

/* The last successful RAM mapping for each access kind. RAM and image
 * pages are 4 KiB aligned. After the first access, va + bias indexes a
 * resident page in guest_ram, even for a superpage translation. The word
 * mask also rejects misalignment. Invalidate on every context change. */
static unsigned int code_page;
static unsigned int code_bias;
static unsigned int load_page;
static unsigned int load_bias;
static unsigned int store_page;
static unsigned int store_bias;

static void invalidate_ram_pages(void) {
    code_page = INVALID_PAGE;
    load_page = store_page = INVALID_PAGE;
}

static void tlb_flush(void) {
    unsigned int i;
    invalidate_ram_pages();
    fetch_epoch += FETCH_EPOCH_STEP;
    if (fetch_epoch >= PAGE_SIZE) {
        for (i = 0u; i < FETCH_ENTRIES; i++)
            fetch_tags[i] = 0u;
        fetch_epoch = 0u;
    }
    for (i = 0u; i < TLB_ENTRIES; i++)
        tlb_tag[i] = 0u;
}

static void plic_update(void);
static void uart_update(void);
static int plic_ctx_pending(unsigned int ctx);
static int virtio_irq_line(void);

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
    return size <= RAM_SIZE && addr - RAM_BASE <= RAM_SIZE - size;
}

#if !defined(SPIKE_HOST) && defined(BFVMN_LINUX_SYSCALLS) && BFVMN_LINUX_SYSCALLS
/* Reading several MiB through BFSC2 is costly even for a short step limit.
 * Keep a private copy of every touched page, including on the first write.
 * Callers check ranges before DMA. The last page ends at the file size. */
static unsigned char kernel_present[RAM_SIZE / PAGE_SIZE];
static unsigned char disk_present[DISK_SIZE / PAGE_SIZE];
static unsigned int kernel_bytes;
static unsigned int last_kernel_page = 0xffffffffu;
static int kernel_fd;
static int disk_fd;

static void read_image(int fd, unsigned char *dst, unsigned int off,
                       unsigned int len) {
    while (len) {
        unsigned int want = len < PAGE_SIZE ? len : PAGE_SIZE;
        long n = linux_pread64(fd, dst + off, want, off);
        if (n <= 0) {
            spike_log_reset();
            spike_log_str("spike: image read failed at offset ");
            spike_log_dec(off);
            spike_log_flush();
            linux_exit(1);
        }
        off += (unsigned int)n;
        len -= (unsigned int)n;
    }
}

static SPIKE_COLD_PATH void ensure_pages(int fd, unsigned char *dst, unsigned char *present,
                         unsigned int size, unsigned int off, unsigned int end) {
    off &= ~(PAGE_SIZE - 1u);
    while (off < end) {
        unsigned int page = off / PAGE_SIZE;
        if (!present[page]) {
            unsigned int len = size - off;
            read_image(fd, dst, off, len < PAGE_SIZE ? len : PAGE_SIZE);
            present[page] = 1u;
        }
        off += PAGE_SIZE;
    }
}

/* Kernel offsets are page aligned. A word cannot straddle two pages.
 * The last-page check keeps sequential fetches off the presence bitmap. */
static inline void ensure_kernel_word(unsigned int off) {
    unsigned int page = off & ~(PAGE_SIZE - 1u);
    unsigned int pos = page - kernel_load_offset;
    if (page != last_kernel_page && pos < kernel_bytes) {
        ensure_pages(kernel_fd, (unsigned char *)guest_ram + kernel_load_offset,
                     kernel_present, kernel_bytes, pos, pos + 1u);
        last_kernel_page = page;
    }
}
#else
#define ensure_kernel_word(off) ((void)0)
#endif

static unsigned int ram_read8(unsigned int off) {
    ensure_kernel_word(off);
    return (guest_ram[off >> 2] >> ((off & 3u) * 8u)) & 0xffu;
}

static void ram_write8(unsigned int off, unsigned int val) {
    unsigned int wi = off >> 2;
    unsigned int sh = (off & 3u) * 8u;
    ensure_kernel_word(off);
    unsigned int w = guest_ram[wi];
    w = (w & ~(0xffu << sh)) | ((val & 0xffu) << sh);
    guest_ram[wi] = w;
}

static unsigned int ram_read(unsigned int off, unsigned int size) {
    unsigned int v;
    unsigned int i;
    ensure_kernel_word(off);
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
    ensure_kernel_word(off);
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
    if (timer_pending()) {
        mip |= MIP_MTIP;
        if (sbi_timer_armed)
            mip |= MIP_STIP;
    }
    if (plic_ctx_pending(0u))
        mip |= MIP_MEIP;
    if (plic_ctx_pending(1u))
        mip |= MIP_SEIP;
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

static int virtio_irq_line(void) {
    return virtio_interrupt_status != 0u;
}

static int irq_line(unsigned int irq) {
    if (irq == UART_IRQ)
        return uart_irq_line();
    if (irq == VIRTIO_IRQ)
        return virtio_irq_line();
    return 0;
}

static int plic_deliverable(unsigned int ctx, unsigned int irq) {
    unsigned int word = irq >> 5;
    unsigned int bit = 1u << (irq & 31u);
    if (ctx > 1u || irq == 0u || irq >= 96u)
        return 0;
    if (!irq_line(irq))
        return 0;
    if (!(plic_enable[ctx][word] & bit))
        return 0;
    if (plic_claimed[ctx][word] & bit)
        return 0;
    return plic_prio[irq] > plic_threshold[ctx];
}

static int plic_ctx_pending(unsigned int ctx) {
    if (ctx > 1u)
        return 0;
    /* irq_line() currently has only these two physical sources. */
    return plic_deliverable(ctx, UART_IRQ) ||
           plic_deliverable(ctx, VIRTIO_IRQ);
}

static unsigned int plic_claim(unsigned int ctx) {
    unsigned int best_irq = 0u;
    if (ctx > 1u)
        return 0u;
    /* At equal priority the lower interrupt ID wins. */
    if (plic_deliverable(ctx, VIRTIO_IRQ))
        best_irq = VIRTIO_IRQ;
    if (plic_deliverable(ctx, UART_IRQ) &&
        (!best_irq || plic_prio[UART_IRQ] > plic_prio[VIRTIO_IRQ]))
        best_irq = UART_IRQ;
    if (best_irq)
        plic_claimed[ctx][best_irq >> 5] |= 1u << (best_irq & 31u);
    return best_irq;
}

static void plic_complete(unsigned int ctx, unsigned int irq) {
    unsigned int word;
    unsigned int bit;
    if (ctx > 1u || irq == 0u || irq >= 96u)
        return;
    word = irq >> 5;
    bit = 1u << (irq & 31u);
    plic_claimed[ctx][word] &= ~bit;
}

static void plic_update(void) {
    /* Pending state is derived from the device lines on demand. */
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
        unsigned int value = 0u;
        unsigned int irq;
        for (irq = word * 32u; irq < word * 32u + 32u && irq < 96u; irq++) {
            if (irq_line(irq))
                value |= 1u << (irq & 31u);
        }
        return value;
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
        return;
    }
    if (off >= 0x2000u && off < 0x4000u) {
        unsigned int rel = off - 0x2000u;
        unsigned int ctx = rel >> 7;
        unsigned int word = (rel & 0x7fu) >> 2;
        if (ctx < 2u && word < 32u)
            plic_enable[ctx][word] = val;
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
    if ((plic_claimed[0][UART_IRQ / 32u] |
         plic_claimed[1][UART_IRQ / 32u]) & irq_bit)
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
        long n = linux_read(uart_input_fd, &uart_input_byte, 1);
        if (n == 1) {
            /* Some terminals send BS (0x08) for Backspace; the guest tty's
             * default VERASE is DEL (0x7f). Translate only inside this
             * simulator so other bfr programs see the raw byte. */
            if (!uart_input_fd && uart_input_byte == 0x08u)
                uart_input_byte = 0x7fu;
            uart_rx_byte = uart_input_byte;
            uart_rx_pending = 1u;
        } else if (n == 0 || (n < 0 && uart_input_fd)) {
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

/* ---- SBI (M-mode firmware emulation for S-mode Linux) ---- */

static int sbi_extension_supported(unsigned int eid) {
    if (eid == 0x10u)
        return 1; /* BASE */
    if (eid == 0x54494d45u)
        return 1; /* TIME */
    if (eid == 0x735049u)
        return 1; /* IPI */
    if (eid == 0x52464e43u)
        return 1; /* RFENCE */
    if (eid == 0x53525354u)
        return 1; /* SRST */
    return 0;
}

static void sbi_legacy_call(unsigned int eid) {
    if (eid == 0u) { /* SET_TIMER */
        mtimecmp_lo = regs[10];
        mtimecmp_hi = regs[11];
        sbi_timer_armed = 1u;
        regs[10] = 0u;
        return;
    }
    if (eid == 1u) { /* CONSOLE_PUTCHAR */
        uart_write8(0u, regs[10] & 0xffu);
        regs[10] = 0u;
        return;
    }
    if (eid == 2u) { /* CONSOLE_GETCHAR */
        uart_feed_rx();
        if (uart_rx_pending) {
            regs[10] = uart_rx_byte & 0xffu;
            uart_rx_pending = 0u;
            plic_update();
        } else {
            regs[10] = 0xffffffffu;
        }
        return;
    }
    if (eid == 8u) { /* SHUTDOWN */
        record_stop(SPIKE_STOP_POWERDOWN, BFVMN_TEST_POWEROFF, BFVMN_TEST_BASE);
        regs[10] = 0u;
        return;
    }
    if (eid == 5u || eid == 6u) { /* REMOTE_SFENCE_VMA[_ASID] */
        /* A full local flush also covers legacy requests targeting hart 0. */
        tlb_flush();
    }
    regs[10] = 0u;
}

static void sbi_v02_call(void) {
    unsigned int eid = regs[17];
    unsigned int fid = regs[16];
    unsigned int a0 = regs[10];
    unsigned int a1 = regs[11];
    unsigned int a2 = regs[12];
    unsigned int err = 0u;
    unsigned int val = 0u;

    if (eid == 0x10u) { /* BASE */
        if (fid == 0u) {
            val = 2u; /* SBI v0.2 */
        } else if (fid == 1u) {
            val = 1u;
        } else if (fid == 2u) {
            val = 1u;
        } else if (fid == 3u) {
            val = (unsigned int)sbi_extension_supported(a0);
        } else if (fid == 4u || fid == 5u || fid == 6u) {
            val = 0u;
        } else {
            err = (unsigned int)-2;
        }
    } else if (eid == 0x54494d45u) { /* TIME */
        if (fid == 0u) {
            mtimecmp_lo = a0;
            mtimecmp_hi = a1;
            sbi_timer_armed = 1u;
        } else {
            err = (unsigned int)-2;
        }
    } else if (eid == 0x735049u) { /* IPI */
        if (fid != 0u) {
            err = (unsigned int)-2;
        } else if (a1 == 0xffffffffu || (a1 == 0u && (a0 & 1u))) {
            mip_sw |= MIP_SSIP;
        }
    } else if (eid == 0x52464e43u) { /* RFENCE */
        if (fid > 2u) {
            err = (unsigned int)-2;
        } else if (fid != 0u &&
                   (a1 == 0xffffffffu || (a1 == 0u && (a0 & 1u)))) {
            tlb_flush();
        }
    } else if (eid == 0x53525354u) { /* SRST */
        if (fid == 0u) {
            if (a0 == 0u)
                record_stop(SPIKE_STOP_POWERDOWN, BFVMN_TEST_POWEROFF,
                            BFVMN_TEST_BASE);
            else
                record_stop(SPIKE_STOP_REBOOT, BFVMN_TEST_REBOOT,
                            BFVMN_TEST_BASE);
        } else {
            err = (unsigned int)-2;
        }
    } else {
        err = (unsigned int)-2;
    }
    (void)a2;
    regs[10] = err;
    regs[11] = val;
}

static void sbi_call(void) {
    unsigned int eid = regs[17];
    if (eid <= 8u)
        sbi_legacy_call(eid);
    else
        sbi_v02_call();
}

/* ---- virtio-mmio block device ---- */

static int virtio_phys_read16(unsigned int addr, unsigned int *val) {
    if (!in_ram(addr, 2u))
        return 0;
    *val = ram_read(addr - RAM_BASE, 2u);
    return 1;
}

static int virtio_phys_write16(unsigned int addr, unsigned int val) {
    if (!in_ram(addr, 2u))
        return 0;
    ram_write(addr - RAM_BASE, 2u, val);
    return 1;
}

static int virtio_phys_read32(unsigned int addr, unsigned int *val) {
    if (!in_ram(addr, 4u))
        return 0;
    *val = ram_read(addr - RAM_BASE, 4u);
    return 1;
}

static int virtio_phys_write32(unsigned int addr, unsigned int val) {
    if (!in_ram(addr, 4u))
        return 0;
    ram_write(addr - RAM_BASE, 4u, val);
    return 1;
}

/* The caller validates the entire DMA and disk range before transferring. */
static int disk_transfer(unsigned int addr, unsigned int off,
                         unsigned int len, int to_guest) {
#ifdef SPIKE_HOST
    unsigned char *guest = (unsigned char *)guest_ram + (addr - RAM_BASE);
    if (host_disk_file) {
        if (fseek(host_disk_file, (long)off, SEEK_SET) != 0)
            return 0;
        if (to_guest)
            return fread(guest, 1, len, host_disk_file) == len;
        return fwrite(guest, 1, len, host_disk_file) == len;
    }
    if (to_guest)
        memcpy(guest, host_disk_snapshot + off, len);
    else
        memcpy(host_disk_snapshot + off, guest, len);
#else
    unsigned int guest_off = addr - RAM_BASE;
#if defined(BFVMN_LINUX_SYSCALLS) && BFVMN_LINUX_SYSCALLS
    if (disk_fd)
        ensure_pages(disk_fd, (unsigned char *)disk_ram, disk_present,
                     virtio_disk_sectors * VIRTIO_SECTOR_SIZE, off, off + len);
#endif
    /* Linux block DMA is normally word-aligned. Keep the byte path for
     * individual unaligned segments without imposing alignment on the ring. */
    if (((guest_off | off) & 3u) == 0u) {
        while (len >= 4u) {
            ensure_kernel_word(guest_off);
            if (to_guest)
                guest_ram[guest_off >> 2] = disk_ram[off >> 2];
            else
                disk_ram[off >> 2] = guest_ram[guest_off >> 2];
            guest_off += 4u;
            off += 4u;
            len -= 4u;
        }
    }
    while (len) {
        unsigned int shift = (off & 3u) * 8u;
        unsigned int word = disk_ram[off >> 2];
        if (to_guest) {
            ram_write8(guest_off, (word >> shift) & 0xffu);
        } else {
            unsigned int byte = ram_read8(guest_off);
            disk_ram[off >> 2] =
                (word & ~(0xffu << shift)) | (byte << shift);
        }
        guest_off++;
        off++;
        len--;
    }
#endif
    return 1;
}

static int disk_flush(void) {
#ifdef SPIKE_HOST
    if (host_disk_file) {
        if (fflush(host_disk_file) != 0)
            return 0;
#ifdef _WIN32
        return _commit(_fileno(host_disk_file)) == 0;
#else
        return fsync(fileno(host_disk_file)) == 0;
#endif
    }
#endif
    return 1;
}

static unsigned int virtio_ring_slot(unsigned int idx) {
    return idx & (virtio_queue_num - 1u);
}

static void virtio_complete(unsigned int head, unsigned int len) {
    unsigned int used_idx;
    unsigned int entry;
    if (!virtio_queue_used_lo || !virtio_queue_num ||
        virtio_queue_num > VIRTIO_QUEUE_MAX)
        return;
    if (!virtio_phys_read16(virtio_queue_used_lo + 2u, &used_idx))
        return;
    entry = virtio_queue_used_lo + 4u +
            virtio_ring_slot(used_idx) * 8u;
    virtio_phys_write32(entry, head);
    virtio_phys_write32(entry + 4u, len);
    virtio_phys_write16(virtio_queue_used_lo + 2u, used_idx + 1u);
    virtio_interrupt_status |= 1u;
}

static void virtio_handle_request(unsigned int head) {
    unsigned int idx = head;
    unsigned int steps = 0u;
    unsigned int desc_addr;
    unsigned int addr;
    unsigned int len;
    unsigned int flags;
    unsigned int next;
    unsigned int header_addr = 0u;
    unsigned int header_len = 0u;
    unsigned int req_type = 0u;
    unsigned int sector = 0u;
    unsigned int sector_hi = 0u;
    unsigned int addr_hi;
    unsigned int disk_off;
    unsigned int disk_end = virtio_disk_sectors * VIRTIO_SECTOR_SIZE;
    unsigned int status_addr = 0u;
    unsigned int status = 0u;
    unsigned int used_len = 0u;
    unsigned int have_status = 0u;
    unsigned int get_id_written = 0u;

    /* The head contains the 16-byte, device-readable request header. */
    desc_addr = virtio_queue_desc_lo + idx * 16u;
    if (!virtio_phys_read32(desc_addr, &addr) ||
        !virtio_phys_read32(desc_addr + 4u, &addr_hi) ||
        !virtio_phys_read32(desc_addr + 8u, &header_len) ||
        !virtio_phys_read16(desc_addr + 12u, &flags) ||
        !virtio_phys_read16(desc_addr + 14u, &next)) {
        virtio_complete(head, 0u);
        return;
    }
    header_addr = addr;
    if (addr_hi || header_len < 16u || flags != 1u ||
        !in_ram(header_addr, 16u)) {
        virtio_complete(head, 0u);
        return;
    }
    if (!virtio_phys_read32(header_addr, &req_type) ||
        !virtio_phys_read32(header_addr + 8u, &sector) ||
        !virtio_phys_read32(header_addr + 12u, &sector_hi)) {
        virtio_complete(head, 0u);
        return;
    }
    disk_off = sector * VIRTIO_SECTOR_SIZE;
    if (req_type <= 1u) {
        if (sector_hi || sector >= virtio_disk_sectors)
            status = 1u;
    } else if (req_type != 4u && req_type != 8u) {
        status = 2u; /* VIRTIO_BLK_S_UNSUPP */
    }

    idx = next;
    for (;;) {
        if (++steps >= virtio_queue_num) {
            status = 1u;
            break;
        }
        if (idx >= virtio_queue_num) {
            status = 1u;
            break;
        }
        desc_addr = virtio_queue_desc_lo + idx * 16u;
        if (!virtio_phys_read32(desc_addr, &addr) ||
            !virtio_phys_read32(desc_addr + 4u, &addr_hi) ||
            !virtio_phys_read32(desc_addr + 8u, &len) ||
            !virtio_phys_read16(desc_addr + 12u, &flags) ||
            !virtio_phys_read16(desc_addr + 14u, &next)) {
            status = 1u;
            break;
        }
        if (!(flags & 1u)) {
            /* Last descriptor is the 1-byte device-writable status. */
            if (!addr_hi && len && flags == 2u && in_ram(addr, 1u)) {
                status_addr = addr;
                have_status = 1u;
            }
            break;
        }
        idx = next;
        if (status)
            continue;
        if (addr_hi || (flags & ~3u) || !len || !in_ram(addr, len)) {
            status = 1u;
            continue;
        }
        if (req_type <= 1u) { /* IN / OUT */
            int to_guest = req_type == 0u;
            if (((flags & 2u) != 0u) != to_guest ||
                len > disk_end - disk_off ||
                !disk_transfer(addr, disk_off, len, to_guest)) {
                status = 1u;
            } else {
                disk_off += len;
                if (to_guest)
                    used_len += len;
            }
        } else if (req_type == 8u) { /* GET_ID */
            static const char id[] = "bfvmn-disk";
            unsigned int i;
            if (!(flags & 2u)) {
                status = 1u;
                continue;
            }
            for (i = 0u; i < len && get_id_written < 20u; i++) {
                unsigned int ch = get_id_written < sizeof(id) ?
                    (unsigned int)(unsigned char)id[get_id_written] : 0u;
                ram_write8(addr - RAM_BASE + i, ch);
                get_id_written++;
                used_len++;
            }
        } else { /* FLUSH has no data descriptors. */
            status = 1u;
        }
    }
    if (!have_status) {
        virtio_complete(head, used_len);
        return;
    }
    if (status == 0u && req_type == 4u && !disk_flush())
        status = 1u;
    ram_write8(status_addr - RAM_BASE, status);
    used_len += 1u;
    virtio_complete(head, used_len);
}

static void virtio_process_queue(void) {
    unsigned int avail_idx;
    unsigned int processed = 0u;
    if (!(virtio_status & 4u) || !virtio_queue_ready || !virtio_disk_sectors)
        return;
    if (!virtio_queue_num || virtio_queue_num > VIRTIO_QUEUE_MAX ||
        (virtio_queue_num & (virtio_queue_num - 1u)) ||
        virtio_queue_desc_hi || virtio_queue_avail_hi || virtio_queue_used_hi ||
        (virtio_queue_desc_lo & 15u) || (virtio_queue_avail_lo & 1u) ||
        (virtio_queue_used_lo & 3u) ||
        !in_ram(virtio_queue_desc_lo, virtio_queue_num * 16u) ||
        !in_ram(virtio_queue_avail_lo, 4u + virtio_queue_num * 2u) ||
        !in_ram(virtio_queue_used_lo, 4u + virtio_queue_num * 8u))
        return;
    if (!virtio_phys_read16(virtio_queue_avail_lo + 2u, &avail_idx))
        return;
    if (((avail_idx - virtio_last_avail) & 0xffffu) > virtio_queue_num)
        return;
    while (virtio_last_avail != avail_idx) {
        unsigned int slot = virtio_ring_slot(virtio_last_avail);
        unsigned int head;
        if (++processed > VIRTIO_QUEUE_MAX)
            break;
        if (!virtio_phys_read16(virtio_queue_avail_lo + 4u + slot * 2u,
                                &head))
            break;
        virtio_last_avail = (virtio_last_avail + 1u) & 0xffffu;
        if (head < virtio_queue_num)
            virtio_handle_request(head);
    }
}

static unsigned int virtio_read_config(unsigned int off, unsigned int size) {
    unsigned int rel = off - 0x100u;
    unsigned int word_idx = rel >> 2;
    unsigned int shift = (rel & 3u) * 8u;
    unsigned int word = 0u;
    if (word_idx == 0u)
        word = virtio_disk_sectors;
    else if (word_idx == 1u)
        word = 0u;
    else
        return 0u;
    if (size == 4u)
        return word;
    if (size == 2u)
        return (word >> shift) & 0xffffu;
    if (size == 1u)
        return (word >> shift) & 0xffu;
    return 0u;
}

static unsigned int virtio_read32(unsigned int off) {
    if (off == 0x000u)
        return 0x74726976u; /* magic "virt" */
    if (off == 0x004u)
        return 2u; /* modern virtio-mmio */
    if (off == 0x008u)
        return virtio_disk_sectors ? 2u : 0u; /* block device or empty slot */
    if (off == 0x00cu)
        return 0x554d4551u;
    if (off == 0x010u) {
        if (virtio_features_sel == 1u)
            return 1u; /* VIRTIO_F_VERSION_1 */
#ifdef SPIKE_HOST
        if (virtio_features_sel == 0u && host_disk_file)
            return VIRTIO_BLK_F_FLUSH;
#endif
        return 0u;
    }
    if (off == 0x034u)
        return virtio_queue_sel == 0u ? VIRTIO_QUEUE_MAX : 0u;
    if (off == 0x038u)
        return virtio_queue_num;
    if (off == 0x044u)
        return virtio_queue_ready;
    if (off == 0x060u)
        return virtio_interrupt_status;
    if (off == 0x070u)
        return virtio_status;
    if (off == 0x0fcu)
        return 0u; /* config generation */
    if (off >= 0x100u && off < 0x108u)
        return virtio_read_config(off, 4u);
    return 0u;
}

static void virtio_reset(void) {
    virtio_status = 0u;
    virtio_features_sel = 0u;
    virtio_driver_features_sel = 0u;
    virtio_driver_features_lo = 0u;
    virtio_driver_features_hi = 0u;
    virtio_queue_sel = 0u;
    virtio_queue_num = 0u;
    virtio_queue_ready = 0u;
    virtio_queue_desc_lo = 0u;
    virtio_queue_desc_hi = 0u;
    virtio_queue_avail_lo = 0u;
    virtio_queue_avail_hi = 0u;
    virtio_queue_used_lo = 0u;
    virtio_queue_used_hi = 0u;
    virtio_interrupt_status = 0u;
    virtio_last_avail = 0u;
}

static void virtio_write32(unsigned int off, unsigned int val) {
    if (off == 0x014u) {
        virtio_features_sel = val;
        return;
    }
    if (off == 0x020u) {
        if (virtio_driver_features_sel == 0u)
            virtio_driver_features_lo = val;
        else
            virtio_driver_features_hi = val;
        return;
    }
    if (off == 0x024u) {
        virtio_driver_features_sel = val;
        return;
    }
    if (off == 0x030u) {
        virtio_queue_sel = val;
        return;
    }
    if (off == 0x038u) {
        virtio_queue_num = val;
        return;
    }
    if (off == 0x044u) {
        virtio_queue_ready = val ? 1u : 0u;
        if (!val)
            virtio_last_avail = 0u;
        return;
    }
    if (off == 0x050u) {
        if (val == 0u)
            virtio_process_queue();
        return;
    }
    if (off == 0x064u) {
        virtio_interrupt_status &= ~val;
        return;
    }
    if (off == 0x070u) {
        if (val == 0u)
            virtio_reset();
        else
            virtio_status = val;
        return;
    }
    if (off == 0x080u) {
        virtio_queue_desc_lo = val;
        return;
    }
    if (off == 0x084u) {
        virtio_queue_desc_hi = val;
        return;
    }
    if (off == 0x090u) {
        virtio_queue_avail_lo = val;
        return;
    }
    if (off == 0x094u) {
        virtio_queue_avail_hi = val;
        return;
    }
    if (off == 0x0a0u) {
        virtio_queue_used_lo = val;
        return;
    }
    if (off == 0x0a4u) {
        virtio_queue_used_hi = val;
        return;
    }
}

/* ---- bus ---- */

static SPIKE_COLD_PATH unsigned int mmio_read(unsigned int addr, unsigned int size) {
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
    if (addr >= VIRTIO_BASE && addr - VIRTIO_BASE <= VIRTIO_SIZE - size) {
        unsigned int off = addr - VIRTIO_BASE;
        if (size == 4u)
            return virtio_read32(off);
        if (off >= 0x100u)
            return virtio_read_config(off, size);
        return 0;
    }
    return 0;
}

static SPIKE_COLD_PATH void mmio_write(unsigned int addr, unsigned int size, unsigned int val) {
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
    if (addr >= VIRTIO_BASE && addr - VIRTIO_BASE <= VIRTIO_SIZE - size) {
        if (size == 4u)
            virtio_write32(addr - VIRTIO_BASE, val);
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

static int is_mmio(unsigned int addr, unsigned int size) {
    if (addr >= CLINT_BASE && addr - CLINT_BASE <= CLINT_SIZE - size)
        return 1;
    if (addr >= PLIC_BASE && addr - PLIC_BASE <= PLIC_SIZE - size)
        return 1;
    if (addr >= UART_BASE && addr - UART_BASE <= UART_SIZE - size)
        return 1;
    if (addr >= VIRTIO_BASE && addr - VIRTIO_BASE <= VIRTIO_SIZE - size)
        return 1;
    if (addr >= BFVMN_TEST_BASE &&
        addr - BFVMN_TEST_BASE <= BFVMN_TEST_SIZE - size)
        return 1;
    return 0;
}

/* ---- Sv32 MMU ---- */

/* Check leaf permissions and update the accessed and dirty bits in RAM. */
static int pte_access_ok(unsigned int pte, unsigned int access,
                         unsigned int pte_addr, unsigned int effective_priv) {
    unsigned int u = (pte & PTE_U) ? 1u : 0u;
    unsigned int need_r = (access & ACCESS_READ) != 0u;
    unsigned int need_w = (access & ACCESS_WRITE) != 0u;
    unsigned int need_x = (access & ACCESS_EXEC) != 0u;
    unsigned int newpte = pte;

    if (need_w && !(pte & PTE_W))
        return 0;
    if (need_r &&
        !(pte & (PTE_R | ((mstatus & MSTATUS_MXR) ? PTE_X : 0u))))
        return 0;
    if (need_x && !(pte & PTE_X))
        return 0;

    if (effective_priv == 0u) {
        if (!u)
            return 0;
    } else {
        if (need_x) {
            if (u)
                return 0;
        } else if (u && !(mstatus & MSTATUS_SUM)) {
            return 0;
        }
    }

    if (!(newpte & PTE_A))
        newpte |= PTE_A;
    if (need_w && !(newpte & PTE_D))
        newpte |= PTE_D;
    if (newpte != pte)
        ram_write(pte_addr - RAM_BASE, 4u, newpte);
    return 1;
}

/* Return the trap cause on failure. Sv32 PPNs can address 34 bits, but
 * addresses above 32 bits have no backing on this machine. */
static SPIKE_COLD_PATH unsigned int walk_sv32(unsigned int va, unsigned int access,
                              unsigned int effective_priv,
                              unsigned int *pa_out) {
    unsigned int ppn;
    unsigned int page_fault;
    unsigned int access_fault;
    int level;

    if (access == ACCESS_EXEC) {
        page_fault = CAUSE_INST_PAGE_FAULT;
        access_fault = CAUSE_INSTRUCTION_FAULT;
    } else if (access & ACCESS_WRITE) {
        page_fault = CAUSE_STORE_PAGE_FAULT;
        access_fault = CAUSE_STORE_ACCESS;
    } else {
        page_fault = CAUSE_LOAD_PAGE_FAULT;
        access_fault = CAUSE_LOAD_ACCESS;
    }
    ppn = satp & 0x3fffffu;
    for (level = 1; level >= 0; level--) {
        unsigned int vpn = (va >> (12 + 10 * level)) & 0x3ffu;
        unsigned int pte_addr = (ppn << 12) + vpn * 4u;
        unsigned int pte;
        if (ppn > 0xfffffu || !in_ram(pte_addr, 4u))
            return access_fault;
        ensure_kernel_word(pte_addr - RAM_BASE);
        pte = guest_ram[(pte_addr - RAM_BASE) >> 2];
        if (!(pte & PTE_V) || ((pte & PTE_W) && !(pte & PTE_R)))
            return page_fault;
        ppn = pte >> 10;
        if (pte & (PTE_R | PTE_X)) {
            unsigned int offset_mask = level ? 0x3fffffu : 0xfffu;
            if ((level && (ppn & 0x3ffu)) ||
                !pte_access_ok(pte, access, pte_addr, effective_priv))
                return page_fault;
            if (ppn > 0xfffffu)
                return access_fault;
            *pa_out = (ppn << 12) | (va & offset_mask);
            return 0u;
        }
        if (pte & (PTE_U | PTE_A | PTE_D))
            return page_fault;
    }
    return page_fault;
}

static SPIKE_INLINE unsigned int translate_data(unsigned int va, unsigned int access,
                                   unsigned int *pa_out) {
    unsigned int effective_priv = priv;
    unsigned int index;
    unsigned int tag;
    unsigned int old_tag;
    unsigned int cause;

    if (priv == 3u && (mstatus & MSTATUS_MPRV))
        effective_priv = (mstatus & MSTATUS_MPP_MASK) >> MSTATUS_MPP_SHIFT;
    if (effective_priv == 3u || !(satp >> 31)) {
        *pa_out = va;
        return 0u;
    }
    tag = (va & PAGE_MASK) | (effective_priv << 3) | TLB_VALID |
          ((mstatus & (MSTATUS_SUM | MSTATUS_MXR)) >> 12);
    index = (va >> 12) & TLB_MASK;
    old_tag = tlb_tag[index];
    if ((old_tag & ~TLB_PERMISSIONS) == tag && (old_tag & access) == access) {
        *pa_out = tlb_base[index] | (va & 0xfffu);
        return 0u;
    }
    cause = walk_sv32(va, access, effective_priv, pa_out);
    if (!cause) {
        /* A first store must walk if the entry was filled by a read, so
         * any hardware dirty-bit update uses the current leaf PTE. */
        /* Neither shortcut may survive replacement of its backing entry. */
        load_page = store_page = INVALID_PAGE;
        tlb_tag[index] = tag | access | ACCESS_READ;
        tlb_base[index] = *pa_out & PAGE_MASK;
    }
    return cause;
}

static SPIKE_COLD_PATH unsigned int translate_fetch(unsigned int va, unsigned int *pa_out) {
    unsigned int index;
    unsigned int tag;
    unsigned int cause;

    if (priv == 3u || !(satp >> 31)) {
        *pa_out = va;
        return 0u;
    }
    index = (va >> 12) & (FETCH_ENTRIES - 1u);
    tag = (va & PAGE_MASK) + fetch_epoch + priv + 1u;
    if (fetch_tags[index] == tag) {
        *pa_out = fetch_biases[index] + va;
        return 0u;
    }
    cause = walk_sv32(va, ACCESS_EXEC, priv, pa_out);
    if (!cause) {
        fetch_tags[index] = tag;
        fetch_biases[index] = *pa_out - va;
    }
    return cause;
}

/* On a split access, report the first failing byte to the trap handler. */
static SPIKE_COLD_PATH unsigned int mem_read(unsigned int *addr, unsigned int size,
                             unsigned int *val) {
    unsigned int va = *addr;
    unsigned int pa;
    unsigned int v = 0u;
    unsigned int i;
    unsigned int cause;

    if ((va & 0xfffu) <= 0x1000u - size) {
        cause = translate_data(va, ACCESS_READ, &pa);
        if (cause)
            return cause;
        if (in_ram(pa, size)) {
            *val = ram_read(pa - RAM_BASE, size);
            load_page = va & PAGE_MASK;
            load_bias = pa - RAM_BASE - va;
            return 0u;
        }
        if ((pa & (size - 1u)) == 0u && is_mmio(pa, size)) {
            *val = mmio_read(pa, size);
            return 0u;
        }
        return CAUSE_LOAD_ACCESS;
    }

    for (i = 0u; i < size; i++) {
        cause = translate_data(va + i, ACCESS_READ, &pa);
        if (cause) {
            *addr = va + i;
            return cause;
        }
        if (in_ram(pa, 1u)) {
            v |= ram_read8(pa - RAM_BASE) << (i * 8u);
        } else {
            *addr = va + i;
            return CAUSE_LOAD_ACCESS;
        }
    }
    *val = v;
    return 0u;
}

static void ram_store(unsigned int pa, unsigned int size, unsigned int val) {
    ram_write(pa - RAM_BASE, size, val);
    if (reservation_valid &&
        (pa - reservation_addr < 4u || reservation_addr - pa < size))
        reservation_valid = 0u;
}

static SPIKE_COLD_PATH unsigned int mem_write(unsigned int *addr, unsigned int size,
                              unsigned int val) {
    unsigned int va = *addr;
    unsigned int pa;
    unsigned int i;
    unsigned int cause;

    if ((va & 0xfffu) <= 0x1000u - size) {
        cause = translate_data(va, ACCESS_WRITE, &pa);
        if (cause)
            return cause;
        if (in_ram(pa, size)) {
            ram_store(pa, size, val);
            store_page = va & PAGE_MASK;
            store_bias = pa - RAM_BASE - va;
            return 0u;
        }
        if ((pa & (size - 1u)) == 0u && is_mmio(pa, size)) {
            mmio_write(pa, size, val);
            return 0u;
        }
        return CAUSE_STORE_ACCESS;
    }

    for (i = 0u; i < size; i++) {
        cause = translate_data(va + i, ACCESS_WRITE, &pa);
        if (cause) {
            *addr = va + i;
            return cause;
        }
        if (in_ram(pa, 1u)) {
            ram_store(pa, 1u, val >> (i * 8u));
        } else {
            *addr = va + i;
            return CAUSE_STORE_ACCESS;
        }
    }
    return 0u;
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
        return mstatus & SSTATUS_MASK;
    if (csr == 0x104u)
        return mie & mideleg;
    if (csr == 0x105u)
        return stvec;
    if (csr == 0x106u)
        return scounteren;
    if (csr == 0x140u)
        return sscratch;
    if (csr == 0x141u)
        return sepc;
    if (csr == 0x142u)
        return scause;
    if (csr == 0x143u)
        return stval;
    if (csr == 0x144u)
        return get_mip() & mideleg;
    if (csr == 0x180u)
        return satp;
    if (csr == 0x302u)
        return medeleg;
    if (csr == 0x303u)
        return mideleg;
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
        mstatus = (mstatus & ~SSTATUS_MASK) | (val & SSTATUS_MASK);
        return;
    }
    if (csr == 0x104u) {
        mie = (mie & ~mideleg) | (val & mideleg);
        return;
    }
    if (csr == 0x105u) {
        stvec = val;
        return;
    }
    if (csr == 0x106u) {
        scounteren = val;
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
    if (csr == 0x144u) {
        mip_sw = (mip_sw & ~MIP_SSIP) | (val & MIP_SSIP);
        return;
    }
    if (csr == 0x180u) {
        satp = val;
        tlb_flush();
        return;
    }
    if (csr == 0x302u) {
        medeleg = val;
        return;
    }
    if (csr == 0x303u) {
        mideleg = val;
        return;
    }
}

/* ---- traps ---- */

/* M-mode trap entry disables M-mode interrupts. Only a SYSTEM instruction can
 * enable them again, and it synchronizes counters before changing state. */
static unsigned int trap_m(unsigned int epc, unsigned int cause,
                           unsigned int tval, int interrupt) {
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

static unsigned int trap_s(unsigned int epc, unsigned int cause,
                           unsigned int tval, int interrupt) {
    unsigned int old_sie;
    sepc = epc;
    scause = (interrupt ? 0x80000000u : 0u) | cause;
    stval = tval;
    old_sie = (mstatus & MSTATUS_SIE) ? 1u : 0u;
    mstatus &= ~(MSTATUS_SIE | MSTATUS_SPIE);
    mstatus |= old_sie << 5;
    mstatus &= ~MSTATUS_SPP;
    mstatus |= (priv & 1u) << 8;
    priv = 1u;
    reservation_valid = 0u;
    if (interrupt && (stvec & 3u) == 1u)
        return (stvec & ~3u) + 4u * cause;
    return stvec & ~3u;
}

static unsigned int take_trap(unsigned int epc, unsigned int cause,
                              unsigned int tval, int interrupt) {
    invalidate_ram_pages();
    if (priv < 3u) {
        unsigned int deleg = interrupt ? mideleg : medeleg;
        if ((deleg >> cause) & 1u)
            return trap_s(epc, cause, tval, interrupt);
    }
    return trap_m(epc, cause, tval, interrupt);
}

/* ---- instruction execution ---- */

static void set_rd(unsigned int rd, unsigned int val) {
    if (rd)
        regs[rd] = val;
}

static SPIKE_INLINE unsigned int exec_insn(unsigned int insn, unsigned int cur_pc) {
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
                return take_trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
            }
            res = a << shamt;
        } else {
            if (funct7 == 0u)
                res = a >> shamt;
            else if (funct7 == 0x20u)
                res = (unsigned int)((int)a >> shamt);
            else {
                return take_trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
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
                    return take_trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
                }
            } else if (funct3 == 6u)
                res = a | b;
            else
                res = a & b;
        }
        set_rd(rd, res);
    } else if (opcode == 0x03u) { /* LOAD */
        unsigned int addr = regs[rs1] + (unsigned int)sext12(insn >> 20);
        unsigned int v = 0u;
        unsigned int cause;
        if (funct3 == 2u && (addr & WORD_PAGE_MASK) == load_page) {
            set_rd(rd, guest_ram[(addr + load_bias) >> 2]);
        } else if (funct3 == 4u && (addr & PAGE_MASK) == load_page) {
#ifdef SPIKE_HOST
            set_rd(rd, ram_read8(addr + load_bias));
#else
            /* RV32 stores the four byte lanes in little-endian order. */
            set_rd(rd, ((unsigned char *)guest_ram)[addr + load_bias]);
#endif
        } else if (funct3 == 0u) {
            cause = mem_read(&addr, 1u, &v);
            if (cause)
                return take_trap(cur_pc, cause, addr, 0);
            set_rd(rd, (unsigned int)((int)(v << 24) >> 24));
        } else if (funct3 == 1u) {
            cause = mem_read(&addr, 2u, &v);
            if (cause)
                return take_trap(cur_pc, cause, addr, 0);
            set_rd(rd, (unsigned int)((int)(v << 16) >> 16));
        } else if (funct3 == 2u) {
            cause = mem_read(&addr, 4u, &v);
            if (cause)
                return take_trap(cur_pc, cause, addr, 0);
            set_rd(rd, v);
        } else if (funct3 == 4u) {
            cause = mem_read(&addr, 1u, &v);
            if (cause)
                return take_trap(cur_pc, cause, addr, 0);
            set_rd(rd, v & 0xffu);
        } else if (funct3 == 5u) {
            cause = mem_read(&addr, 2u, &v);
            if (cause)
                return take_trap(cur_pc, cause, addr, 0);
            set_rd(rd, v & 0xffffu);
        } else {
            return take_trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
        }
    } else if (opcode == 0x23u) { /* STORE */
        /* Sign-extend the high field before adding the disjoint low bits. */
        unsigned int high = (unsigned int)((int)insn >> 25) << 5;
        unsigned int addr = regs[rs1] + high + rd;
        unsigned int cause;
        /* ram_store checks overlapping physical aliases for LR/SC. */
        if (funct3 == 2u && (addr & WORD_PAGE_MASK) == store_page &&
            !reservation_valid) {
            guest_ram[(addr + store_bias) >> 2] = regs[rs2];
            return next_pc;
        }
        if (funct3 == 0u)
            cause = mem_write(&addr, 1u, regs[rs2]);
        else if (funct3 == 1u)
            cause = mem_write(&addr, 2u, regs[rs2]);
        else if (funct3 == 2u)
            cause = mem_write(&addr, 4u, regs[rs2]);
        else
            return take_trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
        if (cause)
            return take_trap(cur_pc, cause, addr, 0);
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
            return take_trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
        }
        if (take) {
            unsigned int sign = (unsigned int)((int)insn >> 31) << 12;
            next_pc = cur_pc + sign + ((rd & 1u) << 11) +
                      ((funct7 & 0x3fu) << 5) + (rd & 0x1eu);
        }
    } else if (opcode == 0x6fu) { /* JAL */
        unsigned int sign = (unsigned int)((int)insn >> 31) << 20;
        unsigned int target = cur_pc + sign + (insn & 0xff000u) +
                              ((rs2 & 1u) << 11) + ((insn >> 20) & 0x7feu);
        set_rd(rd, cur_pc + 4u);
        next_pc = target;
    } else if (opcode == 0x67u) { /* JALR */
        unsigned int target;
        if (funct3 != 0u) {
            return take_trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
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
        invalidate_ram_pages();
        sync_counters();
        if (funct3 == 0u) {
            if (insn == 0x00000073u) { /* ECALL */
                if (priv == 1u) {
                    sbi_call();
                } else if (priv == 0u) {
                    return take_trap(cur_pc, CAUSE_ECALL_U, 0, 0);
                } else {
                    return take_trap(cur_pc, CAUSE_ECALL_M, 0, 0);
                }
            } else if (insn == 0x00100073u) { /* EBREAK */
                return take_trap(cur_pc, CAUSE_BREAKPOINT, cur_pc, 0);
            } else if (insn == 0x30200073u) { /* MRET */
                unsigned int mpp;
                unsigned int mpie;
                if (priv < 3u) {
                    return take_trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
                }
                mpp = (mstatus >> MSTATUS_MPP_SHIFT) & 3u;
                mpie = (mstatus & MSTATUS_MPIE) ? 1u : 0u;
                mstatus &= ~MSTATUS_MIE;
                mstatus |= mpie << 3;
                mstatus |= MSTATUS_MPIE;
                mstatus &= ~MSTATUS_MPP_MASK;
                if (mpp != 3u)
                    mstatus &= ~MSTATUS_MPRV;
                priv = mpp;
                next_pc = mepc;
            } else if (insn == 0x10200073u) { /* SRET */
                unsigned int spp;
                unsigned int spie;
                if (priv < 1u) {
                    return take_trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
                }
                spp = (mstatus >> 8) & 1u;
                spie = (mstatus & MSTATUS_SPIE) ? 1u : 0u;
                mstatus &= ~(MSTATUS_SIE | MSTATUS_SPIE);
                mstatus |= spie << 1;
                mstatus |= MSTATUS_SPIE;
                mstatus &= ~MSTATUS_SPP;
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
            } else if (funct7 == 0x09u && rd == 0u) {
                if (priv < 1u)
                    return take_trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
                /* Address and ASID operands are ignored by this small TLB. */
                tlb_flush();
            } else {
                return take_trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
            }
        } else {
            unsigned int csr = (insn >> 20) & 0xfffu;
            unsigned int src = (funct3 & 4u) ? rs1 : regs[rs1];
            unsigned int old;
            unsigned int nv;
            int do_write = 1;
            if (((csr >> 8) & 3u) > priv) {
                return take_trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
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
                return take_trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
            }
            if (do_write)
                csr_write(csr, nv);
            set_rd(rd, old);
        }
    } else if (opcode == 0x2fu) { /* AMO */
        unsigned int funct5 = insn >> 27;
        unsigned int addr = regs[rs1];
        unsigned int access = funct5 == 0x02u ? ACCESS_READ : ACCESS_WRITE;
        unsigned int pa;
        unsigned int cause;
        if (funct3 != 2u || (funct5 == 0x02u && rs2 != 0u) ||
            (funct5 > 0x03u && funct5 != 0x04u && funct5 != 0x08u &&
             funct5 != 0x0cu && funct5 != 0x10u && funct5 != 0x14u &&
             funct5 != 0x18u && funct5 != 0x1cu))
            return take_trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
        if (addr & 3u)
            return take_trap(cur_pc, access == ACCESS_READ ?
                             CAUSE_MISALIGNED_LOAD : CAUSE_MISALIGNED_STORE,
                             addr, 0);
        cause = translate_data(addr, access, &pa);
        if (cause)
            return take_trap(cur_pc, cause, addr, 0);
        if (!in_ram(pa, 4u))
            return take_trap(cur_pc, access == ACCESS_READ ?
                             CAUSE_LOAD_ACCESS : CAUSE_STORE_ACCESS, addr, 0);
        if (funct5 == 0x02u) { /* LR.W */
            reservation_valid = 1u;
            reservation_addr = pa;
            set_rd(rd, ram_read(pa - RAM_BASE, 4u));
        } else if (funct5 == 0x03u) { /* SC.W */
            if (reservation_valid && reservation_addr == pa) {
                ram_store(pa, 4u, regs[rs2]);
                set_rd(rd, 0u);
            } else {
                set_rd(rd, 1u);
            }
            reservation_valid = 0u;
        } else {
            unsigned int old = ram_read(pa - RAM_BASE, 4u);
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
            else /* AMOMAXU.W */
                nv = (old > b) ? old : b;
            ram_store(pa, 4u, nv);
            set_rd(rd, old);
        }
    } else {
        return take_trap(cur_pc, CAUSE_ILLEGAL_INSN, insn, 0);
    }
    return next_pc;
}

static unsigned int highest_m_interrupt(unsigned int pending) {
    if (pending & MIE_MEIE)
        return 11u;
    if (pending & MIE_MSIE)
        return 3u;
    if (pending & MIE_MTIE)
        return 7u;
    return 0;
}

static unsigned int highest_s_interrupt(unsigned int pending) {
    if (pending & MIE_SEIE)
        return 9u;
    if (pending & MIE_SSIE)
        return 1u;
    if (pending & MIE_STIE)
        return 5u;
    return 0;
}

/* ---- reset and main loop ---- */

static void reset_cpu(void) {
    /* All other state is zero-initialized in .bss and this runs once. */
    invalidate_ram_pages();
    pc = RAM_BASE + kernel_load_offset;
    if (kernel_load_offset != 0u) {
        /* S-mode Linux image: M-mode firmware state is preconfigured. */
        priv = 1u;
        mstatus = 0u;
        medeleg = 0xb1ffu;
        mideleg = 0x222u;
        mcounteren = 7u;
        scounteren = 7u;
    } else {
        /* Bare-metal M-mode image (nommu test kernel). */
        priv = 3u;
        mstatus = 0u;
        medeleg = 0u;
        mideleg = 0u;
        mcounteren = 0u;
        scounteren = 0u;
    }
    satp = 0u;
    mtimecmp_lo = 0xffffffffu;
    mtimecmp_hi = 0xffffffffu;
    sbi_timer_armed = 0u;
    regs[10] = 0u;          /* a0 = hartid */
    regs[11] = DTB_ADDR;    /* a1 = DTB */
    regs[12] = 0u;          /* a2 = 0 */
    uart_input_armed = 0u;
    uart_boot_match = 0u;
    uart_boot_seen = 0u;
    uart_prompt_pending = 0u;
    virtio_reset();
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
#ifndef SPIKE_HOST
/* Hoisting address constants across the large decode loop spills them
 * to the RV32 stack, turning cheap immediates into dynamic BF loads. */
#pragma GCC push_options
#pragma GCC optimize("no-move-loop-invariants,no-tree-loop-im,no-gcse")
#endif
static SPIKE_COLD_PATH unsigned int run_guest(unsigned int max_steps) {
    unsigned int next_progress = spike_progress_steps;
    unsigned int cur_pc = pc;
    guest_steps = 0u;
    batch_size = 0u;
    ticks_left = 0u;
    for (;;) {
        unsigned int insn;
        if (!ticks_left) {
            unsigned int pending;
            /* MMIO and SYSTEM both call sync_counters before record_stop.
             * Retiring that instruction therefore always ends the batch. */
            if (stop_reason) {
                sync_counters();
                pc = cur_pc;
                return guest_steps;
            }
            uart_update();
            sync_counters();
            if (spike_progress_steps && guest_steps == next_progress) {
                log_progress(cur_pc);
                next_progress += spike_progress_steps;
                if (next_progress < guest_steps)
                    next_progress = 0xffffffffu;
            }
            if (max_steps && guest_steps >= max_steps) {
                stop_reason = SPIKE_STOP_LIMIT;
                pc = cur_pc;
                return guest_steps;
            }
            pending = get_mip() & mie;
            if (priv == 3u) {
                if ((mstatus & MSTATUS_MIE) && (pending & ~mideleg)) {
                    unsigned int cause = highest_m_interrupt(pending & ~mideleg);
                    if (cause) {
                        cur_pc = take_trap(cur_pc, cause, 0, 1);
                        continue;
                    }
                }
            } else {
                if (pending & ~mideleg) {
                    unsigned int cause = highest_m_interrupt(pending & ~mideleg);
                    if (cause) {
                        cur_pc = take_trap(cur_pc, cause, 0, 1);
                        continue;
                    }
                }
                if ((pending & mideleg) &&
                    (priv == 0u || (mstatus & MSTATUS_SIE))) {
                    unsigned int cause = highest_s_interrupt(pending & mideleg);
                    if (cause) {
                        cur_pc = take_trap(cur_pc, cause, 0, 1);
                        continue;
                    }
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
        if ((cur_pc & WORD_PAGE_MASK) != code_page) {
            unsigned int fetch_pa;
            unsigned int cause;
            if (cur_pc & 3u) {
                cur_pc = take_trap(cur_pc, CAUSE_MISALIGNED_FETCH, cur_pc, 0);
                continue;
            }
            cause = translate_fetch(cur_pc, &fetch_pa);
            if (cause) {
                cur_pc = take_trap(cur_pc, cause, cur_pc, 0);
                continue;
            }
            if (!in_ram(fetch_pa, 4u)) {
                cur_pc = take_trap(cur_pc, CAUSE_INSTRUCTION_FAULT, cur_pc, 0);
                continue;
            }
            ensure_kernel_word(fetch_pa - RAM_BASE);
            code_page = cur_pc & PAGE_MASK;
            code_bias = fetch_pa - RAM_BASE - cur_pc;
        }
        /* Cache the translation only. Stores and DMA may change code. */
        insn = guest_ram[(cur_pc + code_bias) >> 2];
        cur_pc = exec_insn(insn, cur_pc);
        ticks_left--;
    }
}

#ifndef SPIKE_HOST
#pragma GCC pop_options
#endif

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

/* The FDT header stores the magic and total size in big-endian order. */
static int dtb_header_valid(unsigned int off, unsigned int len) {
    unsigned int total;
    if (len < 40u || ram_read(off, 4u) != 0xedfe0dd0u)
        return 0;
    total = (ram_read8(off + 4u) << 24) | (ram_read8(off + 5u) << 16) |
            (ram_read8(off + 6u) << 8) | ram_read8(off + 7u);
    return total >= 40u && total <= len;
}

static unsigned int truncated_hex_kernel(void) {
    spike_log_reset();
    spike_log_str("spike: hex input truncated before the declared kernel length");
    spike_log_flush();
    return 0;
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
    unsigned int hdr_words[4];
    unsigned int hdr_bytes;
    unsigned int hdr_read;
    unsigned int load_off;
    unsigned int max_kernel;
    unsigned int klen;
    unsigned int off;
    unsigned int dtb_off;
    unsigned int dtb_bytes;
    unsigned int next_report;
    unsigned int i;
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
    max_kernel = DTB_ADDR - RAM_BASE;
    if (klen == 0u || klen > max_kernel) {
        spike_log_reset();
        spike_log_str("spike: invalid kernel length");
        spike_log_flush();
        return 0;
    }
    spike_log_reset();
    spike_log_str("spike: kernel bytes=");
    spike_log_dec(klen);
    spike_log_flush();

    hdr_bytes = klen < 16u ? klen : 16u;
    for (i = 0u; i < 4u; i++)
        hdr_words[i] = 0u;
    hdr_read = 0u;
    while (hdr_read < hdr_bytes) {
        b = read_hex_byte();
        if (b < 0)
            return truncated_hex_kernel();
        hdr_words[hdr_read >> 2] |= ((unsigned int)b) <<
            ((hdr_read & 3u) * 8u);
        hdr_read++;
    }
    load_off = 0u;
    if (hdr_read >= 12u) {
        load_off = hdr_words[2];
        if (load_off > max_kernel || (load_off & 0xfffu) != 0u)
            load_off = 0u;
    }
    if (load_off + klen > max_kernel) {
        spike_log_reset();
        spike_log_str("spike: kernel overlaps DTB");
        spike_log_flush();
        return 0;
    }
    kernel_load_offset = load_off;
    for (i = 0u; i < hdr_read; i++)
        ram_write8(load_off + i,
                   (hdr_words[i >> 2] >> ((i & 3u) * 8u)) & 0xffu);
    off = hdr_read;
    next_report = 65536u;
    while (off + 4u <= klen) {
        b0 = read_hex_byte();
        b1 = read_hex_byte();
        b2 = read_hex_byte();
        b3 = read_hex_byte();
        if (b0 < 0 || b1 < 0 || b2 < 0 || b3 < 0)
            return truncated_hex_kernel();
        guest_ram[(load_off + off) >> 2] = (unsigned int)b0 |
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
            return truncated_hex_kernel();
        ram_write8(load_off + off, (unsigned int)b);
        off++;
    }
    spike_log_reset();
    spike_log_str("spike: kernel loaded ");
    spike_log_dec(off);
    spike_log_str(" bytes at offset ");
    spike_log_dec(load_off);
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
    if (!dtb_header_valid(dtb_off, dtb_bytes)) {
        spike_log_reset();
        spike_log_str("spike: incomplete or invalid device tree");
        spike_log_flush();
        return 0;
    }
    spike_log_reset();
    spike_log_str("spike: dtb loaded ");
    spike_log_dec(dtb_bytes);
    spike_log_str(" bytes");
    spike_log_flush();
    return klen;
}

#if !defined(SPIKE_HOST) && defined(BFVMN_LINUX_SYSCALLS) && BFVMN_LINUX_SYSCALLS
/* Size checks precede narrowing to the RV32 offset used by the machine. */
static int open_image(const char *path, unsigned int capacity, unsigned int *size) {
    struct linux_stat64 st;
    int fd;
    spike_log_reset();
    spike_log_str("spike: open ");
    spike_log_str(path);
    spike_log_flush();
    fd = (int)linux_openat(LINUX_AT_FDCWD, path, LINUX_O_RDONLY, 0);
    if (fd < 0)
        return -1;
    if (linux_fstat(fd, &st) < 0 || st.st_size <= 0 || st.st_size > capacity) {
        linux_close(fd);
        return -1;
    }
    *size = (unsigned int)st.st_size;
    return fd;
}

static int load_dtb_syscalls(const char *path) {
    unsigned int size;
    unsigned int off = DTB_ADDR - RAM_BASE;
    int fd = open_image(path, RAM_SIZE - off, &size);
    if (fd < 0)
        return 0;
    read_image(fd, (unsigned char *)guest_ram + off, 0u, size);
    linux_close(fd);
    spike_log_reset();
    spike_log_str("spike: loaded dtb ");
    spike_log_dec(size);
    spike_log_str(" bytes");
    spike_log_flush();
    return dtb_header_valid(off, size);
}

static int load_kernel_syscalls(const char *path, unsigned int limited) {
    unsigned int hdr[16];
    unsigned int size;
    unsigned int capacity = DTB_ADDR - RAM_BASE;
    unsigned int off = 0u;
    kernel_fd = open_image(path, capacity, &size);
    if (kernel_fd < 0)
        return 0;
    if (size >= sizeof(hdr)) {
        read_image(kernel_fd, (unsigned char *)hdr, 0u, sizeof(hdr));
        if (hdr[14] == 0x05435352u) {
            off = hdr[2];
            if (hdr[3] || hdr[5] || (off & 0xfffu) ||
                off > capacity - size || hdr[4] > capacity - off)
                return 0;
        }
    }
    kernel_load_offset = off;
    if (limited) {
        kernel_bytes = size;
        ensure_kernel_word(off);
    } else {
        read_image(kernel_fd, (unsigned char *)guest_ram + off, 0u, size);
        linux_close(kernel_fd);
    }
    spike_log_reset();
    spike_log_str(limited ? "spike: mapped kernel " : "spike: loaded kernel ");
    spike_log_dec(size);
    spike_log_str(" bytes at offset ");
    spike_log_dec(off);
    spike_log_flush();
    return 1;
}

static int load_disk_syscalls(const char *path, unsigned int limited) {
    unsigned int size;
    int fd = open_image(path, DISK_SIZE, &size);
    if (fd < 0)
        return 0;
    if (size % VIRTIO_SECTOR_SIZE) {
        linux_close(fd);
        return 0;
    }
    if (limited)
        disk_fd = fd;
    else {
        read_image(fd, (unsigned char *)disk_ram, 0u, size);
        linux_close(fd);
    }
    virtio_disk_sectors = size / VIRTIO_SECTOR_SIZE;
    spike_log_reset();
    spike_log_str(limited ? "spike: mapped disk " : "spike: loaded disk ");
    spike_log_dec(size);
    spike_log_str(" bytes");
    spike_log_flush();
    return 1;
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
    if (fgetc(f) != EOF || ferror(f) || !dtb_header_valid(off, n)) {
        fprintf(stderr, "cannot read complete device tree: %s\n", path);
        fclose(f);
        return 0;
    }
    fclose(f);
    spike_log_reset();
    spike_log_str("spike: loaded ");
    spike_log_dec(n);
    spike_log_str(" bytes from ");
    spike_log_str(path);
    spike_log_flush();
    return n;
}

static unsigned int host_load_kernel(const char *path) {
    FILE *f = fopen(path, "rb");
    unsigned int hdr[16];
    unsigned int hdr_read;
    unsigned int load_off = 0u;
    unsigned int total;
    unsigned int max_kernel = DTB_ADDR - RAM_BASE;
    unsigned int maxlen;
    unsigned int i;
    if (!f) {
        fprintf(stderr, "cannot open %s\n", path);
        return 0;
    }
    hdr_read = (unsigned int)fread(hdr, 1, sizeof(hdr), f);
    if (hdr_read == sizeof(hdr) && hdr[14] == 0x05435352u) {
        /* RISC-V Image: 64-bit text offset and resident size. */
        load_off = hdr[2];
        if (hdr[3] || hdr[5] || (load_off & 0xfffu) ||
            load_off > max_kernel - hdr_read ||
            hdr[4] > max_kernel - load_off) {
            fprintf(stderr, "kernel Image does not fit before the DTB: %s\n", path);
            fclose(f);
            return 0;
        }
    }
    kernel_load_offset = load_off;
    for (i = 0u; i < hdr_read; i++)
        ram_write8(load_off + i, ((unsigned char *)hdr)[i]);
    total = hdr_read;
    maxlen = max_kernel - load_off;
    while (total < maxlen) {
        unsigned int n = (unsigned int)fread(
            (unsigned char *)guest_ram + load_off + total, 1,
            maxlen - total, f);
        if (n == 0u)
            break;
        total += n;
    }
    if (fgetc(f) != EOF || ferror(f)) {
        fprintf(stderr, "cannot read complete kernel before the DTB: %s\n", path);
        fclose(f);
        return 0;
    }
    fclose(f);
    spike_log_reset();
    spike_log_str("spike: loaded kernel ");
    spike_log_dec(total);
    spike_log_str(" bytes at offset ");
    spike_log_dec(load_off);
    spike_log_str(" from ");
    spike_log_str(path);
    spike_log_flush();
    return total;
}

static int host_load_disk(const char *path, int writable) {
    FILE *f = fopen(path, writable ? "r+b" : "rb");
    long size;
    if (!f) {
        fprintf(stderr, "cannot open disk %s\n", path);
        return 0;
    }
    if (fseek(f, 0, SEEK_END) != 0 || (size = ftell(f)) <= 0 ||
        size > 0x7fffffffL || size % VIRTIO_SECTOR_SIZE != 0 ||
        fseek(f, 0, SEEK_SET) != 0) {
        fprintf(stderr, "invalid disk size for %s (expected whole sectors below 2 GiB)\n", path);
        fclose(f);
        return 0;
    }
    if (writable) {
        host_disk_file = f;
    } else {
        host_disk_snapshot = malloc((size_t)size);
        if (!host_disk_snapshot ||
            fread(host_disk_snapshot, 1, (size_t)size, f) != (size_t)size) {
            fprintf(stderr, "cannot load disk snapshot %s\n", path);
            free(host_disk_snapshot);
            fclose(f);
            return 0;
        }
        fclose(f);
    }
    virtio_disk_sectors = (unsigned int)size / VIRTIO_SECTOR_SIZE;
    fprintf(stderr, "spike: attached %ld-byte disk %s (%s)\n",
            size, path, writable ? "writeback" : "snapshot");
    return 1;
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
    const char *disk_path = NULL;
    int disk_writeback = 0;
    int argi;
    if (argc < 3)
        goto usage;
    for (argi = 3; argi < argc; argi++) {
        if (strcmp(argv[argi], "--input") == 0 && argi + 1 < argc)
            input_path = argv[++argi];
        else if ((strcmp(argv[argi], "--max-steps") == 0 ||
                  strcmp(argv[argi], "--max-insn") == 0) && argi + 1 < argc)
            max_steps = (unsigned int)strtoul(argv[++argi], NULL, 0);
        else if (strcmp(argv[argi], "--progress-steps") == 0 && argi + 1 < argc)
            spike_progress_steps = (unsigned int)strtoul(argv[++argi], NULL, 0);
        else if (strcmp(argv[argi], "--no-progress") == 0)
            spike_progress_steps = 0u;
        else if ((strcmp(argv[argi], "--disk") == 0 ||
                  strcmp(argv[argi], "--disk-writeback") == 0) &&
                 argi + 1 < argc && !disk_path) {
            disk_writeback = strcmp(argv[argi], "--disk-writeback") == 0;
            disk_path = argv[++argi];
        } else if (strcmp(argv[argi], "--interactive") == 0) {
            /* Interactive input is the default. */
        } else if (argv[argi][0] != '-')
            max_steps = (unsigned int)strtoul(argv[argi], NULL, 0);
        else
            goto usage;
    }
    if (strcmp(argv[1], "--hex") == 0) {
        unsigned int loaded;
        host_hex_file = fopen(argv[2], "rb");
        if (!host_hex_file) {
            fprintf(stderr, "cannot open %s\n", argv[2]);
            return 1;
        }
        loaded = load_hex_stream();
        fclose(host_hex_file);
        host_hex_file = NULL;
        if (!loaded)
            return 1;
    } else {
        if (!host_load_kernel(argv[1]))
            return 1;
        if (!host_load_file(argv[2], DTB_ADDR - RAM_BASE, RAM_SIZE - (DTB_ADDR - RAM_BASE)))
            return 1;
    }
    if (input_path && !host_load_input(input_path)) {
        fprintf(stderr, "cannot load input %s\n", input_path);
        return 1;
    }
    if (disk_path && !host_load_disk(disk_path, disk_writeback))
        return 1;
    reset_cpu();
    if (!host_input_eof) {
        /* Guest echo and editing sequences must be visible before Enter. */
        setvbuf(stdout, NULL, _IONBF, 0);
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
    free(host_disk_snapshot);
    if (host_disk_file) {
        int flushed = disk_flush();
        if (fclose(host_disk_file) != 0 || !flushed) {
            fprintf(stderr, "cannot flush disk %s\n", disk_path);
            return 1;
        }
    }
    return 0;

usage:
    fprintf(stderr,
            "usage: %s kernel.bin dtb [--disk FILE | --disk-writeback FILE] "
            "[--input FILE] [--max-steps N] "
            "[--progress-steps N | --no-progress]\n"
            "       %s --hex input.hex [--disk FILE | --disk-writeback FILE] "
            "[--input FILE] [--max-steps N] "
            "[--progress-steps N | --no-progress]\n"
            "       --disk FILE attaches a writable in-memory snapshot\n"
            "       --disk-writeback FILE saves guest disk writes to FILE\n"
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

static int spike_parse_uint(const char *s, unsigned int *out) {
    unsigned int value = 0u;
    unsigned int base = 10u;
    if (*s == '0') {
        if (s[1] == 'x' || s[1] == 'X') {
            s += 2;
            base = 16u;
        } else {
            base = 8u;
        }
    }
    if (!*s)
        return 0;
    while (*s) {
        unsigned int digit = (unsigned int)hex_nibble(*s++);
        if (digit >= base || value > (0xffffffffu - digit) / base)
            return 0;
        value = value * base + digit;
    }
    *out = value;
    return 1;
}

int main_(int argc, char **argv) {
    unsigned int max_steps = 0u;
    const char *kernel_path = SPIKE_KERNEL_PATH;
    const char *dtb_path = SPIKE_DTB_PATH;
    const char *disk_path = 0;
    const char *input_path = 0;
    int argi = 1;
    int use_defaults = argc < 2 || argv[1][0] == '-';
    /* bfr supplies argv[0]. An explicit image pair, like the host CLI,
     * attaches no disk unless --disk is present. */
    if (!use_defaults) {
        if (argc < 3 || argv[2][0] == '-')
            goto usage;
        kernel_path = argv[1];
        dtb_path = argv[2];
        argi = 3;
    }
    for (; argi < argc; ++argi) {
        const char *arg = argv[argi];
        if (spike_streq(arg, "--input") && argi + 1 < argc)
            input_path = argv[++argi];
        else if (spike_streq(arg, "--disk") && argi + 1 < argc && !disk_path)
            disk_path = argv[++argi];
        else if (spike_streq(arg, "--max-steps") || spike_streq(arg, "--max-insn")) {
            if (++argi >= argc || !spike_parse_uint(argv[argi], &max_steps))
                goto usage;
        } else if (spike_streq(arg, "--progress-steps")) {
            if (++argi >= argc || !spike_parse_uint(argv[argi], &spike_progress_steps))
                goto usage;
        } else if (spike_streq(arg, "--no-progress"))
            spike_progress_steps = 0u;
        else if (spike_streq(arg, "--interactive"))
            continue;
        else if (!spike_parse_uint(arg, &max_steps))
            goto usage;
    }
#else
int main_(void) {
    unsigned int max_steps = 0u;
#endif
    unsigned int steps;
#if defined(BFVMN_LINUX_SYSCALLS) && BFVMN_LINUX_SYSCALLS
    if (input_path && !spike_streq(input_path, "-")) {
        uart_input_fd = (int)linux_openat(LINUX_AT_FDCWD, input_path, LINUX_O_RDONLY, 0);
        if (uart_input_fd < 0) {
            spike_log_reset();
            spike_log_str("spike: cannot open input ");
            spike_log_str(input_path);
            spike_log_flush();
            linux_exit(1);
        }
    } else {
        long flags = linux_fcntl(0, LINUX_F_GETFL, 0);
        if (flags >= 0)
            linux_fcntl(0, LINUX_F_SETFL, flags | LINUX_O_NONBLOCK);
    }
    spike_log_reset();
    spike_log_str("spike: loading kernel via Linux syscalls");
    spike_log_flush();
    if (!load_kernel_syscalls(kernel_path, max_steps)) {
        spike_log_reset();
        spike_log_str("spike: kernel load failed");
        spike_log_flush();
        linux_exit(1);
    }
    if (!load_dtb_syscalls(dtb_path)) {
        spike_log_reset();
        spike_log_str("spike: dtb load failed");
        spike_log_flush();
        linux_exit(1);
    }
    if (disk_path) {
        if (!load_disk_syscalls(disk_path, max_steps)) {
            spike_log_reset();
            spike_log_str("spike: disk load failed");
            spike_log_flush();
            linux_exit(1);
        }
    } else if (use_defaults)
        load_disk_syscalls(SPIKE_DISK_PATH, max_steps);
    reset_cpu();
    uart_update();
#else
    if (!load_hex_stream())
        return 1;
    reset_cpu();
#endif
    spike_log_reset();
    if (max_steps) {
        spike_log_str("spike: starting guest max_steps=");
        spike_log_dec(max_steps);
    } else
        spike_log_str("spike: starting guest until kernel stop");
    spike_log_flush();
    steps = run_guest(max_steps);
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
#if defined(BFVMN_LINUX_SYSCALLS) && BFVMN_LINUX_SYSCALLS
    if (uart_input_fd)
        linux_close(uart_input_fd);
    if (kernel_bytes)
        linux_close(kernel_fd);
    if (disk_fd)
        linux_close(disk_fd);
#endif
    /* The Linux syscall runner uses a0 as the process exit status. */
    return 0;
#if defined(BFVMN_LINUX_SYSCALLS) && BFVMN_LINUX_SYSCALLS
usage:
    spike_log_reset();
    spike_log_str("usage: kernel.bin dtb [--disk FILE] [--input FILE] "
                  "[--max-steps N] [--progress-steps N | --no-progress]");
    spike_log_flush();
    linux_exit(2);
#endif
}
#endif
