/* File, directory-entry, stat, seek, truncate and link syscalls.
 *
 *   python compiler.py examples/linux_fs.c --entry main_ --linux-syscalls --run
 *
 * Creates and removes files inside ./bfvmn_fs_demo and prints a deterministic
 * summary.  Link/symlink support depends on the host filesystem privileges.
 */
#include "linux_demo.h"

static char g_cwd[160];
static char g_buf[64];
static char g_readlink[64];
static struct linux_stat64 g_st;
static struct linux_stat64 g_st2;
static const char g_text[] = "hello syscalls";
static const char g_upper[] = "HELLO";
static const char g_dir[] = "bfvmn_fs_demo";

static void clean_leftovers(void)
{
    linux_unlinkat(LINUX_AT_FDCWD, "bfvmn_fs_demo/data.bin", 0);
    linux_unlinkat(LINUX_AT_FDCWD, "bfvmn_fs_demo/hard.bin", 0);
    linux_unlinkat(LINUX_AT_FDCWD, "bfvmn_fs_demo/moved.bin", 0);
    linux_unlinkat(LINUX_AT_FDCWD, "bfvmn_fs_demo/link.bin", 0);
    linux_unlinkat(LINUX_AT_FDCWD, g_dir, LINUX_AT_REMOVEDIR);
}

int main_(void)
{
    long r, fd, fd2, dirfd;
    long long pos;
    unsigned long size;

    clean_leftovers();

    r = linux_getcwd(g_cwd, sizeof(g_cwd));
    demo_check(r > 0, "getcwd", 1);
    demo_puts("getcwd: ");
    demo_puts(g_cwd);
    demo_puts("\n");

    r = linux_mkdirat(LINUX_AT_FDCWD, g_dir, 0755);
    demo_check(r == 0, "mkdirat", 2);
    r = linux_chdir(g_dir);
    demo_check(r == 0, "chdir", 3);
    r = linux_getcwd(g_cwd, sizeof(g_cwd));
    demo_check(r > 0 && demo_endswith(g_cwd, g_dir), "getcwd after chdir", 4);
    demo_puts("chdir+getcwd: ");
    demo_puts(g_cwd);
    demo_puts("\n");

    /* ---- create / write / stat / seek / pread / pwrite ---- */
    fd = linux_openat(LINUX_AT_FDCWD, "data.bin",
                      LINUX_O_RDWR | LINUX_O_CREAT | LINUX_O_TRUNC, 0644);
    demo_check(fd >= 0, "openat create", 5);
    r = linux_write((int)fd, g_text, sizeof(g_text) - 1);
    demo_check(r == (long)(sizeof(g_text) - 1), "write", 6);
    r = linux_fstat((int)fd, &g_st);
    demo_check(r == 0 && g_st.st_size == (long long)(sizeof(g_text) - 1),
               "fstat size", 7);
    demo_check(LINUX_S_ISREG(g_st.st_mode), "fstat mode", 8);
    demo_puts("fstat: size=");
    demo_puthex32((unsigned long)g_st.st_size);
    demo_puts(" regular=1\n");

    pos = -1;
    r = linux_llseek((int)fd, 6, &pos, LINUX_SEEK_SET);
    demo_check(r == 0 && pos == 6, "llseek", 9);
    r = linux_read((int)fd, g_buf, 8);
    g_buf[r > 0 ? r : 0] = 0;
    demo_check(r == 8 && demo_streq(g_buf, "syscalls"), "read after seek", 10);
    demo_puts("llseek+read: ");
    demo_puts(g_buf);
    demo_puts("\n");

    r = linux_pread64((int)fd, g_buf, 5, 0);
    demo_check(r == 5, "pread64", 11);
    g_buf[5] = 0;
    demo_check(demo_streq(g_buf, "hello"), "pread64 data", 12);
    r = linux_pwrite64((int)fd, g_upper, 5, 0);
    demo_check(r == 5, "pwrite64", 13);
    r = linux_pread64((int)fd, g_buf, 5, 0);
    g_buf[r > 0 ? r : 0] = 0;
    demo_check(r == 5 && demo_streq(g_buf, g_upper), "pwrite64 verify", 14);
    demo_puts("pread+pwrite: ");
    demo_puts(g_buf);
    demo_puts("\n");

    r = linux_ftruncate((int)fd, 5);
    demo_check(r == 0, "ftruncate", 15);
    r = linux_fstat((int)fd, &g_st);
    demo_check(r == 0 && g_st.st_size == 5, "ftruncate size", 16);
    r = linux_fsync((int)fd);
    demo_check(r == 0, "fsync", 17);
    if (linux_fdatasync((int)fd) != 0) linux_exit(18);
    r = linux_fchmod((int)fd, 0600);
    demo_puts("fchmod: ret=0x");
    demo_puthex32((unsigned long)r);
    demo_puts(" requested_mode=0600\n");
    linux_close((int)fd);

    /* ---- newfstatat / faccessat / faccessat2 ---- */
    r = linux_newfstatat(LINUX_AT_FDCWD, "data.bin", &g_st, 0);
    demo_check(r == 0 && g_st.st_size == 5, "newfstatat", 19);
    demo_check(linux_faccessat(LINUX_AT_FDCWD, "data.bin", LINUX_F_OK) == 0,
               "faccessat exists", 20);
    demo_check(linux_faccessat2(LINUX_AT_FDCWD, "data.bin",
                                LINUX_R_OK, 0) == 0, "faccessat2", 21);
    r = linux_faccessat(LINUX_AT_FDCWD, "missing.bin", LINUX_F_OK);
    demo_check(r == -2, "faccessat ENOENT", 22);
    demo_check(linux_fchmodat(LINUX_AT_FDCWD, "data.bin", 0644) == 0,
               "fchmodat", 23);
    demo_check(linux_fchmodat2(LINUX_AT_FDCWD, "data.bin", 0644, 0) == 0,
               "fchmodat2", 24);
    demo_puts("stat+access: size=0x");
    demo_puthex32((unsigned long)g_st.st_size);
    demo_puts(" read=1\n");

    /* ---- hard link / rename / renameat2 NOREPLACE ---- */
    r = linux_linkat(LINUX_AT_FDCWD, "data.bin",
                     LINUX_AT_FDCWD, "hard.bin", 0);
    if (r == 0) {
        r = linux_newfstatat(LINUX_AT_FDCWD, "hard.bin", &g_st2, 0);
        demo_check(r == 0 && g_st2.st_size == 5, "linkat stat", 25);
        r = linux_renameat(LINUX_AT_FDCWD, "hard.bin",
                           LINUX_AT_FDCWD, "moved.bin");
        demo_check(r == 0, "renameat", 26);
        r = linux_renameat2(LINUX_AT_FDCWD, "data.bin",
                            LINUX_AT_FDCWD, "moved.bin",
                            LINUX_RENAME_NOREPLACE);
        demo_check(r == -17, "renameat2 NOREPLACE", 27);
        demo_puts("link+rename: moved=moved.bin size=0x");
        demo_puthex32((unsigned long)g_st2.st_size);
        demo_puts("\n");
    } else {
        demo_puts("link+rename: unsupported\n");
    }

    /* ---- symlinkat / readlinkat (may need host privilege) ---- */
    r = linux_symlinkat("data.bin", LINUX_AT_FDCWD, "link.bin");
    if (r == 0) {
        long n = linux_readlinkat(LINUX_AT_FDCWD, "link.bin",
                                  g_readlink, sizeof(g_readlink) - 1);
        if (n > 0) {
            g_readlink[n] = 0;
            demo_check(demo_streq(g_readlink, "data.bin"), "readlinkat", 28);
            demo_puts("symlink+readlink: target=");
            demo_puts(g_readlink);
            demo_puts("\n");
        } else {
            demo_puts("symlink+readlink: readlink unsupported\n");
        }
    } else {
        demo_puts("symlink+readlink: unsupported on host\n");
    }

    /* ---- fchdir through an O_DIRECTORY descriptor ---- */
    dirfd = linux_openat(LINUX_AT_FDCWD, ".",
                         LINUX_O_RDONLY | LINUX_O_DIRECTORY, 0);
    demo_check(dirfd >= 0, "openat O_DIRECTORY", 29);
    demo_check(linux_chdir("..") == 0, "chdir ..", 30);
    demo_check(linux_fchdir((int)dirfd) == 0, "fchdir", 31);
    r = linux_getcwd(g_cwd, sizeof(g_cwd));
    demo_check(r > 0 && demo_endswith(g_cwd, g_dir), "fchdir cwd", 32);
    demo_puts("fchdir: cwd=");
    demo_puts(g_cwd);
    demo_puts("\n");
    linux_close((int)dirfd);

    /* ---- cleanup ---- */
    linux_unlinkat(LINUX_AT_FDCWD, "data.bin", 0);
    linux_unlinkat(LINUX_AT_FDCWD, "moved.bin", 0);
    linux_unlinkat(LINUX_AT_FDCWD, "link.bin", 0);
    fd2 = linux_openat(LINUX_AT_FDCWD, "data.bin", LINUX_O_RDONLY, 0);
    if (fd2 >= 0) linux_close((int)fd2);
    linux_chdir("..");
    r = linux_unlinkat(LINUX_AT_FDCWD, g_dir, LINUX_AT_REMOVEDIR);
    demo_check(r == 0, "rmdir cleanup", 33);
    demo_puts("cleanup: removed=");
    demo_puts(g_dir);
    demo_puts("\n");
    linux_exit(0);
}
