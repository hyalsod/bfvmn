#ifndef BFVMN_LINUX_SYSCALL_H
#define BFVMN_LINUX_SYSCALL_H

/* Raw Linux RV32 (asm-generic) syscall wrappers for bfvmn.
 * a7 = syscall number, a0..a5 = arguments, a0 = result.
 * Errors are negative Linux errno values. Compile with --linux-syscalls.
 */

typedef unsigned int linux_u32;
typedef unsigned long long linux_u64;
typedef long long linux_s64;
typedef unsigned int linux_socklen_t;

/* Linux socket ABI, with network byte order for ports and IP addresses. */
struct linux_sockaddr { unsigned short sa_family; char sa_data[14]; };
struct linux_in_addr { linux_u32 s_addr; };
struct linux_in6_addr { unsigned char s6_addr[16]; };
struct linux_sockaddr_in {
    unsigned short sin_family, sin_port;
    struct linux_in_addr sin_addr;
    unsigned char sin_zero[8];
};
struct linux_sockaddr_in6 {
    unsigned short sin6_family, sin6_port;
    linux_u32 sin6_flowinfo;
    struct linux_in6_addr sin6_addr;
    linux_u32 sin6_scope_id;
};
struct linux_sockaddr_un { unsigned short sun_family; char sun_path[108]; };
struct linux_sockaddr_storage {
    unsigned short ss_family;
    unsigned char __data[126];
} __attribute__((aligned(4)));

#define LINUX_AF_UNSPEC 0
#define LINUX_AF_UNIX 1
#define LINUX_AF_INET 2
#define LINUX_AF_INET6 10
#define LINUX_SOCK_STREAM 1
#define LINUX_SOCK_DGRAM 2
#define LINUX_SOCK_SEQPACKET 5
#define LINUX_SOCK_NONBLOCK 2048
#define LINUX_SOCK_CLOEXEC 524288
#define LINUX_IPPROTO_IP 0
#define LINUX_IPPROTO_TCP 6
#define LINUX_IPPROTO_UDP 17
#define LINUX_IPPROTO_IPV6 41
#define LINUX_SOL_SOCKET 1
#define LINUX_SO_REUSEADDR 2
#define LINUX_SO_TYPE 3
#define LINUX_SO_ERROR 4
#define LINUX_SO_BROADCAST 6
#define LINUX_SO_SNDBUF 7
#define LINUX_SO_RCVBUF 8
#define LINUX_SO_KEEPALIVE 9
#define LINUX_SO_LINGER 13
#define LINUX_SO_REUSEPORT 15
#define LINUX_SO_RCVTIMEO 20
#define LINUX_SO_SNDTIMEO 21
#define LINUX_SO_ACCEPTCONN 30
#define LINUX_TCP_NODELAY 1
#define LINUX_IPV6_V6ONLY 26
#define LINUX_MSG_OOB 1
#define LINUX_MSG_PEEK 2
#define LINUX_MSG_DONTROUTE 4
#define LINUX_MSG_TRUNC 32
#define LINUX_MSG_DONTWAIT 64
#define LINUX_MSG_EOR 128
#define LINUX_MSG_WAITALL 256
#define LINUX_MSG_NOSIGNAL 16384
#define LINUX_MSG_MORE 32768
#define LINUX_SHUT_RD 0
#define LINUX_SHUT_WR 1
#define LINUX_SHUT_RDWR 2
#define LINUX_INADDR_ANY 0u
#define LINUX_INADDR_LOOPBACK 0x7f000001u
struct linux_linger { int l_onoff, l_linger; };
struct linux_timeval_socket { int tv_sec, tv_usec; };
struct linux_iovec { void *iov_base; unsigned long iov_len; };
struct linux_msghdr {
    void *msg_name;
    linux_socklen_t msg_namelen;
    struct linux_iovec *msg_iov;
    unsigned long msg_iovlen;
    void *msg_control;
    unsigned long msg_controllen;
    int msg_flags;
};
#define LINUX_MSG_CTRUNC 8
#define LINUX_MSG_CMSG_CLOEXEC 0x40000000

static inline unsigned short linux_htons(unsigned short v)
{ return (unsigned short)((v << 8) | (v >> 8)); }
static inline linux_u32 linux_htonl(linux_u32 v)
{ return (v << 24) | ((v << 8) & 0x00ff0000u) |
         ((v >> 8) & 0x0000ff00u) | (v >> 24); }

struct linux_timespec {
    int tv_sec;
    long tv_nsec;
};

struct linux_timeval {
    int tv_sec;
    int tv_usec;
};

/* asm-generic 32-bit struct stat64 (104 bytes). */
struct linux_stat64 {
    linux_u64 st_dev;
    linux_u64 st_ino;
    linux_u32 st_mode;
    linux_u32 st_nlink;
    linux_u32 st_uid;
    linux_u32 st_gid;
    linux_u64 st_rdev;
    linux_u64 __pad1;
    linux_s64 st_size;
    int st_blksize;
    int __pad2;
    linux_s64 st_blocks;
    int st_atime;
    linux_u32 st_atime_nsec;
    int st_mtime;
    linux_u32 st_mtime_nsec;
    int st_ctime;
    linux_u32 st_ctime_nsec;
    linux_u32 __unused4;
    linux_u32 __unused5;
};

/* asm-generic struct utsname (6 * 65 bytes). */
struct linux_utsname {
    char sysname[65];
    char nodename[65];
    char release[65];
    char version[65];
    char machine[65];
    char domainname[65];
};

/* struct linux_dirent64 */
struct linux_dirent64 {
    linux_u64 d_ino;
    linux_s64 d_off;
    unsigned short d_reclen;
    unsigned char d_type;
    char d_name[];
};

#define LINUX_AT_FDCWD (-100)
#define LINUX_AT_SYMLINK_NOFOLLOW 0x100
#define LINUX_AT_REMOVEDIR 0x200
#define LINUX_AT_EACCESS 0x200
#define LINUX_AT_SYMLINK_FOLLOW 0x400
#define LINUX_AT_EMPTY_PATH 0x1000

#define LINUX_O_RDONLY 0
#define LINUX_O_WRONLY 1
#define LINUX_O_RDWR 2
#define LINUX_O_CREAT 64
#define LINUX_O_EXCL 128
#define LINUX_O_NOCTTY 256
#define LINUX_O_TRUNC 512
#define LINUX_O_APPEND 1024
#define LINUX_O_NONBLOCK 2048
#define LINUX_O_LARGEFILE 32768
#define LINUX_O_DIRECTORY 65536
#define LINUX_O_NOFOLLOW 131072
#define LINUX_O_CLOEXEC 524288

#define LINUX_SEEK_SET 0
#define LINUX_SEEK_CUR 1
#define LINUX_SEEK_END 2

#define LINUX_F_DUPFD 0
#define LINUX_F_GETFD 1
#define LINUX_F_SETFD 2
#define LINUX_F_GETFL 3
#define LINUX_F_SETFL 4
#define LINUX_F_DUPFD_CLOEXEC 1030
#define LINUX_FD_CLOEXEC 1

#define LINUX_RENAME_NOREPLACE 1
#define LINUX_RENAME_EXCHANGE 2

#define LINUX_F_OK 0
#define LINUX_X_OK 1
#define LINUX_W_OK 2
#define LINUX_R_OK 4

#define LINUX_S_IFMT 00170000
#define LINUX_S_IFSOCK 0140000
#define LINUX_S_IFLNK 0120000
#define LINUX_S_IFREG 0100000
#define LINUX_S_IFBLK 0060000
#define LINUX_S_IFDIR 0040000
#define LINUX_S_IFCHR 0020000
#define LINUX_S_IFIFO 0010000
#define LINUX_S_ISREG(m) (((m) & LINUX_S_IFMT) == LINUX_S_IFREG)
#define LINUX_S_ISDIR(m) (((m) & LINUX_S_IFMT) == LINUX_S_IFDIR)
#define LINUX_S_ISLNK(m) (((m) & LINUX_S_IFMT) == LINUX_S_IFLNK)

#define LINUX_DT_UNKNOWN 0
#define LINUX_DT_FIFO 1
#define LINUX_DT_CHR 2
#define LINUX_DT_DIR 4
#define LINUX_DT_BLK 6
#define LINUX_DT_REG 8
#define LINUX_DT_LNK 10
#define LINUX_DT_SOCK 12

#define LINUX_CLOCK_REALTIME 0
#define LINUX_CLOCK_MONOTONIC 1
#define LINUX_CLOCK_MONOTONIC_RAW 4
#define LINUX_CLOCK_REALTIME_COARSE 5
#define LINUX_CLOCK_MONOTONIC_COARSE 6
#define LINUX_CLOCK_BOOTTIME 7

#define LINUX_NO_CHANGE ((unsigned int)-1)

static inline __attribute__((always_inline)) long linux_call6(long nr, long x0, long x1, long x2, long x3,
                               long x4, long x5)
{
    register long a0 asm("a0") = x0;
    register long a1 asm("a1") = x1;
    register long a2 asm("a2") = x2;
    register long a3 asm("a3") = x3;
    register long a4 asm("a4") = x4;
    register long a5 asm("a5") = x5;
    register long a7 asm("a7") = nr;
    asm volatile("ecall" : "+r"(a0)
                 : "r"(a1), "r"(a2), "r"(a3), "r"(a4), "r"(a5), "r"(a7)
                 : "memory");
    return a0;
}

static inline long linux_call4(long nr, long x0, long x1, long x2, long x3)
{
    return linux_call6(nr, x0, x1, x2, x3, 0, 0);
}

static inline void linux_split64(long long value, long *lo, long *hi)
{
    unsigned long long u = (unsigned long long)value;
    *lo = (long)(u & 0xffffffffULL);
    *hi = (long)(u >> 32);
}

static inline long linux_openat(int dir, const char *path, int flags, int mode)
{ return linux_call6(56, dir, (long)path, flags, mode, 0, 0); }
static inline long linux_close(int fd)
{ return linux_call6(57, fd, 0, 0, 0, 0, 0); }
static inline long linux_read(int fd, void *buf, unsigned long len)
{ return linux_call6(63, fd, (long)buf, (long)len, 0, 0, 0); }
static inline long linux_write(int fd, const void *buf, unsigned long len)
{ return linux_call6(64, fd, (long)buf, (long)len, 0, 0, 0); }
static inline long linux_socket(int domain, int type, int protocol)
{ return linux_call6(198, domain, type, protocol, 0, 0, 0); }
static inline long linux_socketpair(int domain, int type, int protocol, int pair[2])
{ return linux_call6(199, domain, type, protocol, (long)pair, 0, 0); }
static inline long linux_bind(int fd, const void *addr, linux_socklen_t len)
{ return linux_call6(200, fd, (long)addr, len, 0, 0, 0); }
static inline long linux_listen(int fd, int backlog)
{ return linux_call6(201, fd, backlog, 0, 0, 0, 0); }
static inline long linux_accept(int fd, void *addr, linux_socklen_t *len)
{ return linux_call6(202, fd, (long)addr, (long)len, 0, 0, 0); }
static inline long linux_connect(int fd, const void *addr, linux_socklen_t len)
{ return linux_call6(203, fd, (long)addr, len, 0, 0, 0); }
static inline long linux_getsockname(int fd, void *addr, linux_socklen_t *len)
{ return linux_call6(204, fd, (long)addr, (long)len, 0, 0, 0); }
static inline long linux_getpeername(int fd, void *addr, linux_socklen_t *len)
{ return linux_call6(205, fd, (long)addr, (long)len, 0, 0, 0); }
static inline long linux_sendto(int fd, const void *buf, unsigned long len, int flags,
                                const void *addr, linux_socklen_t addrlen)
{ return linux_call6(206, fd, (long)buf, len, flags, (long)addr, addrlen); }
static inline long linux_recvfrom(int fd, void *buf, unsigned long len, int flags,
                                  void *addr, linux_socklen_t *addrlen)
{ return linux_call6(207, fd, (long)buf, len, flags, (long)addr, (long)addrlen); }
static inline long linux_send(int fd, const void *buf, unsigned long len, int flags)
{ return linux_sendto(fd, buf, len, flags, (const void *)0, 0); }
static inline long linux_recv(int fd, void *buf, unsigned long len, int flags)
{ return linux_recvfrom(fd, buf, len, flags, (void *)0, (linux_socklen_t *)0); }
static inline long linux_setsockopt(int fd, int level, int opt, const void *value,
                                    linux_socklen_t len)
{ return linux_call6(208, fd, level, opt, (long)value, len, 0); }
static inline long linux_getsockopt(int fd, int level, int opt, void *value,
                                    linux_socklen_t *len)
{ return linux_call6(209, fd, level, opt, (long)value, (long)len, 0); }
static inline long linux_shutdown(int fd, int how)
{ return linux_call6(210, fd, how, 0, 0, 0, 0); }
static inline long linux_sendmsg(int fd, const struct linux_msghdr *msg, int flags)
{ return linux_call6(211, fd, (long)msg, flags, 0, 0, 0); }
static inline long linux_recvmsg(int fd, struct linux_msghdr *msg, int flags)
{ return linux_call6(212, fd, (long)msg, flags, 0, 0, 0); }
static inline long linux_accept4(int fd, void *addr, linux_socklen_t *len, int flags)
{ return linux_call6(242, fd, (long)addr, (long)len, flags, 0, 0); }
static inline long linux_pread64(int fd, void *buf, unsigned long len,
                                 long long offset)
{
    long lo, hi;
    linux_split64(offset, &lo, &hi);
    return linux_call6(67, fd, (long)buf, (long)len, lo, hi, 0);
}
static inline long linux_pwrite64(int fd, const void *buf, unsigned long len,
                                  long long offset)
{
    long lo, hi;
    linux_split64(offset, &lo, &hi);
    return linux_call6(68, fd, (long)buf, (long)len, lo, hi, 0);
}
static inline long linux_llseek(int fd, long long offset, long long *result,
                                int whence)
{
    long lo, hi;
    linux_split64(offset, &lo, &hi);
    return linux_call6(62, fd, hi, lo, (long)result, whence, 0);
}
static inline long linux_fstat(int fd, struct linux_stat64 *st)
{ return linux_call6(80, fd, (long)st, 0, 0, 0, 0); }
static inline long linux_newfstatat(int dirfd, const char *path,
                                    struct linux_stat64 *st, int flags)
{ return linux_call6(79, dirfd, (long)path, (long)st, flags, 0, 0); }
static inline long linux_faccessat(int dirfd, const char *path, int mode)
{ return linux_call6(48, dirfd, (long)path, mode, 0, 0, 0); }
static inline long linux_faccessat2(int dirfd, const char *path, int mode,
                                    int flags)
{ return linux_call6(439, dirfd, (long)path, mode, flags, 0, 0); }
static inline long linux_chdir(const char *path)
{ return linux_call6(49, (long)path, 0, 0, 0, 0, 0); }
static inline long linux_fchdir(int fd)
{ return linux_call6(50, fd, 0, 0, 0, 0, 0); }
static inline long linux_getcwd(char *buf, unsigned long size)
{ return linux_call6(17, (long)buf, (long)size, 0, 0, 0, 0); }
static inline long linux_mkdirat(int dirfd, const char *path, int mode)
{ return linux_call6(34, dirfd, (long)path, mode, 0, 0, 0); }
static inline long linux_unlinkat(int dirfd, const char *path, int flags)
{ return linux_call6(35, dirfd, (long)path, flags, 0, 0, 0); }
static inline long linux_symlinkat(const char *target, int newdirfd,
                                   const char *linkpath)
{ return linux_call6(36, (long)target, newdirfd, (long)linkpath, 0, 0, 0); }
static inline long linux_linkat(int olddirfd, const char *oldpath,
                                int newdirfd, const char *newpath, int flags)
{
    return linux_call6(37, olddirfd, (long)oldpath, newdirfd, (long)newpath,
                       flags, 0);
}
static inline long linux_renameat(int olddirfd, const char *oldpath,
                                  int newdirfd, const char *newpath)
{
    return linux_call6(38, olddirfd, (long)oldpath, newdirfd, (long)newpath,
                       0, 0);
}
static inline long linux_renameat2(int olddirfd, const char *oldpath,
                                   int newdirfd, const char *newpath, int flags)
{
    return linux_call6(276, olddirfd, (long)oldpath, newdirfd, (long)newpath,
                       flags, 0);
}
static inline long linux_readlinkat(int dirfd, const char *path, char *buf,
                                    unsigned long bufsiz)
{ return linux_call6(78, dirfd, (long)path, (long)buf, (long)bufsiz, 0, 0); }
static inline long linux_dup(int oldfd)
{ return linux_call6(23, oldfd, 0, 0, 0, 0, 0); }
static inline long linux_dup3(int oldfd, int newfd, int flags)
{ return linux_call6(24, oldfd, newfd, flags, 0, 0, 0); }
static inline long linux_fcntl(int fd, int cmd, long arg)
{ return linux_call6(25, fd, cmd, arg, 0, 0, 0); }
static inline long linux_pipe2(int pipefd[2], int flags)
{ return linux_call6(59, (long)pipefd, flags, 0, 0, 0, 0); }
static inline long linux_fsync(int fd)
{ return linux_call6(82, fd, 0, 0, 0, 0, 0); }
static inline long linux_fdatasync(int fd)
{ return linux_call6(83, fd, 0, 0, 0, 0, 0); }
static inline long linux_sync(void)
{ return linux_call6(81, 0, 0, 0, 0, 0, 0); }
static inline long linux_ftruncate(int fd, long long length)
{
    long lo, hi;
    linux_split64(length, &lo, &hi);
    return linux_call6(46, fd, lo, hi, 0, 0, 0);
}
static inline long linux_truncate(const char *path, long long length)
{
    long lo, hi;
    linux_split64(length, &lo, &hi);
    return linux_call6(45, (long)path, lo, hi, 0, 0, 0);
}
static inline long linux_fchmod(int fd, int mode)
{ return linux_call6(52, fd, mode, 0, 0, 0, 0); }
static inline long linux_fchmodat(int dirfd, const char *path, int mode)
{ return linux_call6(53, dirfd, (long)path, mode, 0, 0, 0); }
static inline long linux_fchmodat2(int dirfd, const char *path, int mode,
                                   int flags)
{ return linux_call6(452, dirfd, (long)path, mode, flags, 0, 0); }
static inline long linux_fchown(int fd, unsigned uid, unsigned gid)
{ return linux_call6(55, fd, (long)uid, (long)gid, 0, 0, 0); }
static inline long linux_fchownat(int dirfd, const char *path, unsigned uid,
                                  unsigned gid, int flags)
{
    return linux_call6(54, dirfd, (long)path, (long)uid, (long)gid, flags, 0);
}
static inline long linux_umask(int mask)
{ return linux_call6(166, mask, 0, 0, 0, 0, 0); }
static inline long linux_getdents64(int fd, void *dirp, unsigned long count)
{ return linux_call6(61, fd, (long)dirp, (long)count, 0, 0, 0); }
static inline long linux_uname(struct linux_utsname *buf)
{ return linux_call6(160, (long)buf, 0, 0, 0, 0, 0); }
static inline long linux_clock_gettime(int clk, struct linux_timespec *tp)
{ return linux_call6(113, clk, (long)tp, 0, 0, 0, 0); }
static inline long linux_clock_getres(int clk, struct linux_timespec *tp)
{ return linux_call6(114, clk, (long)tp, 0, 0, 0, 0); }
static inline long linux_gettimeofday(struct linux_timeval *tv, void *tz)
{ return linux_call6(169, (long)tv, (long)tz, 0, 0, 0, 0); }
static inline long linux_nanosleep(const struct linux_timespec *req,
                                   struct linux_timespec *rem)
{ return linux_call6(101, (long)req, (long)rem, 0, 0, 0, 0); }
static inline long linux_getrandom(void *buf, unsigned long len, unsigned flags)
{ return linux_call6(278, (long)buf, (long)len, flags, 0, 0, 0); }
static inline long linux_getpid(void)
{ return linux_call6(172, 0, 0, 0, 0, 0, 0); }
static inline long linux_getppid(void)
{ return linux_call6(173, 0, 0, 0, 0, 0, 0); }
static inline long linux_getuid(void)
{ return linux_call6(174, 0, 0, 0, 0, 0, 0); }
static inline long linux_geteuid(void)
{ return linux_call6(175, 0, 0, 0, 0, 0, 0); }
static inline long linux_getgid(void)
{ return linux_call6(176, 0, 0, 0, 0, 0, 0); }
static inline long linux_getegid(void)
{ return linux_call6(177, 0, 0, 0, 0, 0, 0); }
static inline long linux_gettid(void)
{ return linux_call6(178, 0, 0, 0, 0, 0, 0); }
static inline long linux_set_tid_address(int *tidptr)
{ return linux_call6(96, (long)tidptr, 0, 0, 0, 0, 0); }
static inline long linux_sched_yield(void)
{ return linux_call6(124, 0, 0, 0, 0, 0, 0); }
static inline long linux_ioctl(int fd, unsigned long req, unsigned long arg)
{ return linux_call6(29, fd, (long)req, (long)arg, 0, 0, 0); }

__attribute__((noreturn)) static inline void linux_exit(int status)
{
    linux_call6(93, status, 0, 0, 0, 0, 0);
    __builtin_unreachable();
}
__attribute__((noreturn)) static inline void linux_exit_group(int status)
{
    linux_call6(94, status, 0, 0, 0, 0, 0);
    __builtin_unreachable();
}
#endif
