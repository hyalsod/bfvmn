/* Exercise the simulator with single instructions and small programs.
 * Each case starts in a fresh process so reset_cpu sees zeroed BSS.
 * The Sv32 fixture puts a root table at RAM_BASE, a second-level table
 * on page 1, and the leaf for virtual address zero on page 2. Page 3
 * holds a second copy for remapping and stale translation checks.
 * Include the machine directly to check architectural state without
 * exposing test-only entry points in the freestanding simulator.
 */
#include <assert.h>
#define SPIKE_HOST
#define main spike_host_main
#include "../examples/linux_kernel/sim/spike_rv32sim.c"
#undef main

#define WORD(page) guest_ram[(page) * 1024u]
#define PPN(page) ((RAM_BASE >> 12) + (page))
#define LEAF(page, flags) ((PPN(page) << 10) | PTE_V | (flags))
#define LW 0x0000a103u /* lw x2, 0(x1) */
#define SW 0x0020a023u /* sw x2, 0(x1) */
#define SFENCE 0x12000073u

static void mapped(unsigned int permissions) {
    priv = 1u;
    WORD(0) = LEAF(1, 0);
    WORD(1) = LEAF(2, permissions);
    csr_write(0x180u, 0x80000000u | PPN(0));
}

static void remap(void) {
    unsigned int pa;
    mapped(PTE_R | PTE_W | PTE_X);
    WORD(2) = 41;
    WORD(3) = 42;
    exec_insn(LW, 0);
    assert(regs[2] == 41 && (WORD(1) & PTE_A) && !(WORD(1) & PTE_D));
    exec_insn(SW, 0);
    assert(WORD(1) & PTE_D);
    WORD(1) = LEAF(3, PTE_R | PTE_X);
    exec_insn(SFENCE, 0);
    exec_insn(LW, 0);
    assert(regs[2] == 42);
    exec_insn(SW, 0);
    assert(mcause == CAUSE_STORE_PAGE_FAULT && WORD(3) == 42);

    /* Rewriting satp must also invalidate a cached fetch. Exercise more
     * than one full epoch cycle, including virtual page zero. */
    priv = 1u;
    assert(!translate_fetch(0, &pa) && pa == RAM_BASE + 12288u);
    WORD(1) = LEAF(2, PTE_X);
    regs[3] = satp;
    exec_insn(0x18019073u, 0); /* csrw satp, x3 */
    assert(!translate_fetch(0, &pa) && pa == RAM_BASE + 8192u);
    WORD(1) = LEAF(3, PTE_X);
    for (unsigned int i = 0; i < 1024; ++i)
        tlb_flush();
    assert(!translate_fetch(0, &pa) && pa == RAM_BASE + 12288u);
}

static void permissions(void) {
    mapped(PTE_X | PTE_U);
    WORD(2) = 0x1234u;
    mstatus = MSTATUS_SUM | MSTATUS_MXR;
    exec_insn(LW, 0);
    assert(regs[2] == 0x1234u);
    regs[3] = MSTATUS_SUM;
    exec_insn(0x10019073u, 0); /* csrw sstatus, x3 */
    exec_insn(LW, 4);
    assert(mcause == CAUSE_LOAD_PAGE_FAULT && mepc == 4);
    priv = 1u;
    mstatus = MSTATUS_SUM | MSTATUS_MXR;
    exec_insn(LW, 8);
    regs[3] = MSTATUS_MXR;
    exec_insn(0x10019073u, 12);
    exec_insn(LW, 16);
    assert(mcause == CAUSE_LOAD_PAGE_FAULT && mepc == 16);

    /* An M-mode load with MPRV and MPP=U uses the U-mode translation.
     * Clearing MPRV must restore physical access, which fails at zero. */
    mstatus = MSTATUS_MPRV | MSTATUS_MXR;
    regs[2] = 0;
    exec_insn(LW, 20);
    assert(regs[2] == 0x1234u);
    exec_insn(0x30001073u, 24); /* csrw mstatus, x0 */
    exec_insn(LW, 28);
    assert(mcause == CAUSE_LOAD_ACCESS && mepc == 28);
}

static void split_and_atomic(void) {
    mapped(PTE_R | PTE_W);
    regs[2] = 10;
    exec_insn(SW, 0);
    exec_insn(0x1000a1afu, 4); /* lr.w x3, (x1) */
    assert(regs[3] == 10 && reservation_valid);
    regs[2] = 11;
    exec_insn(SW, 8);
    regs[2] = 12;
    exec_insn(0x1820a1afu, 12); /* sc.w x3, x2, (x1) */
    assert(regs[3] == 1 && WORD(2) == 11);
    exec_insn(LW, 16);
    regs[1] = 4094;
    exec_insn(LW, 20);
    assert(mcause == CAUSE_LOAD_PAGE_FAULT && mtval == 4096 && mepc == 20);
    priv = 1u;
    regs[2] = 0x12345678u;
    exec_insn(SW, 24);
    assert(mcause == CAUSE_STORE_PAGE_FAULT && mtval == 4096 && mepc == 24);
    assert(guest_ram[3071] == 0x56780000u);
}

static void execution(void) {
    /* Overwrite the very next instruction on the active fetch page. */
    regs[1] = RAM_BASE + 4;
    regs[2] = 0x00700193u; /* addi x3, x0, 7 */
    guest_ram[0] = SW;
    guest_ram[1] = 0x00100193u;
    guest_ram[2] = 0x0000006fu; /* jal x0, 0 */
    mtvec = RAM_BASE + 16;
    guest_ram[4] = 0x00900213u; /* addi x4, x0, 9 */
    mie = MIE_MTIE;
    mstatus = MSTATUS_MIE;
    mtimecmp_lo = 3;
    mtimecmp_hi = 0;
    assert(run_guest(4) == 4);
    assert(regs[3] == 7 && regs[4] == 9 && mepc == RAM_BASE + 8);
    assert(mcause == (0x80000000u | 7u) && mtime_lo == 4);
    assert(stop_reason == SPIKE_STOP_LIMIT && pc == RAM_BASE + 20);
}

static void poweroff(void) {
    /* The stop store retires once, even in the middle of a long batch. */
    regs[1] = BFVMN_TEST_BASE;
    regs[2] = BFVMN_TEST_POWEROFF;
    guest_ram[0] = SW;
    guest_ram[1] = 0x00100193u;
    assert(run_guest(100) == 1);
    assert(stop_reason == SPIKE_STOP_POWERDOWN && stop_code == 0x5555u);
    assert(pc == RAM_BASE + 4 && mtime_lo == 1 && regs[3] == 0);
}

int main(int argc, char **argv) {
    assert(argc == 2);
    reset_cpu();
    if (!strcmp(argv[1], "remap")) remap();
    else if (!strcmp(argv[1], "permissions")) permissions();
    else if (!strcmp(argv[1], "split_and_atomic")) split_and_atomic();
    else if (!strcmp(argv[1], "execution")) execution();
    else if (!strcmp(argv[1], "poweroff")) poweroff();
    else return 1;
    return 0;
}
