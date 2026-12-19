/* Compact end-to-end fixture for the extended Linux syscall set. */
#include "../../examples/linux_syscall.h"

#define CHECK(cond, code) do { if (!(cond)) linux_exit(code); } while (0)

static union {
    struct linux_stat64 st;
    char cwd[96];
    char buf[32];
    unsigned char dents[128];
} g_mem;
static struct linux_timespec g_ts1, g_ts2, g_res, g_req;
static struct linux_timeval g_tv;
static unsigned char g_rand[8];
static int g_tid_word;
#define g_cwd   (g_mem.cwd)
#define g_buf   (g_mem.buf)
#define g_dents (g_mem.dents)
#define g_st    (g_mem.st)

static int streq_(const char *a, const char *b)
{
    while (*a && *b) {
        if (*a != *b) return 0;
        ++a;
        ++b;
    }
    return *a == *b;
}

int main_(void)
{
    long r, fd, fd2, dirfd, n;
    long long pos;
    unsigned int i;
    int p[2], saw;

    /* ---- identity / misc ---- */
    r = linux_getpid();
    CHECK(r > 0 && linux_gettid() == r, 3);
    CHECK(linux_set_tid_address(&g_tid_word) == r, 4);
    CHECK(linux_getppid() >= 0, 5);
    CHECK(linux_getuid() == linux_geteuid() &&
          linux_getgid() == linux_getegid(), 6);
    CHECK(linux_ioctl(1, 0, 0) == -25, 7);
    CHECK(linux_sched_yield() == 0, 8);
    r = linux_umask(027);
    CHECK(r >= 0 && linux_umask((int)r) == 027, 9);

    /* ---- time / random ---- */
    CHECK(linux_clock_gettime(LINUX_CLOCK_REALTIME, &g_ts1) == 0 &&
          g_ts1.tv_sec > 1600000000, 10);
    CHECK(linux_clock_getres(LINUX_CLOCK_REALTIME, &g_res) == 0 &&
          g_res.tv_nsec > 0, 11);
    CHECK(linux_clock_getres(LINUX_CLOCK_REALTIME, 0) == 0, 12);
    CHECK(linux_gettimeofday(&g_tv, 0) == 0 &&
          g_tv.tv_sec > 1600000000, 13);
    g_req.tv_sec = 0;
    g_req.tv_nsec = 1000000;
    CHECK(linux_clock_gettime(LINUX_CLOCK_MONOTONIC, &g_ts1) == 0, 14);
    CHECK(linux_nanosleep(&g_req, 0) == 0, 15);
    CHECK(linux_clock_gettime(LINUX_CLOCK_MONOTONIC, &g_ts2) == 0, 16);
    CHECK(g_ts2.tv_sec > g_ts1.tv_sec ||
          (g_ts2.tv_sec == g_ts1.tv_sec && g_ts2.tv_nsec > g_ts1.tv_nsec), 17);
    for (i = 0; i < sizeof(g_rand); ++i) g_rand[i] = 0;
    CHECK(linux_getrandom(g_rand, sizeof(g_rand), 0) ==
          (long)sizeof(g_rand), 18);
    saw = 0;
    for (i = 0; i < sizeof(g_rand); ++i) if (g_rand[i]) saw = 1;
    CHECK(saw, 19);

    /* ---- filesystem ---- */
    linux_unlinkat(LINUX_AT_FDCWD, "extdir/f", 0);
    linux_unlinkat(LINUX_AT_FDCWD, "extdir/link", 0);
    linux_unlinkat(LINUX_AT_FDCWD, "extdir/sub", LINUX_AT_REMOVEDIR);
    linux_unlinkat(LINUX_AT_FDCWD, "extdir", LINUX_AT_REMOVEDIR);
    CHECK(linux_mkdirat(LINUX_AT_FDCWD, "extdir", 0755) == 0, 20);
    CHECK(linux_chdir("extdir") == 0, 21);
    CHECK(linux_getcwd(g_cwd, sizeof(g_cwd)) > 0, 22);

    fd = linux_openat(LINUX_AT_FDCWD, "f",
                      LINUX_O_RDWR | LINUX_O_CREAT | LINUX_O_TRUNC, 0644);
    CHECK(fd >= 0, 23);
    CHECK(linux_write((int)fd, "abcdef", sizeof("abcdef") - 1) == 6, 24);
    CHECK(linux_pwrite64((int)fd, "XY", 2, 2) == 2, 25);
    CHECK(linux_pread64((int)fd, g_buf, 6, 0) == 6, 26);
    g_buf[6] = 0;
    CHECK(streq_(g_buf, "abXYef"), 27);
    pos = -1;
    CHECK(linux_llseek((int)fd, 3, &pos, LINUX_SEEK_SET) == 0 && pos == 3, 28);
    CHECK(linux_read((int)fd, g_buf, 3) == 3, 29);
    g_buf[3] = 0;
    CHECK(streq_(g_buf, "Yef"), 30);
    CHECK(linux_ftruncate((int)fd, 4) == 0, 31);
    CHECK(linux_fsync((int)fd) == 0 && linux_fdatasync((int)fd) == 0, 32);
    CHECK(linux_fstat((int)fd, &g_st) == 0 && g_st.st_size == 4, 33);
    CHECK(LINUX_S_ISREG(g_st.st_mode), 34);
    CHECK(linux_close((int)fd) == 0, 35);
    CHECK(linux_newfstatat(LINUX_AT_FDCWD, "f", &g_st, 0) == 0 &&
          g_st.st_size == 4, 36);
    CHECK(linux_faccessat(LINUX_AT_FDCWD, "f", LINUX_F_OK) == 0, 37);
    CHECK(linux_faccessat2(LINUX_AT_FDCWD, "f", LINUX_R_OK, 0) == 0, 38);
    CHECK(linux_faccessat(LINUX_AT_FDCWD, "missing", LINUX_F_OK) == -2, 39);
    CHECK(linux_fchmodat(LINUX_AT_FDCWD, "f", 0644) == 0, 40);
    CHECK(linux_fchmodat2(LINUX_AT_FDCWD, "f", 0644, 0) == 0, 41);
    CHECK(linux_truncate("f", 2) == 0, 42);
    CHECK(linux_newfstatat(LINUX_AT_FDCWD, "f", &g_st, 0) == 0 &&
          g_st.st_size == 2, 43);
    CHECK(linux_fchownat(LINUX_AT_FDCWD, "f", LINUX_NO_CHANGE,
                         LINUX_NO_CHANGE, 0) == 0, 44);

    r = linux_symlinkat("f", LINUX_AT_FDCWD, "link");
    if (r == 0) {
        n = linux_readlinkat(LINUX_AT_FDCWD, "link", g_buf,
                             sizeof(g_buf) - 1);
        CHECK(n == 1 && g_buf[0] == 'f', 45);
        saw = 1;
    } else {
        saw = 0;
    }
    CHECK(linux_unlinkat(LINUX_AT_FDCWD, "link", 0) == 0 || !saw, 46);

    CHECK(linux_mkdirat(LINUX_AT_FDCWD, "sub", 0755) == 0, 47);
    dirfd = linux_openat(LINUX_AT_FDCWD, ".",
                         LINUX_O_RDONLY | LINUX_O_DIRECTORY, 0);
    CHECK(dirfd >= 0, 48);
    n = linux_getdents64((int)dirfd, g_dents, sizeof(g_dents));
    CHECK(n > 0 && (unsigned long)n <= sizeof(g_dents), 49);
    {
        unsigned long off = 0;
        int found = 0;
        while (off < (unsigned long)n) {
            unsigned long reclen = (unsigned long)g_dents[off + 16] |
                                   ((unsigned long)g_dents[off + 17] << 8);
            CHECK(reclen >= 24 && off + reclen <= (unsigned long)n, 50);
            if (streq_((const char *)(g_dents + off + 19), "sub")) found = 1;
            off += reclen;
        }
        CHECK(found, 51);
    }
    CHECK(linux_fchdir((int)dirfd) == 0, 52);
    CHECK(linux_close((int)dirfd) == 0, 53);

    CHECK(linux_unlinkat(LINUX_AT_FDCWD, "f", 0) == 0, 54);
    CHECK(linux_unlinkat(LINUX_AT_FDCWD, "sub", LINUX_AT_REMOVEDIR) == 0, 55);
    CHECK(linux_chdir("..") == 0, 56);
    CHECK(linux_unlinkat(LINUX_AT_FDCWD, "extdir", LINUX_AT_REMOVEDIR) == 0, 57);

    /* ---- pipe / dup / fcntl / dup3 ---- */
    CHECK(linux_pipe2(p, LINUX_O_CLOEXEC) == 0, 58);
    CHECK(linux_fcntl(p[0], LINUX_F_GETFD, 0) == LINUX_FD_CLOEXEC, 59);
    CHECK(linux_write(p[1], "Z", 1) == 1, 60);
    CHECK(linux_close(p[1]) == 0, 61);
    CHECK(linux_read(p[0], g_buf, 1) == 1 && g_buf[0] == 'Z', 62);
    CHECK(linux_close(p[0]) == 0, 63);
    fd = linux_dup(1);
    CHECK(fd >= 0, 64);
    CHECK(linux_fcntl((int)fd, LINUX_F_GETFL, 0) >= 0, 65);
    CHECK(linux_fcntl((int)fd, LINUX_F_SETFD, 1) == 0 &&
          linux_fcntl((int)fd, LINUX_F_GETFD, 0) == 1, 66);
    CHECK(linux_close((int)fd) == 0, 67);
    CHECK(linux_dup3(1, 1, 0) == -22, 68);
    CHECK(linux_dup3(1, 2, 0x1234) == -22, 69);

    CHECK(linux_write(1, "ext ok\n", sizeof("ext ok\n") - 1) == (long)(sizeof("ext ok\n") - 1), 70);
    if (saw) r = linux_write(1, "sym ok\n", 7);
    else r = linux_write(1, "sym skip\n", 9);
    CHECK(r == (saw ? 7 : 9), 71);
    linux_exit_group(0);
}
