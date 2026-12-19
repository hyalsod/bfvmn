/* Identity, time, random and misc syscalls.
 *
 *   python compiler.py examples/linux_sysinfo.c --entry main_ --linux-syscalls --run
 */
#include "linux_demo.h"

static struct linux_utsname g_uts;
static struct linux_timespec g_real, g_t1, g_t2, g_res, g_req;
static struct linux_timeval g_tv;
static unsigned char g_rand[16];
static int g_tid_word;

int main_(void)
{
    long r;
    long pid, ppid, uid, euid, gid, egid, tid;
    int i, nonzero, later;

    /* ---- uname ---- */
    r = linux_uname(&g_uts);
    demo_check(r == 0, "uname", 1);
    demo_check(demo_streq(g_uts.sysname, "Linux") &&
               demo_streq(g_uts.machine, "riscv32"), "uname fields", 2);
    demo_puts("uname: ");
    demo_puts(g_uts.sysname);
    demo_puts(" ");
    demo_puts(g_uts.machine);
    demo_puts("\n");

    /* ---- process / user identity ---- */
    pid = linux_getpid();
    ppid = linux_getppid();
    uid = linux_getuid();
    euid = linux_geteuid();
    gid = linux_getgid();
    egid = linux_getegid();
    tid = linux_gettid();
    demo_check(pid > 0 && ppid >= 0, "pid/ppid", 3);
    demo_check(uid == euid && gid == egid, "uid/gid", 4);
    demo_check(tid == pid, "tid==pid", 5);
    r = linux_set_tid_address(&g_tid_word);
    demo_check(r == pid, "set_tid_address", 6);
    demo_puts("identity: pid=");
    vm_putdec((unsigned long)pid);
    demo_puts(" ppid=");
    vm_putdec((unsigned long)ppid);
    demo_puts(" uid=");
    vm_putdec((unsigned long)uid);
    demo_puts(" euid=");
    vm_putdec((unsigned long)euid);
    demo_puts(" gid=");
    vm_putdec((unsigned long)gid);
    demo_puts(" egid=");
    vm_putdec((unsigned long)egid);
    demo_puts(" tid=");
    vm_putdec((unsigned long)tid);
    demo_puts("\n");

    /* ---- clock_gettime / nanosleep / clock_getres ---- */
    r = linux_clock_gettime(LINUX_CLOCK_REALTIME, &g_real);
    demo_check(r == 0 && g_real.tv_sec > 1600000000, "clock_gettime realtime", 7);
    g_req.tv_sec = 0;
    g_req.tv_nsec = 5000000; /* 5 ms */
    r = linux_nanosleep(&g_req, 0);
    demo_check(r == 0, "nanosleep", 8);
    r = linux_clock_gettime(LINUX_CLOCK_MONOTONIC, &g_t1);
    demo_check(r == 0, "clock_gettime monotonic 1", 9);
    r = linux_clock_gettime(LINUX_CLOCK_MONOTONIC, &g_t2);
    demo_check(r == 0, "clock_gettime monotonic 2", 10);
    r = linux_clock_getres(LINUX_CLOCK_REALTIME, &g_res);
    demo_check(r == 0 && g_res.tv_nsec > 0, "clock_getres", 11);
    demo_check(linux_clock_getres(LINUX_CLOCK_REALTIME, 0) == 0,
               "clock_getres NULL", 12);
    /* Sleep then compare monotonic times so ordering is deterministic. */
    r = linux_clock_gettime(LINUX_CLOCK_MONOTONIC, &g_t1);
    demo_check(r == 0, "monotonic before", 13);
    r = linux_nanosleep(&g_req, 0);
    demo_check(r == 0, "nanosleep 2", 14);
    r = linux_clock_gettime(LINUX_CLOCK_MONOTONIC, &g_t2);
    demo_check(r == 0, "monotonic after", 15);
    later = (g_t2.tv_sec > g_t1.tv_sec) ||
            (g_t2.tv_sec == g_t1.tv_sec && g_t2.tv_nsec > g_t1.tv_nsec);
    demo_check(later, "monotonic increased", 16);
    demo_puts("time: realtime=");
    vm_putdec((unsigned long)g_real.tv_sec);
    demo_puts(".");
    vm_putdec((unsigned long)g_real.tv_nsec);
    demo_puts(" resolution_ns=");
    vm_putdec((unsigned long)g_res.tv_nsec);
    demo_puts(" monotonic_delta_ns=");
    vm_putdec((unsigned long)((g_t2.tv_sec - g_t1.tv_sec) * 1000000000L +
                             g_t2.tv_nsec - g_t1.tv_nsec));
    demo_puts("\n");

    /* ---- gettimeofday ---- */
    r = linux_gettimeofday(&g_tv, 0);
    demo_check(r == 0 && g_tv.tv_sec > 1600000000, "gettimeofday", 17);
    demo_puts("gettimeofday: sec=");
    vm_putdec((unsigned long)g_tv.tv_sec);
    demo_puts(" usec=");
    vm_putdec((unsigned long)g_tv.tv_usec);
    demo_puts("\n");

    /* ---- getrandom ---- */
    for (i = 0; i < 16; ++i) g_rand[i] = 0;
    r = linux_getrandom(g_rand, sizeof(g_rand), 0);
    demo_check(r == 16, "getrandom len", 18);
    nonzero = 0;
    for (i = 0; i < 16; ++i) if (g_rand[i]) nonzero = 1;
    demo_check(nonzero, "getrandom nonzero", 19);
    demo_puts("getrandom: len=16 bytes=0x");
    for (i = 0; i < 16; ++i) vm_puthex8(g_rand[i]);
    demo_puts("\n");
    long random_zero = linux_getrandom(g_rand, 0, 0);
    demo_check(random_zero == 0, "getrandom zero len", 20);
    long random_bad = linux_getrandom(g_rand, sizeof(g_rand), 8);
    demo_check(random_bad == -22, "getrandom bad flags", 21);
    demo_puts("getrandom edge: zero_len_ret=0x");
    demo_puthex32((unsigned long)random_zero);
    demo_puts(" bad_flags_ret=0x");
    demo_puthex32((unsigned long)random_bad);
    demo_puts("\n");

    /* ---- umask / ioctl / sched_yield ---- */
    r = linux_umask(027);
    demo_check(r >= 0, "umask get", 22);
    {
        long current = linux_umask((int)r);
        demo_check(current == 027, "umask set", 23);
        demo_puts("umask: previous=0x");
        demo_puthex32((unsigned long)r);
        demo_puts(" restored_previous=0x");
        demo_puthex32((unsigned long)current);
        demo_puts("\n");
    }
    r = linux_ioctl(1, 0x5413, 0);
    demo_check(r == -25, "ioctl ENOTTY", 24);
    demo_puts("ioctl: ret=0x");
    demo_puthex32((unsigned long)r);
    demo_puts(" (ENOTTY)\n");
    r = linux_sched_yield();
    demo_check(r == 0, "sched_yield", 25);
    demo_puts("sched_yield: ret=0x");
    demo_puthex32((unsigned long)r);
    demo_puts("\n");

    linux_exit_group(0);
}
