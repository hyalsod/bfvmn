/* Directory syscalls: mkdirat, chdir, openat(O_DIRECTORY), getdents64,
 * unlinkat, fchdir and rmdir cleanup.
 *
 *   python compiler.py examples/linux_dir.c --entry main_ --linux-syscalls --run
 */
#include "linux_demo.h"

static char g_cwd[160];
static unsigned char g_dents[512];
static const char g_dir[] = "bfvmn_dir_demo";

static void make_file(const char *path)
{
    long fd = linux_openat(LINUX_AT_FDCWD, path,
                           LINUX_O_WRONLY | LINUX_O_CREAT | LINUX_O_TRUNC, 0644);
    if (fd < 0) linux_exit(20);
    linux_close((int)fd);
}

static void cleanup_root(void)
{
    linux_unlinkat(LINUX_AT_FDCWD, "bfvmn_dir_demo/alpha.txt", 0);
    linux_unlinkat(LINUX_AT_FDCWD, "bfvmn_dir_demo/beta.txt", 0);
    linux_unlinkat(LINUX_AT_FDCWD, "bfvmn_dir_demo/sub", LINUX_AT_REMOVEDIR);
    linux_unlinkat(LINUX_AT_FDCWD, g_dir, LINUX_AT_REMOVEDIR);
}

int main_(void)
{
    long r, dirfd, n;
    unsigned long off, total, reclen;
    int has_alpha = 0, has_beta = 0, has_sub = 0, has_dot = 0;
    int seen_dir = 0, seen_reg = 0;

    cleanup_root();

    demo_check(linux_mkdirat(LINUX_AT_FDCWD, g_dir, 0755) == 0, "mkdirat", 1);
    demo_check(linux_chdir(g_dir) == 0, "chdir", 2);
    r = linux_getcwd(g_cwd, sizeof(g_cwd));
    demo_check(r > 0 && demo_endswith(g_cwd, g_dir), "getcwd", 3);
    make_file("alpha.txt");
    make_file("beta.txt");
    demo_check(linux_mkdirat(LINUX_AT_FDCWD, "sub", 0755) == 0,
               "mkdirat sub", 4);

    dirfd = linux_openat(LINUX_AT_FDCWD, ".",
                         LINUX_O_RDONLY | LINUX_O_DIRECTORY, 0);
    demo_check(dirfd >= 0, "open dot", 5);

    total = 0;
    for (;;) {
        n = linux_getdents64((int)dirfd, g_dents, sizeof(g_dents));
        demo_check(n >= 0, "getdents64", 6);
        if (n == 0) break;
        total += (unsigned long)n;
        off = 0;
        while (off < (unsigned long)n) {
            unsigned char *d = g_dents + off;
            unsigned char type = d[18];
            const char *name = (const char *)(d + 19);
            reclen = (unsigned long)d[16] | ((unsigned long)d[17] << 8);
            demo_check(reclen >= 24 && off + reclen <= (unsigned long)n,
                       "dirent reclen", 7);
            if (demo_streq(name, ".")) has_dot = 1;
            if (demo_streq(name, "alpha.txt")) has_alpha = 1;
            if (demo_streq(name, "beta.txt")) has_beta = 1;
            if (demo_streq(name, "sub")) has_sub = 1;
            if (type == LINUX_DT_DIR) seen_dir = 1;
            if (type == LINUX_DT_REG) seen_reg = 1;
            off += reclen;
        }
    }
    demo_check(total > 0, "directory not empty", 8);
    demo_check(has_dot && has_alpha && has_beta && has_sub, "directory names", 9);
    demo_check(seen_dir && seen_reg, "directory types", 10);
    demo_puts("getdents64: dot=1 alpha=1 beta=1 sub=1 dir=1 reg=1\n");
    linux_close((int)dirfd);

    /* fchdir: leave, then jump back through a directory descriptor. */
    dirfd = linux_openat(LINUX_AT_FDCWD, ".",
                         LINUX_O_RDONLY | LINUX_O_DIRECTORY, 0);
    demo_check(dirfd >= 0, "open dot 2", 11);
    demo_check(linux_chdir("..") == 0, "chdir ..", 12);
    demo_check(linux_fchdir((int)dirfd) == 0, "fchdir", 13);
    r = linux_getcwd(g_cwd, sizeof(g_cwd));
    demo_check(r > 0 && demo_endswith(g_cwd, g_dir), "fchdir cwd", 14);
    linux_close((int)dirfd);
    demo_puts("fchdir: cwd=");
    demo_puts(g_cwd);
    demo_puts("\n");

    /* unlinkat with and without AT_REMOVEDIR */
    demo_check(linux_unlinkat(LINUX_AT_FDCWD, "alpha.txt", 0) == 0,
               "unlink alpha", 15);
    demo_check(linux_unlinkat(LINUX_AT_FDCWD, "beta.txt", 0) == 0,
               "unlink beta", 16);
    demo_check(linux_unlinkat(LINUX_AT_FDCWD, "sub",
                             LINUX_AT_REMOVEDIR) == 0, "rmdir sub", 17);
    r = linux_unlinkat(LINUX_AT_FDCWD, "sub", LINUX_AT_REMOVEDIR);
    demo_check(r == -2, "rmdir missing ENOENT", 18);
    demo_check(linux_chdir("..") == 0, "chdir back", 19);
    demo_check(linux_unlinkat(LINUX_AT_FDCWD, g_dir,
                              LINUX_AT_REMOVEDIR) == 0, "rmdir root", 21);
    demo_puts("unlinkat: removed=alpha.txt,beta.txt,sub\n");
    demo_puts("cleanup: removed=");
    demo_puts(g_dir);
    demo_puts("\n");
    linux_exit(0);
}
