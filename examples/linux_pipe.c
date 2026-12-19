/* Pipe, dup/dup3 and fcntl demonstration.
 *
 *   python compiler.py examples/linux_pipe.c --entry main_ --linux-syscalls --run
 *
 * Writes through a pipe, redirects fd 1 to a file with dup3, restores stdout,
 * and prints a deterministic summary.
 */
#include "linux_demo.h"

static char g_buf[64];
static char g_path[] = "bfvmn_pipe_out.txt";
static const char g_msg[] = "pipe-data";
static const char g_dup[] = "dup: duplicated stdout\n";
static const char g_redir[] = "redirected\n";

int main_(void)
{
    long r, fd, saved;
    int pfd[2];

    linux_unlinkat(LINUX_AT_FDCWD, g_path, 0);

    /* ---- pipe2 + read/write + close ---- */
    r = linux_pipe2(pfd, LINUX_O_CLOEXEC);
    demo_check(r == 0, "pipe2", 1);
    demo_check(linux_fcntl(pfd[0], LINUX_F_GETFD, 0) == LINUX_FD_CLOEXEC,
               "pipe2 CLOEXEC", 2);
    r = linux_write(pfd[1], g_msg, sizeof(g_msg) - 1);
    demo_check(r == (long)(sizeof(g_msg) - 1), "pipe write", 3);
    demo_check(linux_close(pfd[1]) == 0, "pipe close write", 4);
    r = linux_read(pfd[0], g_buf, sizeof(g_buf) - 1);
    demo_check(r == (long)(sizeof(g_msg) - 1), "pipe read", 5);
    g_buf[r] = 0;
    demo_check(demo_streq(g_buf, g_msg), "pipe data", 6);
    demo_check(linux_close(pfd[0]) == 0, "pipe close read", 7);
    demo_puts("pipe2: ");
    demo_puts(g_buf);
    demo_puts("\n");

    /* ---- dup: duplicate stdout, write through the copy ---- */
    saved = linux_dup(1);
    demo_check(saved >= 0, "dup stdout", 8);
    r = linux_write((int)saved, g_dup, sizeof(g_dup) - 1);
    demo_check(r == (long)(sizeof(g_dup) - 1), "write dup", 9);
    r = linux_fcntl((int)saved, LINUX_F_GETFL, 0);
    demo_check(r >= 0, "F_GETFL", 10);
    demo_check(linux_fcntl((int)saved, LINUX_F_SETFD, 1) == 0 &&
               linux_fcntl((int)saved, LINUX_F_GETFD, 0) == 1, "F_SETFD", 11);
    demo_puts("dup: saved_fd=");
    vm_putdec((unsigned long)saved);
    demo_puts(" flags=0x");
    demo_puthex32((unsigned long)r);
    demo_puts(" fd_flags=0x00000001\n");
    demo_check(linux_close((int)saved) == 0, "close dup", 12);

    /* ---- dup3: redirect fd 1 to a file, then restore ---- */
    saved = linux_dup(1);
    demo_check(saved >= 0, "dup stdout 2", 13);
    fd = linux_openat(LINUX_AT_FDCWD, g_path,
                      LINUX_O_WRONLY | LINUX_O_CREAT | LINUX_O_TRUNC, 0644);
    demo_check(fd >= 0, "open redirect", 14);
    r = linux_dup3((int)fd, 1, LINUX_O_CLOEXEC);
    demo_check(r == 1, "dup3 to 1", 15);
    demo_check(linux_close((int)fd) == 0, "close original file fd", 16);
    r = linux_write(1, g_redir, sizeof(g_redir) - 1);
    demo_check(r == (long)(sizeof(g_redir) - 1), "write redirected", 17);
    demo_check(linux_fsync(1) == 0, "fsync redirected", 18);
    demo_check(linux_close(1) == 0, "close fd 1", 19);
    r = linux_dup3((int)saved, 1, 0);
    demo_check(r == 1, "restore stdout", 20);
    demo_check(linux_close((int)saved) == 0, "close saved stdout", 21);

    fd = linux_openat(LINUX_AT_FDCWD, g_path, LINUX_O_RDONLY, 0);
    demo_check(fd >= 0, "open redirected file", 22);
    r = linux_read((int)fd, g_buf, sizeof(g_buf) - 1);
    demo_check(r == (long)(sizeof(g_redir) - 1), "read redirected file", 23);
    g_buf[r] = 0;
    demo_check(demo_streq(g_buf, g_redir), "redirected content", 24);
    linux_close((int)fd);
    demo_puts("dup3: file=");
    demo_puts(g_buf);

    /* ---- dup3 rejects equal descriptors ---- */
    r = linux_dup3(1, 1, 0);
    demo_check(r == -22, "dup3 same fd EINVAL", 25);
    demo_check(linux_dup3(1, 1, 0) == -22, "dup3 again", 26);

    /* ---- sync/fdatasync on regular file ---- */
    demo_check(linux_sync() == 0, "sync", 27);
    r = linux_unlinkat(LINUX_AT_FDCWD, g_path, 0);
    demo_check(r == 0, "unlink redirect", 28);
    demo_puts("pipe+dup+fcntl: sync_ret=0x00000000 removed=");
    demo_puts(g_path);
    demo_puts("\n");
    linux_exit(0);
}
