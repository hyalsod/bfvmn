#include "../../examples/linux_syscall.h"

static const unsigned char data[] = {'A', 0, 30, 255, '\n'};
static const char path[] = "syscall_test.bin";

int main_(void)
{
    unsigned char buf[8];
    if (linux_getpid() <= 0) linux_exit(1);
    if (linux_call4(999, 0, 0, 0, 0) != -38) linux_exit(2);
    if (linux_read(0, (void *)0, 1) != -14) linux_exit(3);
    if (linux_write(1, (void *)0, 1) != -14) linux_exit(4);
    if (linux_read(0, (void *)data, 1) != -14) linux_exit(5);
    if (linux_read(0, buf, 0) != 0) linux_exit(6);
    if (linux_openat(LINUX_AT_FDCWD, "missing_file.bin", 0, 0) != -2)
        linux_exit(7);
    if (linux_openat(123, path, 0, 0) != -9) linux_exit(8);
    if (linux_openat(LINUX_AT_FDCWD, path, 3, 0) != -22) linux_exit(9);
    long fd = linux_openat(LINUX_AT_FDCWD, path,
                            LINUX_O_RDWR | LINUX_O_CREAT | LINUX_O_TRUNC, 0644);
    if (fd < 0) linux_exit(10);
    if (linux_openat(LINUX_AT_FDCWD, path,
                     LINUX_O_WRONLY | LINUX_O_CREAT | LINUX_O_EXCL, 0644) != -17)
        linux_exit(20);
    if (linux_write((int)fd, data, sizeof(data)) != sizeof(data)) linux_exit(11);
    if (linux_close((int)fd) != 0 || linux_close((int)fd) != -9) linux_exit(12);
    fd = linux_openat(LINUX_AT_FDCWD, path, LINUX_O_RDONLY, 0);
    if (fd < 0) linux_exit(13);
    long n = linux_read((int)fd, buf, sizeof(buf));
    if (n != sizeof(data)) linux_exit(14);
    if (linux_read((int)fd, buf + 5, 1) != 0) linux_exit(15);
    if (linux_close((int)fd) != 0) linux_exit(16);
    if (linux_write(1, buf, (unsigned long)n) != n) linux_exit(17);
    n = linux_read(0, buf, 1);
    if (n != 1) linux_exit(18);
    if (buf[0] == '!') linux_exit(37);
    if (linux_write(1, buf, 1) != 1) linux_exit(19);
    if (linux_close(0) != 0) linux_exit(21);
    fd = linux_openat(LINUX_AT_FDCWD, path, LINUX_O_RDONLY, 0);
    if (fd != 0 || linux_close((int)fd) != 0) linux_exit(22);
    linux_exit(0);
}
