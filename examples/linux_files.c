/* Run from a directory where creating bfvmn_syscall_example.txt is desired:
 * python compiler.py examples/linux_files.c --entry main_ --linux-syscalls --run
 */
#include "linux_syscall.h"

int main_(void)
{
    static const char path[] = "bfvmn_syscall_example.txt";
    static const char message[] = "Hello from Linux syscalls on Brainfuck!\n";
    char buf[64];
    long fd = linux_openat(LINUX_AT_FDCWD, path,
                           LINUX_O_WRONLY | LINUX_O_CREAT | LINUX_O_TRUNC, 0644);
    if (fd < 0) linux_exit(1);
    long n = linux_write((int)fd, message, sizeof(message) - 1);
    linux_close((int)fd);
    if (n != sizeof(message) - 1) linux_exit(2);
    fd = linux_openat(LINUX_AT_FDCWD, path, LINUX_O_RDONLY, 0);
    if (fd < 0) linux_exit(3);
    n = linux_read((int)fd, buf, sizeof(buf));
    linux_close((int)fd);
    if (n < 0 || linux_write(1, buf, (unsigned long)n) != n) linux_exit(4);
    linux_exit(0);
}
