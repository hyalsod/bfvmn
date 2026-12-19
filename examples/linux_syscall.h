#ifndef BFVMN_LINUX_SYSCALL_H
#define BFVMN_LINUX_SYSCALL_H

/* Raw Linux RISC-V ABI: a7 = number, a0..a3 = arguments, a0 = result.
 * Errors are negative Linux errno values. Compile with --linux-syscalls.
 */
static inline long linux_call4(long nr, long x0, long x1, long x2, long x3)
{
    register long a0 asm("a0") = x0;
    register long a1 asm("a1") = x1;
    register long a2 asm("a2") = x2;
    register long a3 asm("a3") = x3;
    register long a7 asm("a7") = nr;
    asm volatile("ecall" : "+r"(a0)
                 : "r"(a1), "r"(a2), "r"(a3), "r"(a7) : "memory");
    return a0;
}

#define LINUX_AT_FDCWD (-100)
#define LINUX_O_RDONLY 0
#define LINUX_O_WRONLY 1
#define LINUX_O_RDWR 2
#define LINUX_O_CREAT 64
#define LINUX_O_EXCL 128
#define LINUX_O_TRUNC 512
#define LINUX_O_APPEND 1024

static inline long linux_openat(int dir, const char *path, int flags, int mode)
{ return linux_call4(56, dir, (long)path, flags, mode); }
static inline long linux_close(int fd)
{ return linux_call4(57, fd, 0, 0, 0); }
static inline long linux_read(int fd, void *buf, unsigned long len)
{ return linux_call4(63, fd, (long)buf, (long)len, 0); }
static inline long linux_write(int fd, const void *buf, unsigned long len)
{ return linux_call4(64, fd, (long)buf, (long)len, 0); }
static inline long linux_getpid(void)
{ return linux_call4(172, 0, 0, 0, 0); }
__attribute__((noreturn)) static inline void linux_exit(int status)
{
    linux_call4(93, status, 0, 0, 0);
    __builtin_unreachable();
}
#endif
