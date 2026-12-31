/* Static RV32 Linux ELF used by test_spike_storage.sh. Exercise private
 * anonymous mappings, copy-on-write after clone, and store page faults
 * after mprotect without a target C library. */
#include <asm/siginfo.h>
#include <asm/unistd.h>
#include <linux/wait.h>

static long syscall(long id, long arg0, long arg1, long arg2,
                    long arg3, long arg4, long arg5)
{
    register long a0 asm("a0") = arg0;
    register long a1 asm("a1") = arg1;
    register long a2 asm("a2") = arg2;
    register long a3 asm("a3") = arg3;
    register long a4 asm("a4") = arg4;
    register long a5 asm("a5") = arg5;
    register long a7 asm("a7") = id;
    asm volatile("ecall" : "+r"(a0) : "r"(a1), "r"(a2), "r"(a3),
                 "r"(a4), "r"(a5), "r"(a7) : "memory");
    return a0;
}

static __attribute__((noreturn)) void finish(int status)
{
    syscall(__NR_exit, status, 0, 0, 0, 0, 0);
    __builtin_unreachable();
}

static int try_child_store(volatile int *page, int protect)
{
    siginfo_t info;
    long pid = syscall(__NR_clone, 17 /* SIGCHLD */, 0, 0, 0, 0, 0);
    if (pid == 0) {
        *page = 2;
        if (*page != 2)
            finish(1);
        if (protect) {
            /* Downgrade the mapping after using it in the same address space. */
            if (syscall(__NR_mprotect, (long)page, 4096, 1 /* PROT_READ */, 0, 0, 0))
                finish(4);
            if (*page != 2)
                finish(5);
            *page = 3;
        }
        finish(0);
    }
    if (pid < 0 || syscall(__NR_waitid, P_PID, pid, (long)&info, WEXITED, 0, 0))
        finish(2);
    return info.si_code == CLD_EXITED ? -info.si_status : info.si_status;
}

void _start(void)
{
    static const char pass[] = "sv32 mmap/cow/mprotect passed\n";
    unsigned long addr = syscall(__NR_mmap2, 0, 4096, 3 /* PROT_READ | PROT_WRITE */,
                                 0x22 /* MAP_PRIVATE | MAP_ANONYMOUS */, -1, 0);
    if (addr >= (unsigned long)-4095)
        finish(1);

    volatile int *page = (volatile int *)addr;
    *page = 1;
    if (try_child_store(page, 0) != 0 || *page != 1)
        finish(3);
    if (try_child_store(page, 1) != 11 /* SIGSEGV */ || *page != 1)
        finish(5);
    syscall(__NR_write, 1, (long)pass, sizeof(pass) - 1, 0, 0, 0);
    finish(0);
}
