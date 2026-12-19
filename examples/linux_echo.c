/* Copy stdin to stdout until EOF.
 * python compiler.py examples/linux_echo.c --entry main_ --linux-syscalls --run
 */
#include "linux_syscall.h"

int main_(void)
{
    unsigned char buf[16];
    for (;;) {
        long n = linux_read(0, buf, sizeof(buf));
        if (n < 0) linux_exit(1);
        if (n == 0) linux_exit(0);
        long pos = 0;
        while (pos < n) {
            long written = linux_write(1, buf + pos, (unsigned long)(n - pos));
            if (written <= 0) linux_exit(2);
            pos += written;
        }
    }
}
