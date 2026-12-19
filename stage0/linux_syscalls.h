/* BFSC1/BFSC2 transport and host implementation of Linux RV32 syscalls.
 * Included by bf_run.c after OutBuf, ob_flush and ib_getc.
 *
 * BFSC1 (legacy, still accepted):  RS "BFSC1 " nr a0 a2 a3 ":" payload LF
 * BFSC2 (emitted by the compiler): RS "BFSC2 " nr a0..a5 ":" [blob](:[blob])* LF
 * Reply: 8 hex digits result, then for successful calls returning guest data
 * BFSC2 appends ":" + hex bytes.
 */
#ifndef BF_LINUX_SYSCALLS_H
#define BF_LINUX_SYSCALLS_H

#include <stddef.h>

#ifdef _WIN32
#include <process.h>
#include <wchar.h>
#else
#include <dirent.h>
#include <sched.h>
#include <unistd.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <time.h>
#include <sys/socket.h>
#include <sys/uio.h>
#include <sys/un.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/time.h>
#endif

#define SC_MAX_DATA 4096
#define SC_MAX_REPLY (SC_MAX_DATA + 136)
#define SC_MAX_IO 4096
#define SC_FSCTL_GET_REPARSE_POINT 0x000900A8u
#define SC_MAX_PAYLOAD 8192
#define SC_MAX_IN 4
#define SC_MAX_FDS 256
#define SC_FRAME_SIZE (64 + 2 * SC_MAX_PAYLOAD + SC_MAX_IN + 1)

/* Linux errno values used by the guest ABI. */
#define LX_EPERM 1
#define LX_ENOENT 2
#define LX_EINTR 4
#define LX_EIO 5
#define LX_EBADF 9
#define LX_EAGAIN 11
#define LX_ENOMEM 12
#define LX_EACCES 13
#define LX_EFAULT 14
#define LX_EEXIST 17
#define LX_ENOTDIR 20
#define LX_EISDIR 21
#define LX_EINVAL 22
#define LX_EMFILE 24
#define LX_ENOTTY 25
#define LX_ENOSPC 28
#define LX_ESPIPE 29
#define LX_EPIPE 32
#define LX_ERANGE 34
#define LX_ENAMETOOLONG 36
#define LX_ENOSYS 38
#define LX_ENOTEMPTY 39
#define LX_ELOOP 40
#define LX_EOVERFLOW 75
#define LX_ENOTSUP 95

typedef struct {
    unsigned long long ino;
    unsigned char type;
    char *name;
} ScDirEntry;

typedef struct {
    int loaded;
    ScDirEntry *entries;
    size_t count, cap, pos;
    char *path; /* absolute UTF-8 path of the directory */
    int refs;
} ScDir;

enum {
    FD_FREE = 0,
    FD_HOST = 1,   /* host file descriptor */
    FD_STDIN = 2,  /* runner input stream */
    FD_STDOUT = 3, /* runner stdout */
    FD_STDERR = 4, /* runner stderr */
    FD_DIR = 5,    /* directory handle tracked by ScDir */
    FD_SOCKET = 6
};

#ifdef _WIN32
typedef SOCKET ScNativeSock;
#define SC_INVALID_SOCK INVALID_SOCKET
#else
typedef int ScNativeSock;
#define SC_INVALID_SOCK (-1)
#endif

typedef struct {
    ScNativeSock native;
    int refs, family, flags;
} ScSocket;

typedef struct {
    int kind;
    int hostfd;
    int flags;
    int fdflags; /* FD_CLOEXEC bookkeeping */
    ScDir *dir;
    ScSocket *sock;
} ScFd;

typedef struct {
    unsigned char frame[SC_FRAME_SIZE];
    char reply[8 + 2 * SC_MAX_REPLY + 2];
    size_t frame_len, reply_len, reply_pos;
    int collecting, overflow, trace;
    ScFd fd[SC_MAX_FDS];
    int exited, exit_status;
    unsigned int umask_val;
    int sockets_initialized;
} LinuxIO;

typedef struct {
    uint32_t nr, a0, a1, a2, a3, a4, a5;
    const unsigned char *in[SC_MAX_IN];
    size_t in_len[SC_MAX_IN];
    int n_in;
    int legacy;
} ScReq;

static void sc_dir_unref(ScDir *d);
static int sc_getpid_compat(void);

static void linux_io_init(LinuxIO *s, int trace)
{
    memset(s, 0, sizeof(*s));
    s->trace = trace;
    s->umask_val = 022;
    s->fd[0].kind = FD_STDIN;
    s->fd[0].hostfd = 0;
    s->fd[0].flags = 0;
    s->fd[1].kind = FD_STDOUT;
    s->fd[1].hostfd = 1;
    s->fd[1].flags = 1;
    s->fd[2].kind = FD_STDERR;
    s->fd[2].hostfd = 2;
    s->fd[2].flags = 1;
}

/* Render the wire frame on one line, escaping control bytes and backslashes. */
static void sc_trace_frame(const LinuxIO *s)
{
    static const char hex[] = "0123456789abcdef";
    char buf[256];
    size_t n = 0;
    fputs("[bf_run:syscall] > ", stderr);
    for (size_t i = 0; i < s->frame_len; ++i) {
        unsigned char c = s->frame[i];
        if (n + 4 > sizeof(buf)) {
            fwrite(buf, 1, n, stderr);
            n = 0;
        }
        if (c == '\\') { buf[n++] = '\\'; buf[n++] = '\\'; }
        else if (c >= 32 && c <= 126) buf[n++] = (char)c;
        else {
            buf[n++] = '\\'; buf[n++] = 'x';
            buf[n++] = hex[c >> 4]; buf[n++] = hex[c & 15];
        }
    }
    fwrite(buf, 1, n, stderr);
    if (s->overflow) fputs(" [truncated]", stderr);
    fputs("\\n\n", stderr);
    fflush(stderr); /* The syscall may block on input. */
}

static const char *sc_name(uint32_t nr)
{
    switch (nr) {
    case 17: return "getcwd";
    case 23: return "dup";
    case 24: return "dup3";
    case 25: return "fcntl";
    case 29: return "ioctl";
    case 34: return "mkdirat";
    case 35: return "unlinkat";
    case 36: return "symlinkat";
    case 37: return "linkat";
    case 38: return "renameat";
    case 45: return "truncate";
    case 46: return "ftruncate";
    case 48: return "faccessat";
    case 49: return "chdir";
    case 50: return "fchdir";
    case 52: return "fchmod";
    case 53: return "fchmodat";
    case 54: return "fchownat";
    case 55: return "fchown";
    case 56: return "openat";
    case 57: return "close";
    case 59: return "pipe2";
    case 61: return "getdents64";
    case 62: return "llseek";
    case 63: return "read";
    case 64: return "write";
    case 67: return "pread64";
    case 68: return "pwrite64";
    case 78: return "readlinkat";
    case 79: return "newfstatat";
    case 80: return "fstat";
    case 81: return "sync";
    case 82: return "fsync";
    case 83: return "fdatasync";
    case 93: return "exit";
    case 94: return "exit_group";
    case 96: return "set_tid_address";
    case 101: return "nanosleep";
    case 113: return "clock_gettime";
    case 114: return "clock_getres";
    case 124: return "sched_yield";
    case 160: return "uname";
    case 166: return "umask";
    case 169: return "gettimeofday";
    case 172: return "getpid";
    case 173: return "getppid";
    case 174: return "getuid";
    case 175: return "geteuid";
    case 176: return "getgid";
    case 177: return "getegid";
    case 178: return "gettid";
    case 198: return "socket";
    case 199: return "socketpair";
    case 200: return "bind";
    case 201: return "listen";
    case 202: return "accept";
    case 203: return "connect";
    case 204: return "getsockname";
    case 205: return "getpeername";
    case 206: return "sendto";
    case 207: return "recvfrom";
    case 208: return "setsockopt";
    case 209: return "getsockopt";
    case 210: return "shutdown";
    case 211: return "sendmsg";
    case 212: return "recvmsg";
    case 242: return "accept4";
    case 276: return "renameat2";
    case 278: return "getrandom";
    case 439: return "faccessat2";
    case 452: return "fchmodat2";
    default: return "unknown";
    }
}

static void sc_dir_free(ScDir *d)
{
    size_t i;
    if (!d) return;
    for (i = 0; i < d->count; ++i) free(d->entries[i].name);
    free(d->entries);
    free(d->path);
    free(d);
}

static void sc_dir_unref(ScDir *d)
{
    if (!d) return;
    if (--d->refs == 0) sc_dir_free(d);
}

static void sc_fd_release(ScFd *f)
{
    if (f->kind == FD_HOST && f->hostfd >= 0) {
#ifdef _WIN32
        _close(f->hostfd);
#else
        close(f->hostfd);
#endif
    } else if (f->kind == FD_SOCKET && f->sock) {
        if (--f->sock->refs == 0) {
#ifdef _WIN32
            closesocket(f->sock->native);
#else
            close(f->sock->native);
#endif
            free(f->sock);
        }
    } else if (f->kind == FD_DIR) {
        sc_dir_unref(f->dir);
    }
    f->kind = FD_FREE;
    f->hostfd = -1;
    f->flags = 0;
    f->fdflags = 0;
    f->dir = NULL;
    f->sock = NULL;
}

static void linux_io_close(LinuxIO *s)
{
    int i;
    for (i = 0; i < SC_MAX_FDS; ++i) {
        if (s->fd[i].kind != FD_FREE) sc_fd_release(&s->fd[i]);
    }
#ifdef _WIN32
    if (s->sockets_initialized) WSACleanup();
#endif
}

/* Linux errno values are part of the guest ABI, including on Windows. */
static int linux_errno(int e)
{
    if (e == EPERM) return LX_EPERM;
    if (e == ENOENT) return LX_ENOENT;
    if (e == EINTR) return LX_EINTR;
    if (e == EIO) return LX_EIO;
    if (e == EBADF) return LX_EBADF;
    if (e == ENOMEM) return LX_ENOMEM;
    if (e == EACCES) return LX_EACCES;
    if (e == EEXIST) return LX_EEXIST;
    if (e == ENOTDIR) return LX_ENOTDIR;
    if (e == EISDIR) return LX_EISDIR;
    if (e == EINVAL) return LX_EINVAL;
    if (e == EMFILE) return LX_EMFILE;
    if (e == ENOSPC) return LX_ENOSPC;
    if (e == EPIPE) return LX_EPIPE;
    if (e == EAGAIN) return LX_EAGAIN;
    if (e == ERANGE) return LX_ERANGE;
#ifdef ENAMETOOLONG
    if (e == ENAMETOOLONG) return LX_ENAMETOOLONG;
#endif
#ifdef ENOTTY
    if (e == ENOTTY) return LX_ENOTTY;
#endif
#ifdef ESPIPE
    if (e == ESPIPE) return LX_ESPIPE;
#endif
#ifdef ENOTEMPTY
    if (e == ENOTEMPTY) return LX_ENOTEMPTY;
#endif
#ifdef ELOOP
    if (e == ELOOP) return LX_ELOOP;
#endif
#ifdef EOVERFLOW
    if (e == EOVERFLOW) return LX_EOVERFLOW;
#endif
#ifdef ENOTSUP
    if (e == ENOTSUP) return LX_ENOTSUP;
#endif
#ifdef ENOSYS
    if (e == ENOSYS) return LX_ENOSYS;
#endif
    return LX_EIO;
}

static int32_t sc_err(void)
{
    return -(int32_t)linux_errno(errno);
}

static int sc_hex_digit(unsigned char c)
{
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static int sc_hex_bytes(const unsigned char *p, unsigned char *out, size_t n)
{
    for (size_t i = 0; i < n; ++i) {
        int a = sc_hex_digit(p[2 * i]), b = sc_hex_digit(p[2 * i + 1]);
        if (a < 0 || b < 0) return -1;
        out[i] = (unsigned char)(a * 16 + b);
    }
    return 0;
}

static uint32_t sc_u32(const unsigned char *p, int *ok)
{
    unsigned char b[4];
    if (sc_hex_bytes(p, b, 4) != 0) { *ok = 0; return 0; }
    return (uint32_t)b[0] | ((uint32_t)b[1] << 8) |
           ((uint32_t)b[2] << 16) | ((uint32_t)b[3] << 24);
}

static void sc_put_u32le(unsigned char *p, uint32_t v)
{
    p[0] = (unsigned char)(v & 255u);
    p[1] = (unsigned char)((v >> 8) & 255u);
    p[2] = (unsigned char)((v >> 16) & 255u);
    p[3] = (unsigned char)((v >> 24) & 255u);
}

static void sc_put_u64le(unsigned char *p, uint64_t v)
{
    sc_put_u32le(p, (uint32_t)(v & 0xffffffffu));
    sc_put_u32le(p + 4, (uint32_t)(v >> 32));
}

static int sc_ob_write(OutBuf *ob, const unsigned char *data, size_t n)
{
    while (n) {
        size_t room = IO_BUF_SIZE - ob->len;
        size_t take = n < room ? n : room;
        if (!take) {
            if (ob_flush(ob) != 0) return -1;
            continue;
        }
        memcpy(ob->buf + ob->len, data, take);
        ob->len += take;
        ob->total += take;
        data += take;
        n -= take;
    }
    return 0;
}

/* ------------------------------------------------------------------------- */
/* Platform helpers: UTF-8 <-> UTF-16, paths, errno, time, randomness         */
/* ------------------------------------------------------------------------- */

#ifdef _WIN32
static wchar_t *sc_widen(const char *path)
{
    int n = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, NULL, 0);
    wchar_t *w;
    if (!n) { errno = EINVAL; return NULL; }
    w = (wchar_t *)malloc((size_t)n * sizeof(*w));
    if (!w) { errno = ENOMEM; return NULL; }
    if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, w, n)) {
        free(w);
        errno = EINVAL;
        return NULL;
    }
    return w;
}

static char *sc_narrow_dup(const wchar_t *w)
{
    int n = WideCharToMultiByte(CP_UTF8, 0, w, -1, NULL, 0, NULL, NULL);
    char *s;
    if (n <= 0) { errno = EINVAL; return NULL; }
    s = (char *)malloc((size_t)n);
    if (!s) { errno = ENOMEM; return NULL; }
    if (!WideCharToMultiByte(CP_UTF8, 0, w, -1, s, n, NULL, NULL)) {
        free(s);
        errno = EINVAL;
        return NULL;
    }
    return s;
}

static int sc_win_fail(DWORD e)
{
    switch (e) {
    case ERROR_FILE_NOT_FOUND:
    case ERROR_PATH_NOT_FOUND:
    case ERROR_INVALID_NAME:
        errno = ENOENT;
        break;
    case ERROR_ACCESS_DENIED:
    case ERROR_PRIVILEGE_NOT_HELD:
    case ERROR_WRITE_PROTECT:
        errno = EACCES;
        break;
    case ERROR_ALREADY_EXISTS:
    case ERROR_FILE_EXISTS:
        errno = EEXIST;
        break;
    case ERROR_DIRECTORY:
        errno = ENOTDIR;
        break;
    case ERROR_DIR_NOT_EMPTY:
        errno = ENOTEMPTY;
        break;
    case ERROR_SHARING_VIOLATION:
        errno = EBUSY;
        break;
    case ERROR_DISK_FULL:
    case ERROR_HANDLE_DISK_FULL:
        errno = ENOSPC;
        break;
    case ERROR_INVALID_PARAMETER:
        errno = EINVAL;
        break;
    default:
        errno = EIO;
        break;
    }
    return -1;
}
#endif

static char *sc_abs_path(const char *path)
{
#ifdef _WIN32
    wchar_t *w = sc_widen(path);
    wchar_t *buf;
    char *res;
    DWORD need;
    if (!w) return NULL;
    need = GetFullPathNameW(w, 0, NULL, NULL);
    if (need == 0) {
        sc_win_fail(GetLastError());
        free(w);
        return NULL;
    }
    buf = (wchar_t *)malloc((size_t)need * sizeof(wchar_t));
    if (!buf) { free(w); errno = ENOMEM; return NULL; }
    if (GetFullPathNameW(w, need, buf, NULL) == 0) {
        sc_win_fail(GetLastError());
        free(w);
        free(buf);
        return NULL;
    }
    res = sc_narrow_dup(buf);
    free(w);
    free(buf);
    return res;
#else
    char *r = realpath(path, NULL);
    if (r) return r;
    return NULL;
#endif
}

/* 1 = exists (with *isdir set), 0 = does not exist, -1 = error (errno set). */
static int sc_path_kind(const char *path, int *isdir)
{
#ifdef _WIN32
    wchar_t *w = sc_widen(path);
    DWORD a;
    if (!w) return -1;
    a = GetFileAttributesW(w);
    free(w);
    if (a == INVALID_FILE_ATTRIBUTES) {
        DWORD e = GetLastError();
        if (e == ERROR_FILE_NOT_FOUND || e == ERROR_PATH_NOT_FOUND) {
            *isdir = 0;
            return 0;
        }
        sc_win_fail(e);
        return -1;
    }
    *isdir = (a & FILE_ATTRIBUTE_DIRECTORY) ? 1 : 0;
    return 1;
#else
    struct stat st;
    if (stat(path, &st) == 0) {
        *isdir = S_ISDIR(st.st_mode) ? 1 : 0;
        return 1;
    }
    if (errno == ENOENT || errno == ENOTDIR) {
        *isdir = 0;
        return 0;
    }
    return -1;
#endif
}

static ScDir *sc_dir_new(const char *path)
{
    ScDir *d;
    char *abs;
    if (!path || !*path) { errno = ENOENT; return NULL; }
    d = (ScDir *)calloc(1, sizeof(*d));
    if (!d) { errno = ENOMEM; return NULL; }
    abs = sc_abs_path(path);
    if (!abs) { free(d); return NULL; }
    d->path = abs;
    d->refs = 1;
    return d;
}

static int sc_dir_add(ScDir *d, const char *name, unsigned char type,
                      unsigned long long ino)
{
    size_t n = strlen(name);
    char *copy;
    if (d->count == d->cap) {
        size_t ncap = d->cap ? d->cap * 2 : 16;
        ScDirEntry *ne = (ScDirEntry *)realloc(d->entries, ncap * sizeof(*ne));
        if (!ne) { errno = ENOMEM; return -1; }
        d->entries = ne;
        d->cap = ncap;
    }
    copy = (char *)malloc(n + 1);
    if (!copy) { errno = ENOMEM; return -1; }
    memcpy(copy, name, n + 1);
    d->entries[d->count].ino = ino;
    d->entries[d->count].type = type;
    d->entries[d->count].name = copy;
    d->count++;
    return 0;
}

#define SC_DT_UNKNOWN 0
#define SC_DT_FIFO 1
#define SC_DT_CHR 2
#define SC_DT_DIR 4
#define SC_DT_BLK 6
#define SC_DT_REG 8
#define SC_DT_LNK 10
#define SC_DT_SOCK 12

static int sc_dir_load(ScDir *d)
{
    if (d->loaded) return 0;
    if (sc_dir_add(d, ".", SC_DT_DIR, 1) != 0) return -1;
    if (sc_dir_add(d, "..", SC_DT_DIR, 1) != 0) return -1;
#ifdef _WIN32
    {
        wchar_t *base = sc_widen(d->path);
        wchar_t *pat;
        size_t len;
        WIN32_FIND_DATAW fd;
        HANDLE h;
        int rc = 0;
        if (!base) return -1;
        len = wcslen(base);
        pat = (wchar_t *)malloc((len + 3) * sizeof(wchar_t));
        if (!pat) { free(base); errno = ENOMEM; return -1; }
        memcpy(pat, base, len * sizeof(wchar_t));
        pat[len] = L'\\';
        pat[len + 1] = L'*';
        pat[len + 2] = 0;
        free(base);
        h = FindFirstFileW(pat, &fd);
        free(pat);
        if (h == INVALID_HANDLE_VALUE) {
            DWORD e = GetLastError();
            if (e != ERROR_FILE_NOT_FOUND) { sc_win_fail(e); return -1; }
            d->loaded = 1;
            return 0;
        }
        do {
            char *name;
            unsigned char type;
            if (wcscmp(fd.cFileName, L".") == 0 ||
                wcscmp(fd.cFileName, L"..") == 0) continue;
            name = sc_narrow_dup(fd.cFileName);
            if (!name) { rc = -1; break; }
            if (fd.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) type = SC_DT_DIR;
            else if (fd.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) type = SC_DT_LNK;
            else type = SC_DT_REG;
            if (sc_dir_add(d, name, type, 1) != 0) {
                free(name);
                rc = -1;
                break;
            }
            free(name);
        } while (FindNextFileW(h, &fd));
        FindClose(h);
        if (rc != 0) return rc;
        d->loaded = 1;
        return 0;
    }
#else
    {
        DIR *dir = opendir(d->path);
        struct dirent *ent;
        if (!dir) return -1;
        while ((ent = readdir(dir)) != NULL) {
            unsigned char type = SC_DT_UNKNOWN;
            if (strcmp(ent->d_name, ".") == 0 || strcmp(ent->d_name, "..") == 0)
                continue;
#ifdef DT_DIR
            if (ent->d_type != DT_UNKNOWN) type = (unsigned char)ent->d_type;
#endif
            if (sc_dir_add(d, ent->d_name, type, (unsigned long long)ent->d_ino) != 0) {
                closedir(dir);
                return -1;
            }
        }
        closedir(dir);
        d->loaded = 1;
        return 0;
    }
#endif
}

static int sc_resolve_path(const LinuxIO *s, int dirfd, const char *path,
                           char *out, size_t outsz)
{
    size_t plen = strlen(path);
#ifdef _WIN32
    int absolute = (path[0] == '/' || path[0] == '\\' ||
                    (((path[0] >= 'A' && path[0] <= 'Z') ||
                      (path[0] >= 'a' && path[0] <= 'z')) && path[1] == ':'));
#else
    int absolute = path[0] == '/';
#endif
    if (absolute || dirfd == -100) { /* AT_FDCWD */
        if (plen >= outsz) return -LX_ENAMETOOLONG;
        memcpy(out, path, plen + 1);
        return 0;
    }
    if (dirfd < 0 || dirfd >= SC_MAX_FDS || s->fd[dirfd].kind == FD_FREE)
        return -LX_EBADF;
    if (s->fd[dirfd].kind != FD_DIR || !s->fd[dirfd].dir)
        return -LX_ENOTDIR;
    {
        const char *base = s->fd[dirfd].dir->path;
        size_t blen = strlen(base);
        if (blen + 1 + plen >= outsz) return -LX_ENAMETOOLONG;
        memcpy(out, base, blen);
        if (blen && out[blen - 1] != '/' && out[blen - 1] != '\\') out[blen++] = '/';
        memcpy(out + blen, path, plen + 1);
        return 0;
    }
}

static int sc_install(LinuxIO *s, int minfd, int kind, int hostfd, int flags,
                      ScDir *dir)
{
    int i;
    if (minfd < 0) minfd = 0;
    for (i = minfd; i < SC_MAX_FDS; ++i) {
        if (s->fd[i].kind == FD_FREE) {
            s->fd[i].kind = kind;
            s->fd[i].hostfd = hostfd;
            s->fd[i].flags = flags;
            s->fd[i].fdflags = 0;
            s->fd[i].dir = dir;
            s->fd[i].sock = NULL;
            return i;
        }
    }
    return -1;
}

static ScFd *sc_lookup(LinuxIO *s, int fd)
{
    if (fd < 0 || fd >= SC_MAX_FDS || s->fd[fd].kind == FD_FREE) return NULL;
    return &s->fd[fd];
}

#include "linux_sockets.h"

/* ------------------------------------------------------------------------- */
/* stat64 (asm-generic 32-bit layout, 104 bytes)                             */
/* ------------------------------------------------------------------------- */

static void sc_fill_stat64(unsigned char *out, uint64_t dev, uint64_t ino,
                           uint32_t mode, uint32_t nlink, uint32_t uid,
                           uint32_t gid, uint64_t rdev, int64_t size,
                           int32_t blksize, int64_t blocks,
                           int64_t atime, uint32_t ansec,
                           int64_t mtime, uint32_t mnsec,
                           int64_t ctime, uint32_t cnsec)
{
    memset(out, 0, 104);
    sc_put_u64le(out + 0, dev);
    sc_put_u64le(out + 8, ino);
    sc_put_u32le(out + 16, mode);
    sc_put_u32le(out + 20, nlink);
    sc_put_u32le(out + 24, uid);
    sc_put_u32le(out + 28, gid);
    sc_put_u64le(out + 32, rdev);
    sc_put_u64le(out + 40, 0);
    sc_put_u64le(out + 48, (uint64_t)size);
    sc_put_u32le(out + 56, (uint32_t)blksize);
    sc_put_u32le(out + 60, 0);
    sc_put_u64le(out + 64, (uint64_t)blocks);
    sc_put_u32le(out + 72, (uint32_t)(int32_t)atime);
    sc_put_u32le(out + 76, ansec);
    sc_put_u32le(out + 80, (uint32_t)(int32_t)mtime);
    sc_put_u32le(out + 84, mnsec);
    sc_put_u32le(out + 88, (uint32_t)(int32_t)ctime);
    sc_put_u32le(out + 92, cnsec);
    sc_put_u32le(out + 96, 0);
    sc_put_u32le(out + 100, 0);
}

static int32_t sc_stat_path(const char *path, int follow, unsigned char *out)
{
#ifdef _WIN32
    struct _stat64 st;
    wchar_t *w = sc_widen(path);
    int rc;
    (void)follow;
    if (!w) return sc_err();
    rc = _wstat64(w, &st);
    free(w);
    if (rc != 0) return sc_err();
    if (st.st_size < 0) return -LX_EOVERFLOW;
    sc_fill_stat64(out, (uint64_t)st.st_dev, (uint64_t)st.st_ino,
                   (uint32_t)st.st_mode, (uint32_t)(st.st_nlink ? st.st_nlink : 1),
                   0, 0, (uint64_t)st.st_rdev, (int64_t)st.st_size, 4096,
                   ((int64_t)st.st_size + 511) / 512, (int64_t)st.st_atime, 0,
                   (int64_t)st.st_mtime, 0, (int64_t)st.st_ctime, 0);
    return 0;
#else
    struct stat st;
    int rc = follow ? stat(path, &st) : lstat(path, &st);
    if (rc != 0) return sc_err();
    sc_fill_stat64(out, (uint64_t)st.st_dev, (uint64_t)st.st_ino,
                   (uint32_t)st.st_mode, (uint32_t)st.st_nlink,
                   (uint32_t)st.st_uid, (uint32_t)st.st_gid, (uint64_t)st.st_rdev,
                   (int64_t)st.st_size, (int32_t)st.st_blksize,
                   (int64_t)st.st_blocks, (int64_t)st.st_atim.tv_sec,
                   (uint32_t)st.st_atim.tv_nsec, (int64_t)st.st_mtim.tv_sec,
                   (uint32_t)st.st_mtim.tv_nsec, (int64_t)st.st_ctim.tv_sec,
                   (uint32_t)st.st_ctim.tv_nsec);
    return 0;
#endif
}

static int32_t sc_stat_fd(LinuxIO *s, int fd, unsigned char *out)
{
    ScFd *f = sc_lookup(s, fd);
    if (!f) return -LX_EBADF;
    if (f->kind == FD_DIR && f->dir) return sc_stat_path(f->dir->path, 1, out);
    if (f->kind == FD_SOCKET) {
        sc_fill_stat64(out, 0, 0, 0140000u | 0777u, 1, 0, 0, 0, 0, 4096, 0,
                       0, 0, 0, 0, 0, 0);
        return 0;
    }
#ifdef _WIN32
    {
        struct _stat64 st;
        int hfd = f->kind == FD_HOST ? f->hostfd : f->hostfd;
        if (_fstat64(hfd, &st) != 0) return sc_err();
        sc_fill_stat64(out, (uint64_t)st.st_dev, (uint64_t)st.st_ino,
                       (uint32_t)st.st_mode, (uint32_t)(st.st_nlink ? st.st_nlink : 1),
                       0, 0, (uint64_t)st.st_rdev, (int64_t)st.st_size, 4096,
                       ((int64_t)st.st_size + 511) / 512, (int64_t)st.st_atime, 0,
                       (int64_t)st.st_mtime, 0, (int64_t)st.st_ctime, 0);
        return 0;
    }
#else
    {
        struct stat st;
        int hfd = f->hostfd;
        if (fstat(hfd, &st) != 0) return sc_err();
        sc_fill_stat64(out, (uint64_t)st.st_dev, (uint64_t)st.st_ino,
                       (uint32_t)st.st_mode, (uint32_t)st.st_nlink,
                       (uint32_t)st.st_uid, (uint32_t)st.st_gid,
                       (uint64_t)st.st_rdev, (int64_t)st.st_size,
                       (int32_t)st.st_blksize, (int64_t)st.st_blocks,
                       (int64_t)st.st_atim.tv_sec, (uint32_t)st.st_atim.tv_nsec,
                       (int64_t)st.st_mtim.tv_sec, (uint32_t)st.st_mtim.tv_nsec,
                       (int64_t)st.st_ctim.tv_sec, (uint32_t)st.st_ctim.tv_nsec);
        return 0;
    }
#endif
}

/* ------------------------------------------------------------------------- */
/* open / read / write / directories                                         */
/* ------------------------------------------------------------------------- */

static int sc_open_host(const char *path, uint32_t flags, uint32_t mode)
{
    const uint32_t allowed = 3u | 64u | 128u | 256u | 512u | 1024u | 2048u |
                             32768u | 65536u | 131072u | 524288u;
    int f;
    if ((flags & ~allowed) || (flags & 3u) == 3u) { errno = EINVAL; return -1; }
    switch (flags & 3u) {
    case 1: f = O_WRONLY; break;
    case 2: f = O_RDWR; break;
    default: f = O_RDONLY; break;
    }
    if (flags & 64u) f |= O_CREAT;
    if (flags & 128u) f |= O_EXCL;
    if (flags & 512u) f |= O_TRUNC;
    if (flags & 1024u) f |= O_APPEND;
#ifdef _WIN32
    f |= _O_BINARY | _O_NOINHERIT;
    {
        wchar_t *wide = sc_widen(path);
        int fd, saved;
        if (!wide) return -1;
        fd = _wopen(wide, f, _S_IREAD | ((mode & 0222u) ? _S_IWRITE : 0));
        saved = errno;
        free(wide);
        errno = saved;
        return fd;
    }
#else
#ifdef O_NOCTTY
    if (flags & 256u) f |= O_NOCTTY;
#endif
#ifdef O_NOFOLLOW
    if (flags & 131072u) f |= O_NOFOLLOW;
#endif
#ifdef O_CLOEXEC
    if (flags & 524288u) f |= O_CLOEXEC;
#endif
#ifdef O_DIRECTORY
    if (flags & 65536u) f |= O_DIRECTORY;
#endif
    return open(path, f, (mode_t)(mode & 0777u));
#endif
}

static int sc_do_openat(LinuxIO *s, int dirfd, const char *path, uint32_t flags,
                        uint32_t mode)
{
    char resolved[SC_MAX_IO];
    int r, isdir = 0, exists, slot, hfd;
    ScDir *d;
    const uint32_t allowed = 3u | 64u | 128u | 256u | 512u | 1024u | 2048u |
                             32768u | 65536u | 131072u | 524288u;
    if ((flags & ~allowed) || (flags & 3u) == 3u) return -LX_EINVAL;
    if (!path[0]) return -LX_ENOENT;
    r = sc_resolve_path(s, dirfd, path, resolved, sizeof(resolved));
    if (r < 0) return r;
    exists = sc_path_kind(resolved, &isdir);
    if (exists < 0) return sc_err();
    if (exists && isdir) {
        if ((flags & 3u) != 0 || (flags & 64u) || (flags & 512u))
            return -LX_EISDIR;
        d = sc_dir_new(resolved);
        if (!d) return sc_err();
        slot = sc_install(s, 0, FD_DIR, -1, (int)flags, d);
        if (slot < 0) { sc_dir_unref(d); return -LX_EMFILE; }
        s->fd[slot].fdflags = (flags & 524288u) ? 1 : 0;
        return slot;
    }
    if (flags & 65536u) { /* O_DIRECTORY on a non-directory */
        return exists ? -LX_ENOTDIR : -LX_ENOENT;
    }
    hfd = sc_open_host(resolved, flags, mode);
    if (hfd < 0) return sc_err();
    slot = sc_install(s, 0, FD_HOST, hfd, (int)flags, NULL);
    if (slot < 0) {
#ifdef _WIN32
        _close(hfd);
#else
        close(hfd);
#endif
        return -LX_EMFILE;
    }
    s->fd[slot].fdflags = (flags & 524288u) ? 1 : 0;
    return slot;
}

static int32_t sc_do_read(LinuxIO *s, OutBuf *ob, FILE *in, int fd, size_t count,
                          unsigned char *data, size_t *got, int at_offset,
                          int64_t offset)
{
    ScFd *f = sc_lookup(s, fd);
    int64_t n;
    (void)offset;
    if (!f) return -LX_EBADF;
    if (count > SC_MAX_DATA) count = SC_MAX_DATA;
    if (f->kind == FD_DIR) return -LX_EISDIR;
    if (f->kind == FD_SOCKET) {
        int32_t result;
        if (at_offset) return -LX_ESPIPE;
        result = sc_sock_rw(f->sock, data, count, 0);
        if (result >= 0) *got = (size_t)result;
        return result;
    }
    if (f->kind == FD_HOST) {
        if (at_offset) {
#ifdef _WIN32
            __int64 saved = _lseeki64(f->hostfd, 0, SEEK_CUR);
            if (saved < 0) return sc_err();
            if (_lseeki64(f->hostfd, offset, SEEK_SET) < 0) return sc_err();
            n = _read(f->hostfd, data, (unsigned)count);
            _lseeki64(f->hostfd, saved, SEEK_SET);
#else
            n = pread(f->hostfd, data, count, (off_t)offset);
#endif
        } else {
#ifdef _WIN32
            n = _read(f->hostfd, data, (unsigned)count);
#else
            n = read(f->hostfd, data, count);
#endif
        }
    } else if (f->kind == FD_STDIN) {
        if (at_offset) return -LX_ESPIPE;
        if (ob_flush(ob) != 0) return -LX_EIO;
#ifdef _WIN32
        n = _read(_fileno(in), data, (unsigned)count);
#else
        n = read(fileno(in), data, count);
#endif
    } else {
        return -LX_EBADF;
    }
    if (n < 0) return sc_err();
    *got = (size_t)n;
    return (int32_t)n;
}

static int32_t sc_do_write(LinuxIO *s, OutBuf *ob, int fd, const unsigned char *data,
                           size_t count, int at_offset, int64_t offset)
{
    ScFd *f = sc_lookup(s, fd);
    int64_t n;
    if (!f) return -LX_EBADF;
    if (count > SC_MAX_DATA) count = SC_MAX_DATA;
    if (f->kind == FD_DIR) return -LX_EBADF;
    if (f->kind == FD_SOCKET) {
        if (at_offset) return -LX_ESPIPE;
        return sc_sock_rw(f->sock, (unsigned char *)data, count, 1);
    }
    if (f->kind == FD_STDOUT) {
        if (at_offset) return -LX_ESPIPE;
        if (sc_ob_write(ob, data, count) != 0) return -LX_EIO;
        return (int32_t)count;
    }
    if (f->kind == FD_STDERR) {
        if (at_offset) return -LX_ESPIPE;
        if (ob_flush(ob) != 0) return -LX_EIO;
        n = (int64_t)fwrite(data, 1, count, stderr);
        if (n < 0 || (size_t)n != count || fflush(stderr) != 0) return -LX_EIO;
        return (int32_t)n;
    }
    if (f->kind == FD_STDIN) return -LX_EBADF;
    if (f->kind != FD_HOST) return -LX_EBADF;
    if (at_offset) {
#ifdef _WIN32
        __int64 saved = _lseeki64(f->hostfd, 0, SEEK_CUR);
        if (saved < 0) return sc_err();
        if (_lseeki64(f->hostfd, offset, SEEK_SET) < 0) return sc_err();
        n = _write(f->hostfd, data, (unsigned)count);
        _lseeki64(f->hostfd, saved, SEEK_SET);
#else
        n = pwrite(f->hostfd, data, count, (off_t)offset);
#endif
    } else {
        if (f->flags & 1024) { /* O_APPEND: make sure the host position is at end */
#ifdef _WIN32
            _lseeki64(f->hostfd, 0, SEEK_END);
#else
            lseek(f->hostfd, 0, SEEK_END);
#endif
        }
#ifdef _WIN32
        n = _write(f->hostfd, data, (unsigned)count);
#else
        n = write(f->hostfd, data, count);
#endif
    }
    if (n < 0) return sc_err();
    return (int32_t)n;
}

static int sc_dup_to_slot(LinuxIO *s, const ScFd *src, int slot, int cloexec)
{
    int newfd = -1, kind = src->kind, flags = src->flags;
    ScDir *dir = src->dir;
    if (src->kind == FD_HOST) {
#ifdef _WIN32
        newfd = _dup(src->hostfd);
#else
        newfd = dup(src->hostfd);
#endif
        if (newfd < 0) return -linux_errno(errno);
    } else if (src->kind == FD_DIR) {
        dir->refs++;
    } else if (src->kind == FD_SOCKET) {
        src->sock->refs++;
    }
    if (s->fd[slot].kind != FD_FREE) sc_fd_release(&s->fd[slot]);
    s->fd[slot].kind = kind;
    s->fd[slot].hostfd = kind == FD_HOST ? newfd : src->hostfd;
    s->fd[slot].flags = flags;
    s->fd[slot].fdflags = cloexec ? 1 : 0;
    s->fd[slot].dir = kind == FD_DIR ? dir : NULL;
    s->fd[slot].sock = kind == FD_SOCKET ? src->sock : NULL;
    return slot;
}

static int32_t sc_do_dup(LinuxIO *s, int oldfd, int minfd, int cloexec)
{
    ScFd *src = sc_lookup(s, oldfd);
    int slot, newfd;
    if (!src) return -LX_EBADF;
    for (slot = minfd; slot < SC_MAX_FDS; ++slot)
        if (s->fd[slot].kind == FD_FREE) break;
    if (slot >= SC_MAX_FDS) return -LX_EMFILE;
    newfd = sc_dup_to_slot(s, src, slot, cloexec);
    if (newfd < 0) return newfd;
    return slot;
}

static int32_t sc_do_dup3(LinuxIO *s, int oldfd, int newfd, uint32_t flags)
{
    ScFd *src;
    ScFd copy;
    if (flags & ~524288u) return -LX_EINVAL;
    if (oldfd == newfd) return -LX_EINVAL;
    if (newfd < 0 || newfd >= SC_MAX_FDS) return -LX_EBADF;
    src = sc_lookup(s, oldfd);
    if (!src) return -LX_EBADF;
    /* dup3 closes newfd first; copy the source entry because it may be the
       same object being released. */
    copy = *src;
    if (copy.kind == FD_DIR) copy.dir->refs++;
    if (copy.kind == FD_SOCKET) copy.sock->refs++;
    if (src->kind == FD_HOST) {
#ifdef _WIN32
        int h = _dup(src->hostfd);
#else
        int h = dup(src->hostfd);
#endif
        if (h < 0) {
            if (copy.kind == FD_DIR) sc_dir_unref(copy.dir);
            return sc_err();
        }
        copy.hostfd = h;
    }
    if (s->fd[newfd].kind != FD_FREE) sc_fd_release(&s->fd[newfd]);
    s->fd[newfd] = copy;
    s->fd[newfd].fdflags = (flags & 524288u) ? 1 : 0;
    return newfd;
}

static int32_t sc_do_getdents(LinuxIO *s, int fd, unsigned char *out, size_t count,
                              size_t *outlen)
{
    ScFd *f = sc_lookup(s, fd);
    size_t used = 0;
    if (!f) return -LX_EBADF;
    if (f->kind != FD_DIR || !f->dir) return -LX_ENOTDIR;
    if (count == 0) return -LX_EINVAL;
    if (count > SC_MAX_DATA) count = SC_MAX_DATA;
    if (sc_dir_load(f->dir) != 0) return sc_err();
    while (f->dir->pos < f->dir->count) {
        ScDirEntry *e = &f->dir->entries[f->dir->pos];
        size_t nlen = strlen(e->name);
        size_t reclen = (19 + nlen + 1 + 7) & ~(size_t)7;
        unsigned char *p;
        if (reclen > count - used) break;
        p = out + used;
        memset(p, 0, reclen);
        sc_put_u64le(p + 0, e->ino ? e->ino : (uint64_t)(f->dir->pos + 1));
        sc_put_u64le(p + 8, (uint64_t)(f->dir->pos + 1));
        p[16] = (unsigned char)(reclen & 255u);
        p[17] = (unsigned char)((reclen >> 8) & 255u);
        p[18] = e->type;
        memcpy(p + 19, e->name, nlen + 1);
        used += reclen;
        f->dir->pos++;
    }
    if (used == 0 && f->dir->pos < f->dir->count) return -LX_EINVAL;
    *outlen = used;
    return (int32_t)used;
}

static int32_t sc_do_llseek(LinuxIO *s, int fd, uint32_t hi, uint32_t lo,
                            int whence, unsigned char *out)
{
    ScFd *f = sc_lookup(s, fd);
    int64_t off, res;
    if (!f) return -LX_EBADF;
    if (f->kind != FD_HOST) return -LX_ESPIPE;
    off = (int64_t)(((uint64_t)hi << 32) | lo);
#ifdef _WIN32
    res = _lseeki64(f->hostfd, off, whence);
#else
    res = (int64_t)lseek(f->hostfd, (off_t)off, whence);
#endif
    if (res < 0) return sc_err();
    sc_put_u64le(out, (uint64_t)res);
    return 0;
}

static int32_t sc_do_fcntl(LinuxIO *s, int fd, int cmd, long arg)
{
    ScFd *f = sc_lookup(s, fd);
    if (!f) return -LX_EBADF;
    switch (cmd) {
    case 0: /* F_DUPFD */
    case 1030: /* F_DUPFD_CLOEXEC */
        if (arg < 0) return -LX_EINVAL;
        if (arg >= SC_MAX_FDS) return -LX_EINVAL;
        return sc_do_dup(s, fd, (int)arg, cmd == 1030);
    case 1: /* F_GETFD */
        return f->fdflags;
    case 2: /* F_SETFD */
        f->fdflags = (int)(arg & 1);
        return 0;
    case 3: /* F_GETFL */
        return f->kind == FD_SOCKET ? f->sock->flags : f->flags;
    case 4: /* F_SETFL */
        if (f->kind == FD_SOCKET) {
            int32_t err = sc_sock_nonblock(f->sock->native, (arg & 2048) != 0);
            if (err < 0) return err;
            f->sock->flags = (f->sock->flags & ~(1024 | 2048)) | (int)(arg & (1024 | 2048));
        }
        f->flags = (f->flags & ~(1024 | 2048)) | (int)(arg & (1024 | 2048));
        return 0;
    default:
        return -LX_EINVAL;
    }
}

static int32_t sc_do_pipe2(LinuxIO *s, uint32_t flags, unsigned char *out)
{
    int fds[2];
    int r1, r2;
    if (flags & ~(524288u | 2048u)) return -LX_EINVAL;
#ifdef _WIN32
    if (_pipe(fds, 4096, _O_BINARY | _O_NOINHERIT) != 0) return sc_err();
#else
    if (pipe(fds) != 0) return sc_err();
#endif
    r1 = sc_install(s, 0, FD_HOST, fds[0], 0, NULL);
    if (r1 < 0) {
#ifdef _WIN32
        _close(fds[0]); _close(fds[1]);
#else
        close(fds[0]); close(fds[1]);
#endif
        return -LX_EMFILE;
    }
    r2 = sc_install(s, 0, FD_HOST, fds[1], 1 | (flags & 2048u), NULL);
    if (r2 < 0) {
        sc_fd_release(&s->fd[r1]);
#ifdef _WIN32
        _close(fds[1]);
#else
        close(fds[1]);
#endif
        return -LX_EMFILE;
    }
    if (flags & 524288u) {
        s->fd[r1].fdflags = 1;
        s->fd[r2].fdflags = 1;
    }
    sc_put_u32le(out, (uint32_t)r1);
    sc_put_u32le(out + 4, (uint32_t)r2);
    return 0;
}

#ifdef _WIN32
static wchar_t *sc_fd_path_w(int fd)
{
    HANDLE h = (HANDLE)_get_osfhandle(fd);
    DWORD need, n;
    wchar_t *buf;
    if (h == INVALID_HANDLE_VALUE) { errno = EBADF; return NULL; }
    need = GetFinalPathNameByHandleW(h, NULL, 0, 0);
    if (!need) { sc_win_fail(GetLastError()); return NULL; }
    buf = (wchar_t *)malloc((size_t)need * sizeof(wchar_t));
    if (!buf) { errno = ENOMEM; return NULL; }
    n = GetFinalPathNameByHandleW(h, buf, need, 0);
    if (!n) { sc_win_fail(GetLastError()); free(buf); return NULL; }
    if (wcsncmp(buf, L"\\\\?\\", 4) == 0)
        memmove(buf, buf + 4, (wcslen(buf + 4) + 1) * sizeof(wchar_t));
    return buf;
}
#endif

static int32_t sc_do_chmod(LinuxIO *s, int dirfd, const char *path, uint32_t mode,
                           int byfd, int flags)
{
    char resolved[SC_MAX_IO];
    int r;
    if (byfd) {
        ScFd *f = sc_lookup(s, dirfd);
        if (!f) return -LX_EBADF;
        if (f->kind == FD_DIR && f->dir) {
            if (flags) return -LX_EINVAL;
            mode &= 07777u;
#ifdef _WIN32
            {
                wchar_t *w = sc_widen(f->dir->path);
                int rc;
                if (!w) return sc_err();
                rc = _wchmod(w, (mode & 0222u) ? _S_IWRITE | _S_IREAD : _S_IREAD);
                free(w);
                if (rc != 0) return sc_err();
                return 0;
            }
#else
            if (chmod(f->dir->path, (mode_t)mode) != 0) return sc_err();
            return 0;
#endif
        }
        if (f->kind != FD_HOST || flags) return -LX_EINVAL;
        mode &= 07777u;
#ifdef _WIN32
        {
            wchar_t *w = sc_fd_path_w(f->hostfd);
            int rc;
            if (!w) return sc_err();
            rc = _wchmod(w, (mode & 0222u) ? _S_IWRITE | _S_IREAD : _S_IREAD);
            free(w);
            if (rc != 0) return sc_err();
            return 0;
        }
#else
        if (fchmod(f->hostfd, (mode_t)mode) != 0) return sc_err();
        return 0;
#endif
    }
    if (flags & ~1u) return -LX_EINVAL; /* only AT_SYMLINK_NOFOLLOW supported */
    if (!path[0]) return -LX_ENOENT;
    r = sc_resolve_path(s, dirfd, path, resolved, sizeof(resolved));
    if (r < 0) return r;
    mode &= 07777u;
#ifdef _WIN32
    {
        wchar_t *w = sc_widen(resolved);
        int rc;
        if (!w) return sc_err();
        rc = _wchmod(w, (mode & 0222u) ? _S_IWRITE | _S_IREAD : _S_IREAD);
        free(w);
        if (rc != 0) return sc_err();
        return 0;
    }
#else
    if (flags & 1u) {
        if (fchmodat(AT_FDCWD, resolved, (mode_t)mode, AT_SYMLINK_NOFOLLOW) != 0)
            return sc_err();
    } else {
        if (chmod(resolved, (mode_t)mode) != 0) return sc_err();
    }
    return 0;
#endif
}

/* ------------------------------------------------------------------------- */
/* Time / randomness                                                         */
/* ------------------------------------------------------------------------- */

static void sc_now_realtime(int64_t *sec, long *nsec)
{
#ifdef _WIN32
    FILETIME ft;
    ULARGE_INTEGER u;
    uint64_t ticks;
    GetSystemTimeAsFileTime(&ft);
    u.LowPart = ft.dwLowDateTime;
    u.HighPart = ft.dwHighDateTime;
    ticks = u.QuadPart - 116444736000000000ULL;
    *sec = (int64_t)(ticks / 10000000ULL);
    *nsec = (long)((ticks % 10000000ULL) * 100ULL);
#else
    struct timespec ts;
    if (clock_gettime(CLOCK_REALTIME, &ts) != 0) { *sec = (int64_t)time(NULL); *nsec = 0; }
    else { *sec = (int64_t)ts.tv_sec; *nsec = ts.tv_nsec; }
#endif
}

static void sc_now_monotonic(int64_t *sec, long *nsec)
{
#ifdef _WIN32
    ULONGLONG ms = GetTickCount64();
    *sec = (int64_t)(ms / 1000ULL);
    *nsec = (long)((ms % 1000ULL) * 1000000ULL);
#else
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) { *sec = 0; *nsec = 0; }
    else { *sec = (int64_t)ts.tv_sec; *nsec = ts.tv_nsec; }
#endif
}

static uint64_t sc_xorshift_state;

static void sc_random_fill(unsigned char *buf, size_t n)
{
    size_t i;
#ifdef _WIN32
    typedef BOOLEAN(WINAPI *ScRtlGenRandomFn)(PVOID, ULONG);
    static ScRtlGenRandomFn fn;
    static int tried;
    if (!tried) {
        HMODULE mod = LoadLibraryA("advapi32.dll");
        tried = 1;
        if (mod) *(void **)(&fn) = (void *)GetProcAddress(mod, "SystemFunction036");
    }
    if (fn && fn(buf, (ULONG)n)) return;
#else
    {
        int fd = open("/dev/urandom", O_RDONLY);
        if (fd >= 0) {
            size_t got = 0;
            while (got < n) {
                ssize_t r = read(fd, buf + got, n - got);
                if (r <= 0) break;
                got += (size_t)r;
            }
            close(fd);
            if (got == n) return;
        }
    }
#endif
    if (!sc_xorshift_state) {
        int64_t s; long ns;
        sc_now_realtime(&s, &ns);
        sc_xorshift_state = (uint64_t)s ^ ((uint64_t)ns << 21) ^
                            ((uint64_t)(unsigned)sc_getpid_compat() << 7) ^ 0x9e3779b97f4a7c15ULL;
        if (!sc_xorshift_state) sc_xorshift_state = 1;
    }
    for (i = 0; i < n; ++i) {
        uint64_t x = sc_xorshift_state;
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        sc_xorshift_state = x;
        buf[i] = (unsigned char)(x >> 24);
    }
}

/* ------------------------------------------------------------------------- */
/* Request helpers and dispatcher                                            */
/* ------------------------------------------------------------------------- */

static int sc_req_in(const ScReq *r, int idx, const unsigned char **p, size_t *n)
{
    static const unsigned char empty[1] = {0};
    if (idx < r->n_in) {
        *p = r->in[idx];
        *n = r->in_len[idx];
        return 0;
    }
    if (idx == 0 && r->n_in == 0) {
        *p = empty;
        *n = 0;
        return 0;
    }
    return -1;
}

static int sc_req_path(const ScReq *r, int idx, const char **path)
{
    const unsigned char *p;
    size_t n;
    if (sc_req_in(r, idx, &p, &n) != 0) return -LX_EINVAL;
    if (memchr(p, 0, n)) return -LX_EINVAL;
    *path = (const char *)p;
    return 0;
}

static int sc_req_mem(const ScReq *r, int idx, const unsigned char **p, size_t *n)
{
    if (sc_req_in(r, idx, p, n) != 0) return -LX_EINVAL;
    if (*n > SC_MAX_DATA) return -LX_EINVAL;
    return 0;
}

/* Compatibility wrappers for process identity calls. */
static int sc_getpid_compat(void)
{
#ifdef _WIN32
    return _getpid();
#else
    return (int)getpid();
#endif
}

static int sc_getppid_compat(void)
{
#ifdef _WIN32
    return 0;
#else
    return (int)getppid();
#endif
}

static int sc_getuid_compat(void)
{
#ifdef _WIN32
    return 0;
#else
    return (int)getuid();
#endif
}

static int sc_geteuid_compat(void)
{
#ifdef _WIN32
    return 0;
#else
    return (int)geteuid();
#endif
}

static int sc_getgid_compat(void)
{
#ifdef _WIN32
    return 0;
#else
    return (int)getgid();
#endif
}

static int sc_getegid_compat(void)
{
#ifdef _WIN32
    return 0;
#else
    return (int)getegid();
#endif
}

static int32_t sc_dispatch(LinuxIO *s, OutBuf *ob, FILE *in, const ScReq *r,
                           unsigned char *out, size_t *outlen, int *has_out)
{
    int32_t res;
    *has_out = 0;
    *outlen = 0;

    if ((r->nr >= 198 && r->nr <= 212) || r->nr == 242)
        return sc_sock_dispatch(s, r, out, outlen, has_out);

    switch (r->nr) {
    case 56: { /* openat */
        const char *path;
        int v = sc_req_path(r, 0, &path);
        if (v < 0) return v;
        if (memchr(path, 0, r->n_in ? r->in_len[0] : 0)) return -LX_EINVAL;
        return sc_do_openat(s, (int32_t)r->a0, path, r->a2, r->a3);
    }
    case 57: { /* close */
        int fd = (int32_t)r->a0;
        ScFd *f = sc_lookup(s, fd);
        if (!f) return -LX_EBADF;
        sc_fd_release(f);
        return 0;
    }
    case 63: { /* read */
        size_t got = 0;
        res = sc_do_read(s, ob, in, (int32_t)r->a0, r->a2, out, &got, 0, 0);
        if (res >= 0) { *has_out = 1; *outlen = got; }
        return res;
    }
    case 64: { /* write */
        const unsigned char *p;
        size_t n;
        int v = sc_req_mem(r, 0, &p, &n);
        if (v < 0) return v;
        if (r->legacy && n != r->a2) return -LX_EINVAL;
        return sc_do_write(s, ob, (int32_t)r->a0, p, n, 0, 0);
    }
    case 62: { /* llseek */
        res = sc_do_llseek(s, (int32_t)r->a0, r->a1, r->a2, (int)r->a4, out);
        if (res == 0) { *has_out = 1; *outlen = 8; }
        return res;
    }
    case 67: { /* pread64(fd, buf, count, loff_t pos) */
        int64_t off = (int64_t)(((uint64_t)r->a4 << 32) | r->a3);
        size_t got = 0;
        res = sc_do_read(s, ob, in, (int32_t)r->a0, r->a2, out, &got, 1, off);
        if (res >= 0) { *has_out = 1; *outlen = got; }
        return res;
    }
    case 68: { /* pwrite64(fd, buf, count, loff_t pos) */
        const unsigned char *p;
        size_t n;
        int64_t off = (int64_t)(((uint64_t)r->a4 << 32) | r->a3);
        int v = sc_req_mem(r, 0, &p, &n);
        if (v < 0) return v;
        return sc_do_write(s, ob, (int32_t)r->a0, p, n, 1, off);
    }
    case 80: /* fstat */
        res = sc_stat_fd(s, (int32_t)r->a0, out);
        if (res == 0) { *has_out = 1; *outlen = 104; }
        return res;
    case 79: { /* newfstatat */
        const char *path;
        char resolved[SC_MAX_IO];
        int v = sc_req_path(r, 0, &path);
        if (v < 0) return v;
        if (!path[0] && (r->a3 & 0x1000u)) { /* AT_EMPTY_PATH */
            res = sc_stat_fd(s, (int32_t)r->a0, out);
        } else {
            if (!path[0]) return -LX_ENOENT;
            v = sc_resolve_path(s, (int32_t)r->a0, path, resolved, sizeof(resolved));
            if (v < 0) return v;
            res = sc_stat_path(resolved, !(r->a3 & 0x100u), out);
        }
        if (res == 0) { *has_out = 1; *outlen = 104; }
        return res;
    }
    case 17: { /* getcwd */
        char *cwd = NULL;
        size_t len;
        uint32_t sz = r->a1;
        if (sz == 0) return -LX_EINVAL;
        if (sz > SC_MAX_DATA) sz = SC_MAX_DATA;
#ifdef _WIN32
        {
            wchar_t *wbuf = (wchar_t *)malloc((size_t)sz * sizeof(wchar_t));
            DWORD n;
            if (!wbuf) return -LX_ENOMEM;
            n = GetCurrentDirectoryW((DWORD)sz, wbuf);
            if (n == 0) {
                DWORD e = GetLastError();
                free(wbuf);
                if (e == ERROR_INSUFFICIENT_BUFFER || n >= sz) return -LX_ERANGE;
                sc_win_fail(e);
                return sc_err();
            }
            if (n >= sz) { free(wbuf); return -LX_ERANGE; }
            cwd = sc_narrow_dup(wbuf);
            free(wbuf);
            if (!cwd) return sc_err();
            len = strlen(cwd);
            if (len + 1 > sz) { free(cwd); return -LX_ERANGE; }
            memcpy(out, cwd, len + 1);
            free(cwd);
            *has_out = 1; *outlen = len + 1;
            return (int32_t)(len + 1);
        }
#else
        {
            char *buf = (char *)malloc(sz + 1);
            if (!buf) return -LX_ENOMEM;
            if (!getcwd(buf, sz + 1)) {
                int e = errno;
                free(buf);
                if (e == ERANGE) return -LX_ERANGE;
                errno = e;
                return sc_err();
            }
            len = strlen(buf);
            if (len + 1 > sz) { free(buf); return -LX_ERANGE; }
            memcpy(out, buf, len + 1);
            free(buf);
            *has_out = 1; *outlen = len + 1;
            return (int32_t)(len + 1);
        }
#endif
    }
    case 49: { /* chdir */
        const char *path;
        char resolved[SC_MAX_IO];
        int v = sc_req_path(r, 0, &path);
        if (v < 0) return v;
        v = sc_resolve_path(s, -100, path, resolved, sizeof(resolved));
        if (v < 0) return v;
#ifdef _WIN32
        {
            wchar_t *w = sc_widen(resolved);
            int rc;
            if (!w) return sc_err();
            rc = _wchdir(w);
            free(w);
            if (rc != 0) return sc_err();
            return 0;
        }
#else
        if (chdir(resolved) != 0) return sc_err();
        return 0;
#endif
    }
    case 50: { /* fchdir */
        ScFd *f = sc_lookup(s, (int32_t)r->a0);
        if (!f) return -LX_EBADF;
        if (f->kind != FD_DIR || !f->dir) return -LX_ENOTDIR;
#ifdef _WIN32
        {
            wchar_t *w = sc_widen(f->dir->path);
            int rc;
            if (!w) return sc_err();
            rc = _wchdir(w);
            free(w);
            if (rc != 0) return sc_err();
            return 0;
        }
#else
        if (chdir(f->dir->path) != 0) return sc_err();
        return 0;
#endif
    }
    case 34: { /* mkdirat */
        const char *path;
        char resolved[SC_MAX_IO];
        int v = sc_req_path(r, 0, &path);
        if (v < 0) return v;
        if (!path[0]) return -LX_ENOENT;
        v = sc_resolve_path(s, (int32_t)r->a0, path, resolved, sizeof(resolved));
        if (v < 0) return v;
#ifdef _WIN32
        {
            wchar_t *w = sc_widen(resolved);
            int rc;
            if (!w) return sc_err();
            rc = _wmkdir(w);
            free(w);
            if (rc != 0) return sc_err();
            return 0;
        }
#else
        if (mkdir(resolved, (mode_t)(r->a2 & 0777u)) != 0) return sc_err();
        return 0;
#endif
    }
    case 35: { /* unlinkat */
        const char *path;
        char resolved[SC_MAX_IO];
        int v = sc_req_path(r, 0, &path);
        if (v < 0) return v;
        if (r->a2 & ~0x200u) return -LX_EINVAL;
        if (!path[0]) return -LX_ENOENT;
        v = sc_resolve_path(s, (int32_t)r->a0, path, resolved, sizeof(resolved));
        if (v < 0) return v;
#ifdef _WIN32
        {
            wchar_t *w = sc_widen(resolved);
            int rc;
            if (!w) return sc_err();
            if (r->a2 & 0x200u) rc = RemoveDirectoryW(w);
            else rc = DeleteFileW(w);
            if (rc == 0) {
                DWORD e = GetLastError();
                if (!(r->a2 & 0x200u) && e == ERROR_ACCESS_DENIED) {
                    int isdir = 0;
                    if (sc_path_kind(resolved, &isdir) > 0 && isdir) {
                        free(w);
                        return -LX_EISDIR;
                    }
                }
                sc_win_fail(e);
                free(w);
                return sc_err();
            }
            free(w);
            return 0;
        }
#else
        if (((r->a2 & 0x200u) ? rmdir(resolved) : unlink(resolved)) != 0)
            return sc_err();
        return 0;
#endif
    }
    case 38: /* renameat */
    case 276: { /* renameat2 */
        const char *oldp, *newp;
        char oldr[SC_MAX_IO], newr[SC_MAX_IO];
        int v = sc_req_path(r, 0, &oldp);
        int v2;
        if (v < 0) return v;
        v = sc_req_path(r, 1, &newp);
        if (v < 0) return v;
        if (r->nr == 276 && r->a4 != 0) {
            if (r->a4 & ~1u) return -LX_EINVAL; /* only RENAME_NOREPLACE */
        }
        if (!oldp[0] || !newp[0]) return -LX_ENOENT;
        v = sc_resolve_path(s, (int32_t)r->a0, oldp, oldr, sizeof(oldr));
        if (v < 0) return v;
        v2 = sc_resolve_path(s, (int32_t)r->a2, newp, newr, sizeof(newr));
        if (v2 < 0) return v2;
#ifdef _WIN32
        {
            wchar_t *wo = sc_widen(oldr);
            wchar_t *wn;
            BOOL rc;
            if (!wo) return sc_err();
            wn = sc_widen(newr);
            if (!wn) { free(wo); return sc_err(); }
            if (r->nr == 276 && (r->a4 & 1u)) {
                int isdir = 0;
                if (sc_path_kind(newr, &isdir) > 0) {
                    free(wo); free(wn);
                    return -LX_EEXIST;
                }
            }
            rc = MoveFileExW(wo, wn, (r->nr == 276 && (r->a4 & 1u))
                                       ? MOVEFILE_COPY_ALLOWED
                                       : MOVEFILE_REPLACE_EXISTING);
            if (!rc) sc_win_fail(GetLastError());
            free(wo); free(wn);
            return rc ? 0 : sc_err();
        }
#else
        if (r->nr == 276 && (r->a4 & 1u)) {
            struct stat st;
            if (lstat(newr, &st) == 0) return -LX_EEXIST;
        }
        if (rename(oldr, newr) != 0) return sc_err();
        return 0;
#endif
    }
    case 36: { /* symlinkat(target, newdirfd, linkpath) */
        const char *target, *linkp;
        char resolved[SC_MAX_IO];
        int v = sc_req_path(r, 0, &target);
        if (v < 0) return v;
        v = sc_req_path(r, 1, &linkp);
        if (v < 0) return v;
        if (!linkp[0]) return -LX_ENOENT;
        v = sc_resolve_path(s, (int32_t)r->a1, linkp, resolved, sizeof(resolved));
        if (v < 0) return v;
#ifdef _WIN32
        {
            wchar_t *wt = sc_widen(target);
            wchar_t *wl;
            BOOL rc;
            if (!wt) return sc_err();
            wl = sc_widen(resolved);
            if (!wl) { free(wt); return sc_err(); }
            rc = CreateSymbolicLinkW(wl, wt, SYMBOLIC_LINK_FLAG_ALLOW_UNPRIVILEGED_CREATE);
            if (!rc) rc = CreateSymbolicLinkW(wl, wt, 0);
            if (!rc) sc_win_fail(GetLastError());
            free(wt); free(wl);
            return rc ? 0 : sc_err();
        }
#else
        if (symlink(target, resolved) != 0) return sc_err();
        return 0;
#endif
    }
    case 37: { /* linkat(olddirfd, oldpath, newdirfd, newpath, flags) */
        const char *oldp, *newp;
        char oldr[SC_MAX_IO], newr[SC_MAX_IO];
        int v;
        if (r->a4 & ~0x400u) return -LX_EINVAL;
        v = sc_req_path(r, 0, &oldp);
        if (v < 0) return v;
        v = sc_req_path(r, 1, &newp);
        if (v < 0) return v;
        if (!oldp[0] || !newp[0]) return -LX_ENOENT;
        v = sc_resolve_path(s, (int32_t)r->a0, oldp, oldr, sizeof(oldr));
        if (v < 0) return v;
        v = sc_resolve_path(s, (int32_t)r->a2, newp, newr, sizeof(newr));
        if (v < 0) return v;
#ifdef _WIN32
        {
            wchar_t *wo = sc_widen(oldr);
            wchar_t *wn;
            BOOL rc;
            if (!wo) return sc_err();
            wn = sc_widen(newr);
            if (!wn) { free(wo); return sc_err(); }
            rc = CreateHardLinkW(wn, wo, NULL);
            if (!rc) sc_win_fail(GetLastError());
            free(wo); free(wn);
            return rc ? 0 : sc_err();
        }
#else
        {
            int flags = (r->a4 & 0x400u) ? AT_SYMLINK_FOLLOW : 0;
            if (linkat(AT_FDCWD, oldr, AT_FDCWD, newr, flags) != 0) return sc_err();
            return 0;
        }
#endif
    }
    case 78: { /* readlinkat(dirfd, path, buf, bufsiz) */
        const char *path;
        char resolved[SC_MAX_IO];
#ifndef _WIN32
        char tmp[SC_MAX_DATA + 1];
        ssize_t n;
#endif
        int v = sc_req_path(r, 0, &path);
        size_t cap = r->a3 > SC_MAX_DATA ? SC_MAX_DATA : r->a3;
        if (v < 0) return v;
        if (cap == 0) return -LX_EINVAL;
        if (!path[0]) return -LX_ENOENT;
        v = sc_resolve_path(s, (int32_t)r->a0, path, resolved, sizeof(resolved));
        if (v < 0) return v;
#ifdef _WIN32
        {
            wchar_t *w = sc_widen(resolved);
            HANDLE h;
            if (!w) return sc_err();
            h = CreateFileW(w, 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                            NULL, OPEN_EXISTING,
                            FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS, NULL);
            free(w);
            if (h == INVALID_HANDLE_VALUE) { sc_win_fail(GetLastError()); return sc_err(); }
            {
                unsigned char buf[2048];
                DWORD got = 0;
                if (!DeviceIoControl(h, SC_FSCTL_GET_REPARSE_POINT, NULL, 0, buf,
                                     (DWORD)sizeof(buf), &got, NULL)) {
                    DWORD e = GetLastError();
                    CloseHandle(h);
                    if (e == ERROR_NOT_A_REPARSE_POINT) return -LX_EINVAL;
                    sc_win_fail(e);
                    return sc_err();
                }
                CloseHandle(h);
                if (got >= 20) {
                    DWORD tag = (DWORD)buf[0] | ((DWORD)buf[1] << 8) |
                                ((DWORD)buf[2] << 16) | ((DWORD)buf[3] << 24);
                    if (tag == 0xA000000C) {
                        unsigned short suboff = (unsigned short)(buf[8] | (buf[9] << 8));
                        unsigned short sublen = (unsigned short)(buf[10] | (buf[11] << 8));
                        unsigned short printoff = (unsigned short)(buf[12] | (buf[13] << 8));
                        unsigned short printlen = (unsigned short)(buf[14] | (buf[15] << 8));
                        unsigned short off = printlen >= 2 ? printoff : suboff;
                        unsigned short len = printlen >= 2 ? printlen : sublen;
                        if ((size_t)20 + off + len <= got && len >= 2) {
                            wchar_t wtmp[512];
                            size_t wchars = len / 2;
                            char *u;
                            size_t nout;
                            if (wchars >= 512) wchars = 511;
                            memcpy(wtmp, buf + 20 + off, wchars * 2);
                            wtmp[wchars] = 0;
                            if (printlen < 2 && wmemcmp(wtmp, L"\\??\\", 4) == 0)
                                memmove(wtmp, wtmp + 4, (wchars - 4 + 1) * sizeof(wchar_t));
                            u = sc_narrow_dup(wtmp);
                            if (!u) return sc_err();
                            nout = strlen(u);
                            if (nout > cap) nout = cap;
                            memcpy(out, u, nout);
                            free(u);
                            *has_out = 1; *outlen = nout;
                            return (int32_t)nout;
                        }
                    }
                }
                return -LX_EINVAL;
            }
        }
#else
        n = readlink(resolved, tmp, sizeof(tmp) - 1);
        if (n < 0) return sc_err();
        tmp[n] = 0;
        if ((size_t)n > cap) n = (ssize_t)cap;
        memcpy(out, tmp, (size_t)n);
        *has_out = 1; *outlen = (size_t)n;
        return (int32_t)n;
#endif
    }
    case 23: /* dup */
        return sc_do_dup(s, (int32_t)r->a0, 0, 0);
    case 24: /* dup3 */
        return sc_do_dup3(s, (int32_t)r->a0, (int32_t)r->a1, r->a2);
    case 25: /* fcntl */
        return sc_do_fcntl(s, (int32_t)r->a0, (int)r->a1, (long)(int32_t)r->a2);
    case 59: { /* pipe2 */
        res = sc_do_pipe2(s, r->a1, out);
        if (res == 0) { *has_out = 1; *outlen = 8; }
        return res;
    }
    case 61: { /* getdents64 */
        size_t got = 0;
        res = sc_do_getdents(s, (int32_t)r->a0, out, r->a2, &got);
        if (res >= 0) { *has_out = 1; *outlen = got; }
        return res;
    }
    case 81: /* sync */
        return 0;
    case 82: /* fsync */
    case 83: { /* fdatasync */
        ScFd *f = sc_lookup(s, (int32_t)r->a0);
        if (!f) return -LX_EBADF;
        if (f->kind == FD_DIR) return 0;
        if (f->kind != FD_HOST) return -LX_EINVAL;
#ifdef _WIN32
        if (_commit(f->hostfd) != 0) return sc_err();
#else
        if ((r->nr == 82 ? fsync(f->hostfd) : fdatasync(f->hostfd)) != 0)
            return sc_err();
#endif
        return 0;
    }
    case 45: { /* truncate64(path, loff_t length) */
        const char *path;
        char resolved[SC_MAX_IO];
        int64_t len = (int64_t)(((uint64_t)r->a2 << 32) | r->a1);
        int v = sc_req_path(r, 0, &path);
        if (v < 0) return v;
        if (!path[0]) return -LX_ENOENT;
        v = sc_resolve_path(s, -100, path, resolved, sizeof(resolved));
        if (v < 0) return v;
#ifdef _WIN32
        {
            wchar_t *w = sc_widen(resolved);
            int fd;
            if (!w) return sc_err();
            fd = _wopen(w, _O_RDWR | _O_BINARY, _S_IREAD | _S_IWRITE);
            free(w);
            if (fd < 0) return sc_err();
            if (_chsize_s(fd, len) != 0) {
                int e = errno;
                _close(fd);
                errno = e;
                return sc_err();
            }
            _close(fd);
            return 0;
        }
#else
        if (truncate(resolved, (off_t)len) != 0) return sc_err();
        return 0;
#endif
    }
    case 46: { /* ftruncate64(fd, loff_t length) */
        ScFd *f = sc_lookup(s, (int32_t)r->a0);
        int64_t len = (int64_t)(((uint64_t)r->a2 << 32) | r->a1);
        if (!f) return -LX_EBADF;
        if (f->kind != FD_HOST) return -LX_EINVAL;
#ifdef _WIN32
        if (_chsize_s(f->hostfd, len) != 0) return sc_err();
#else
        if (ftruncate(f->hostfd, (off_t)len) != 0) return sc_err();
#endif
        return 0;
    }
    case 52: /* fchmod */
        return sc_do_chmod(s, (int32_t)r->a0, NULL, r->a1, 1, 0);
    case 53: /* fchmodat */
    case 452: { /* fchmodat2 */
        const char *path;
        uint32_t flags = r->nr == 452 ? r->a3 : 0;
        int v = sc_req_path(r, 0, &path);
        if (v < 0) return v;
        return sc_do_chmod(s, (int32_t)r->a0, path, r->a2, 0, (int)flags);
    }
    case 55: { /* fchown */
        ScFd *f = sc_lookup(s, (int32_t)r->a0);
        if (!f) return -LX_EBADF;
        if (r->a1 == 0xffffffffu && r->a2 == 0xffffffffu) return 0;
#ifdef _WIN32
        return -LX_ENOSYS;
#else
        if (f->kind == FD_DIR && f->dir) {
            if (chown(f->dir->path, (uid_t)r->a1, (gid_t)r->a2) != 0) return sc_err();
            return 0;
        }
        if (f->kind != FD_HOST) return -LX_EINVAL;
        if (fchown(f->hostfd, (uid_t)r->a1, (gid_t)r->a2) != 0) return sc_err();
        return 0;
#endif
    }
    case 54: { /* fchownat */
        const char *path;
        char resolved[SC_MAX_IO];
        int v = sc_req_path(r, 0, &path);
        if (v < 0) return v;
        if (r->a4 & ~(0x100u | 0x1000u)) return -LX_EINVAL;
        if (r->a2 == 0xffffffffu && r->a3 == 0xffffffffu &&
            (!path[0] || (r->a4 & 0x1000u))) return 0;
        if (!path[0]) return -LX_ENOENT;
        v = sc_resolve_path(s, (int32_t)r->a0, path, resolved, sizeof(resolved));
        if (v < 0) return v;
        if (r->a2 == 0xffffffffu && r->a3 == 0xffffffffu) return 0;
#ifdef _WIN32
        return -LX_ENOSYS;
#else
        if (fchownat(AT_FDCWD, resolved, (uid_t)r->a2, (gid_t)r->a3,
                     (r->a4 & 0x100u) ? AT_SYMLINK_NOFOLLOW : 0) != 0)
            return sc_err();
        return 0;
#endif
    }
    case 29: { /* ioctl: only descriptor validation; no ioctl is supported */
        ScFd *f = sc_lookup(s, (int32_t)r->a0);
        if (!f) return -LX_EBADF;
        return -LX_ENOTTY;
    }
    case 166: { /* umask */
        unsigned int old = s->umask_val;
        s->umask_val = r->a0 & 0777u;
        return (int32_t)old;
    }
    case 48: /* faccessat */
    case 439: { /* faccessat2 */
        const char *path;
        char resolved[SC_MAX_IO];
        uint32_t flags = r->nr == 439 ? r->a3 : 0;
        int v = sc_req_path(r, 0, &path);
        if (v < 0) return v;
        if (flags & ~(0x1000u | 0x200u | 0x100u)) return -LX_EINVAL;
        if (!path[0]) {
            if (!(flags & 0x1000u)) return -LX_ENOENT;
        } else {
            v = sc_resolve_path(s, (int32_t)r->a0, path, resolved, sizeof(resolved));
            if (v < 0) return v;
        }
        if (!path[0] || (flags & 0x1000u)) {
            /* operating on dirfd itself; only checks fd validity */
            if (!sc_lookup(s, (int32_t)r->a0)) return -LX_EBADF;
            if (!(flags & 0x1000u)) return -LX_ENOENT;
            return 0;
        }
#ifdef _WIN32
        {
            int isdir = 0;
            int ex = sc_path_kind(resolved, &isdir);
            if (ex < 0) return sc_err();
            if (ex == 0) return -LX_ENOENT;
            if (r->a2 & 2u) { /* W_OK */
                wchar_t *w = sc_widen(resolved);
                DWORD a;
                if (!w) return sc_err();
                a = GetFileAttributesW(w);
                free(w);
                if (a != INVALID_FILE_ATTRIBUTES && (a & FILE_ATTRIBUTE_READONLY))
                    return -LX_EACCES;
            }
            return 0;
        }
#else
        if (access(resolved, (int)(r->a2 & 7u)) != 0) return sc_err();
        return 0;
#endif
    }
    case 101: { /* nanosleep(req, rem) */
        const unsigned char *p;
        size_t n;
        int64_t sec;
        long nsec;
        int v = sc_req_mem(r, 0, &p, &n);
        if (v < 0) return v;
        if (n != 8) return -LX_EINVAL;
        sec = (int32_t)((uint32_t)p[0] | ((uint32_t)p[1] << 8) |
                        ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24));
        nsec = (long)(int32_t)((uint32_t)p[4] | ((uint32_t)p[5] << 8) |
                               ((uint32_t)p[6] << 16) | ((uint32_t)p[7] << 24));
        if (sec < 0 || nsec < 0 || nsec >= 1000000000L) return -LX_EINVAL;
#ifdef _WIN32
        {
            unsigned long long ms = (unsigned long long)sec * 1000ULL +
                                    (unsigned long long)(nsec + 999999) / 1000000ULL;
            if (ms > 0) {
                while (ms > 0x7fffffffu) { Sleep(0x7fffffffu); ms -= 0x7fffffffu; }
                Sleep((DWORD)ms);
            }
        }
#else
        {
            struct timespec req, rem;
            req.tv_sec = (time_t)sec;
            req.tv_nsec = nsec;
            while (nanosleep(&req, &rem) != 0 && errno == EINTR) req = rem;
        }
#endif
        return 0;
    }
    case 113: /* clock_gettime */
    case 114: { /* clock_getres */
        int64_t sec;
        long nsec;
        uint32_t clk = r->a0;
        if (clk == 0 || clk == 5 || clk == 8) sc_now_realtime(&sec, &nsec);
        else if (clk == 1 || clk == 4 || clk == 6 || clk == 7 || clk == 9)
            sc_now_monotonic(&sec, &nsec);
        else return -LX_EINVAL;
        if (r->nr == 114) { sec = 0; nsec = (clk == 6) ? 1000000L : 1L; }
        if (r->nr == 114 && r->a1 == 0) return 0; /* NULL res is allowed */
        sc_put_u32le(out + 0, (uint32_t)(int32_t)sec);
        sc_put_u32le(out + 4, (uint32_t)(int32_t)nsec);
        *has_out = 1; *outlen = 8;
        return 0;
    }
    case 169: { /* gettimeofday(tv, tz) */
        int64_t sec;
        long nsec;
        sc_now_realtime(&sec, &nsec);
        sc_put_u32le(out + 0, (uint32_t)(int32_t)sec);
        sc_put_u32le(out + 4, (uint32_t)(int32_t)(nsec / 1000));
        *has_out = 1; *outlen = 8;
        return 0;
    }
    case 160: { /* uname */
        memset(out, 0, 390);
        strcpy((char *)out + 0, "Linux");
        strcpy((char *)out + 65, "bfvmn");
        strcpy((char *)out + 130, "6.6.0-bfvmn");
        strcpy((char *)out + 195, "#1 bfvmn");
        strcpy((char *)out + 260, "riscv32");
        strcpy((char *)out + 325, "(none)");
        *has_out = 1; *outlen = 390;
        return 0;
    }
    case 278: { /* getrandom(buf, len, flags) */
        size_t n = r->a1 > SC_MAX_DATA ? SC_MAX_DATA : r->a1;
        if (r->a2 & ~7u) return -LX_EINVAL;
        if (n) sc_random_fill(out, n);
        *has_out = 1; *outlen = n;
        return (int32_t)n;
    }
    case 172: return (int32_t)sc_getpid_compat();
    case 173: return (int32_t)sc_getppid_compat();
    case 174: return (int32_t)sc_getuid_compat();
    case 175: return (int32_t)sc_geteuid_compat();
    case 176: return (int32_t)sc_getgid_compat();
    case 177: return (int32_t)sc_getegid_compat();
    case 178: return (int32_t)sc_getpid_compat();
    case 96: /* set_tid_address */
        return (int32_t)sc_getpid_compat();
    case 124: /* sched_yield */
#ifdef _WIN32
        SwitchToThread();
#else
        sched_yield();
#endif
        return 0;
    case 179: /* not implemented */
    default:
        return -LX_ENOSYS;
    }
}

static void sc_reply_hex_result(char *reply, int32_t value)
{
    static const char hex[] = "0123456789abcdef";
    uint32_t v = (uint32_t)value;
    int i;
    for (i = 7; i >= 0; --i) reply[7 - i] = hex[(v >> (4 * i)) & 15u];
}

/* BFSC1 reply: result followed by raw hex data bytes (only read). */
static void sc_reply1(LinuxIO *s, int32_t value, const unsigned char *data, size_t n)
{
    static const char hex[] = "0123456789abcdef";
    sc_reply_hex_result(s->reply, value);
    for (size_t i = 0; i < n; ++i) {
        s->reply[8 + 2 * i] = hex[data[i] >> 4];
        s->reply[9 + 2 * i] = hex[data[i] & 15];
    }
    s->reply_pos = 0;
    s->reply_len = 8 + 2 * n;
    if (s->trace) {
        fprintf(stderr, "[bf_run:syscall] < result=%ld wire=", (long)value);
        fwrite(s->reply, 1, s->reply_len, stderr);
        fputc('\n', stderr);
        fflush(stderr);
    }
}

/* BFSC2 reply: result [ ":" hex bytes ] when output is present. */
static void sc_reply2(LinuxIO *s, int32_t value, const unsigned char *data, size_t n)
{
    static const char hex[] = "0123456789abcdef";
    size_t len = 8;
    sc_reply_hex_result(s->reply, value);
    if (data != NULL) {
        s->reply[len++] = ':';
        for (size_t i = 0; i < n; ++i) {
            s->reply[len++] = hex[data[i] >> 4];
            s->reply[len++] = hex[data[i] & 15];
        }
    }
    s->reply_pos = 0;
    s->reply_len = len;
    if (s->trace) {
        fprintf(stderr, "[bf_run:syscall] < result=%ld wire=", (long)value);
        fwrite(s->reply, 1, s->reply_len, stderr);
        fputc('\n', stderr);
        fflush(stderr);
    }
}

static void sc_do_exit(LinuxIO *s, uint32_t status)
{
    s->exited = 1;
    s->exit_status = (int)(status & 255u);
    s->reply_len = s->reply_pos = 0;
    if (s->trace) {
        fprintf(stderr, "[bf_run:syscall] < exit status=%d (no reply)\n", s->exit_status);
        fflush(stderr);
    }
}

static void sc_execute(LinuxIO *s, OutBuf *ob, FILE *in)
{
    unsigned char data[SC_MAX_PAYLOAD + SC_MAX_IN + 1];
    unsigned char out[SC_MAX_REPLY + 1];
    ScReq req;
    size_t outlen = 0;
    int has_out = 0;
    int32_t result = -LX_EINVAL;
    int ok = 1;

    memset(&req, 0, sizeof(req));
    memset(data, 0, sizeof(data));

    if (s->overflow) goto reply;
    if (s->frame_len >= 64 && memcmp(s->frame, "\x1e" "BFSC2 ", 7) == 0) {
        /* ---- BFSC2 ---- */
        size_t rest_len, used = 0, pos = 0;
        int seg = 0;
        if (s->frame[63] != ':') goto reply2;
        req.nr = sc_u32(s->frame + 7, &ok);
        req.a0 = sc_u32(s->frame + 15, &ok);
        req.a1 = sc_u32(s->frame + 23, &ok);
        req.a2 = sc_u32(s->frame + 31, &ok);
        req.a3 = sc_u32(s->frame + 39, &ok);
        req.a4 = sc_u32(s->frame + 47, &ok);
        req.a5 = sc_u32(s->frame + 55, &ok);
        if (!ok) goto reply2;
        if (s->trace) {
            fprintf(stderr, "[bf_run:syscall]   %s nr=%lu a0=0x%08lx a1=0x%08lx "
                            "a2=0x%08lx a3=0x%08lx a4=0x%08lx a5=0x%08lx\n",
                    sc_name(req.nr), (unsigned long)req.nr, (unsigned long)req.a0,
                    (unsigned long)req.a1, (unsigned long)req.a2,
                    (unsigned long)req.a3, (unsigned long)req.a4,
                    (unsigned long)req.a5);
            fflush(stderr);
        }
        if ((req.nr == 93 || req.nr == 94) && s->frame_len != 64) {
            /* exit carries no payload */
            result = -LX_EINVAL;
            sc_reply2(s, result, NULL, 0);
            return;
        }
        rest_len = s->frame_len - 64;
        while (rest_len > 0) {
            size_t start = pos, slen;
            while (pos < rest_len && s->frame[64 + pos] != ':') pos++;
            slen = pos - start;
            if ((slen & 1) || slen / 2 > SC_MAX_DATA || seg >= SC_MAX_IN ||
                used + slen / 2 + 1 > sizeof(data)) {
                result = -LX_EINVAL;
                goto reply2;
            }
            if (sc_hex_bytes(s->frame + 64 + start, data + used, slen / 2) != 0) {
                result = -LX_EINVAL;
                goto reply2;
            }
            req.in[seg] = data + used;
            req.in_len[seg] = slen / 2;
            used += slen / 2;
            data[used++] = 0;
            seg++;
            if (pos >= rest_len) break;
            pos++; /* skip ':' */
            if (pos == rest_len) {
                /* A trailing ':' introduces one empty final segment. */
                if (seg >= SC_MAX_IN || used + 1 > sizeof(data)) {
                    result = -LX_EINVAL;
                    goto reply2;
                }
                req.in[seg] = data + used;
                req.in_len[seg] = 0;
                data[used++] = 0;
                seg++;
                break;
            }
        }
        req.n_in = seg;
        req.legacy = 0;
        if (req.nr == 93 || req.nr == 94) {
            if (seg != 0) {
                result = -LX_EINVAL;
                sc_reply2(s, result, NULL, 0);
                return;
            }
            sc_do_exit(s, req.a0);
            return;
        }
        result = sc_dispatch(s, ob, in, &req, out, &outlen, &has_out);
        sc_reply2(s, result, (has_out && result >= 0) ? out : NULL, outlen);
        return;
    }

    /* ---- BFSC1 (legacy) ---- */
    if (s->frame_len < 40 || memcmp(s->frame, "\x1e" "BFSC1 ", 7) != 0 ||
        s->frame[39] != ':')
        goto reply;
    {
        uint32_t nr = sc_u32(s->frame + 7, &ok);
        uint32_t a0 = sc_u32(s->frame + 15, &ok);
        uint32_t a2 = sc_u32(s->frame + 23, &ok);
        uint32_t a3 = sc_u32(s->frame + 31, &ok);
        size_t payload, plen;
        if (!ok || ((s->frame_len - 40) & 1)) goto reply;
        payload = s->frame_len - 40;
        plen = payload / 2;
        if (plen > SC_MAX_DATA) goto reply;
        if (sc_hex_bytes(s->frame + 40, data, plen) != 0) goto reply;
        data[plen] = 0;
        req.nr = nr;
        req.a0 = a0;
        req.a2 = a2;
        req.a3 = a3;
        req.legacy = 1;
        if (s->trace) {
            fprintf(stderr, "[bf_run:syscall]   %s nr=%lu a0=0x%08lx a2=0x%08lx "
                            "a3=0x%08lx payload_bytes=%llu\n", sc_name(nr),
                    (unsigned long)nr, (unsigned long)a0, (unsigned long)a2,
                    (unsigned long)a3, (unsigned long long)plen);
            fflush(stderr);
        }
        if (nr == 93 || nr == 94) {
            if (plen) { result = -LX_EINVAL; goto reply; }
            sc_do_exit(s, a0);
            return;
        }
        if (nr == 56) { /* openat */
            if (memchr(data, 0, plen)) goto reply;
            req.in[0] = data;
            req.in_len[0] = plen;
            req.n_in = 1;
        } else if (nr == 57 || nr == 172) {
            if (plen) goto reply;
        } else if (nr == 63) { /* read */
            if (plen || a2 > SC_MAX_DATA) goto reply;
        } else if (nr == 64) { /* write */
            if (plen != a2 || a2 > SC_MAX_DATA) goto reply;
            req.in[0] = data;
            req.in_len[0] = plen;
            req.n_in = 1;
        } else if (nr != 999) {
            /* unknown calls fall through to ENOSYS in the dispatcher */
        }
        result = sc_dispatch(s, ob, in, &req, out, &outlen, &has_out);
        sc_reply1(s, result,
                  (nr == 63 && result > 0) ? out : NULL,
                  (nr == 63 && result > 0) ? outlen : 0);
        return;
    }

reply:
    result = -LX_EINVAL;
    sc_reply_hex_result(s->reply, result);
    s->reply_pos = 0;
    s->reply_len = 8;
    if (s->trace) {
        fprintf(stderr, "[bf_run:syscall] < result=%ld wire=", (long)result);
        fwrite(s->reply, 1, s->reply_len, stderr);
        fputc('\n', stderr);
        fflush(stderr);
    }
    return;

reply2:
    sc_reply2(s, -LX_EINVAL, NULL, 0);
    return;
}

/* RS starts a frame; ordinary output is passed through unchanged. */
static int linux_io_out(LinuxIO *s, OutBuf *ob, FILE *in, unsigned char ch)
{
    if (!s->collecting) {
        if (ch != 30) return sc_ob_write(ob, &ch, 1);
        s->collecting = 1;
        s->frame_len = 0;
        s->overflow = 0;
    }
    if (s->frame_len < sizeof(s->frame)) s->frame[s->frame_len++] = ch;
    else s->overflow = 1;
    if (ch == '\n') {
        if (!s->overflow && s->frame_len) --s->frame_len; /* strip newline */
        if (s->trace) sc_trace_frame(s);
        sc_execute(s, ob, in);
        s->collecting = 0;
    }
    return 0;
}
#endif
