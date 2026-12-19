/* Optional BFSC1 transport for the Linux RV32 syscall subset.
 * Included after OutBuf, ob_flush and ib_getc in bf_run.c.
 */
#ifndef BF_LINUX_SYSCALLS_H
#define BF_LINUX_SYSCALLS_H

#ifdef _WIN32
#include <process.h>
#endif

#define SC_MAX_DATA 4096
#define SC_MAX_FDS 256
#define SC_FRAME_SIZE (41 + 2 * SC_MAX_DATA)

typedef struct {
    unsigned char frame[SC_FRAME_SIZE];
    char reply[8 + 2 * SC_MAX_DATA];
    size_t frame_len, reply_len, reply_pos;
    int collecting, overflow, trace;
    int fd[SC_MAX_FDS]; /* -1 closed, -2 standard stream, >= 0 host fd */
    int exited, exit_status;
} LinuxIO;

static void linux_io_init(LinuxIO *s, int trace)
{
    memset(s, 0, sizeof(*s));
    s->trace = trace;
    for (int i = 0; i < SC_MAX_FDS; ++i) s->fd[i] = i < 3 ? -2 : -1;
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
    case 56: return "openat";
    case 57: return "close";
    case 63: return "read";
    case 64: return "write";
    case 93: return "exit";
    case 94: return "exit_group";
    case 172: return "getpid";
    default: return "unknown";
    }
}

static void linux_io_close(LinuxIO *s)
{
    for (int i = 0; i < SC_MAX_FDS; ++i) {
        if (s->fd[i] >= 0) {
#ifdef _WIN32
            _close(s->fd[i]);
#else
            close(s->fd[i]);
#endif
        }
    }
}

/* Linux errno values are part of the guest ABI, including on Windows. */
static int linux_errno(int e)
{
    if (e == EPERM) return 1;
    if (e == ENOENT) return 2;
    if (e == EINTR) return 4;
    if (e == EIO) return 5;
    if (e == EBADF) return 9;
    if (e == EACCES) return 13;
    if (e == ENOMEM) return 12;
    if (e == EEXIST) return 17;
    if (e == ENOTDIR) return 20;
    if (e == EISDIR) return 21;
    if (e == EINVAL) return 22;
    if (e == EMFILE) return 24;
    if (e == ENOSPC) return 28;
    if (e == EPIPE) return 32;
#ifdef ENAMETOOLONG
    if (e == ENAMETOOLONG) return 36;
#endif
    return 5;
}

static int sc_hex_digit(unsigned char c)
{
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    return -1;
}

static int sc_hex_bytes(const unsigned char *p, unsigned char *out, size_t n)
{
    for (size_t i = 0; i < n; ++i) {
        int a = sc_hex_digit(p[2*i]), b = sc_hex_digit(p[2*i+1]);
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

/* Translate Linux asm-generic open flags to the host's flags. */
static int sc_open_file(const unsigned char *path, uint32_t flags, uint32_t mode)
{
    const uint32_t allowed = 3u | 64u | 128u | 256u | 512u | 1024u |
                             32768u | 524288u;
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
        int n = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS,
                                    (const char *)path, -1, NULL, 0);
        wchar_t *wide;
        int fd, saved;
        if (!n) { errno = EINVAL; return -1; }
        wide = (wchar_t *)malloc((size_t)n * sizeof(*wide));
        if (!wide) { errno = ENOMEM; return -1; }
        if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS,
                                 (const char *)path, -1, wide, n)) {
            free(wide); errno = EINVAL; return -1;
        }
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
#ifdef O_CLOEXEC
    if (flags & 524288u) f |= O_CLOEXEC;
#endif
    return open((const char *)path, f, (mode_t)(mode & 0777u));
#endif
}

static void sc_reply(LinuxIO *s, int32_t value, const unsigned char *data, size_t n)
{
    static const char hex[] = "0123456789abcdef";
    uint32_t v = (uint32_t)value;
    for (int i = 7; i >= 0; --i) s->reply[7-i] = hex[(v >> (4*i)) & 15u];
    for (size_t i = 0; i < n; ++i) {
        s->reply[8+2*i] = hex[data[i] >> 4];
        s->reply[9+2*i] = hex[data[i] & 15];
    }
    s->reply_pos = 0;
    s->reply_len = 8 + 2*n;
    if (s->trace) {
        fprintf(stderr, "[bf_run:syscall] < result=%ld wire=", (long)value);
        fwrite(s->reply, 1, s->reply_len, stderr);
        fputc('\n', stderr);
        fflush(stderr);
    }
}

static void sc_execute(LinuxIO *s, OutBuf *ob, FILE *in)
{
    unsigned char data[SC_MAX_DATA + 1];
    uint32_t nr, a0, a2, a3;
    size_t n = 0, payload;
    int ok = 1;
    int32_t result = -22; /* EINVAL */
    if (s->overflow || s->frame_len < 40 ||
        memcmp(s->frame, "\x1e" "BFSC1 ", 7) || s->frame[39] != ':') goto reply;
    nr = sc_u32(s->frame + 7, &ok);
    a0 = sc_u32(s->frame + 15, &ok);
    a2 = sc_u32(s->frame + 23, &ok);
    a3 = sc_u32(s->frame + 31, &ok);
    payload = s->frame_len - 40;
    if (!ok || (payload & 1) || payload / 2 > SC_MAX_DATA) goto reply;
    n = payload / 2;
    if (sc_hex_bytes(s->frame + 40, data, n)) { n = 0; goto reply; }
    data[n] = 0;
    if (s->trace) {
        fprintf(stderr, "[bf_run:syscall]   %s nr=%lu a0=0x%08lx a2=0x%08lx "
                        "a3=0x%08lx payload_bytes=%llu\n", sc_name(nr),
                (unsigned long)nr, (unsigned long)a0, (unsigned long)a2,
                (unsigned long)a3, (unsigned long long)n);
        fflush(stderr);
    }
    if (nr == 93 || nr == 94) {
        if (n) { n = 0; goto reply; }
        s->exited = 1;
        s->exit_status = (int)(a0 & 255u);
        s->reply_len = s->reply_pos = 0;
        if (s->trace) {
            fprintf(stderr, "[bf_run:syscall] < exit status=%d (no reply)\n", s->exit_status);
            fflush(stderr);
        }
        return;
    }
    if (nr == 56) {
        int slot = -1, fd;
        if ((int32_t)a0 != -100) { result = -9; goto reply; }
        if (memchr(data, 0, n)) goto reply;
        for (int i = 0; i < SC_MAX_FDS; ++i)
            if (s->fd[i] == -1) { slot = i; break; }
        if (slot < 0) { result = -24; goto reply; }
        fd = sc_open_file(data, a2, a3);
        if (fd < 0) result = -linux_errno(errno);
        else { s->fd[slot] = fd; result = slot; }
    } else if (nr == 57) {
        if (n) goto reply;
        if (a0 >= SC_MAX_FDS || s->fd[a0] == -1) result = -9;
        else {
            int fd = s->fd[a0];
            s->fd[a0] = -1;
            result = 0;
            if (fd >= 0) {
#ifdef _WIN32
                if (_close(fd) < 0) result = -linux_errno(errno);
#else
                if (close(fd) < 0) result = -linux_errno(errno);
#endif
            }
        }
    } else if (nr == 63 || nr == 64) {
        int fd;
        if (a2 > SC_MAX_DATA || (nr == 63 && n) || (nr == 64 && n != a2)) {
            n = 0; goto reply;
        }
        if (a0 >= SC_MAX_FDS || s->fd[a0] == -1) { result = -9; goto reply; }
        fd = s->fd[a0];
        if (nr == 63) {
            int64_t got;
            if (fd == -2 && a0 != 0) { result = -9; goto reply; }
            if (fd == -2) {
                if (ob_flush(ob)) { result = -5; goto reply; }
#ifdef _WIN32
                got = _read(_fileno(in), data, (unsigned)a2);
#else
                got = read(fileno(in), data, a2);
#endif
            } else {
#ifdef _WIN32
                got = _read(fd, data, (unsigned)a2);
#else
                got = read(fd, data, a2);
#endif
            }
            result = got < 0 ? -linux_errno(errno) : (int32_t)got;
            n = got > 0 ? (size_t)got : 0;
            sc_reply(s, result, data, n);
            return;
        } else {
            int64_t wrote;
            if (fd == -2 && a0 == 0) { result = -9; goto reply; }
            if (fd == -2 && a0 == 1) {
                wrote = sc_ob_write(ob, data, n) ? -1 : (int64_t)n;
                if (wrote < 0) { result = -5; goto reply; }
            } else if (fd == -2) {
                if (ob_flush(ob)) { result = -5; goto reply; }
                wrote = (int64_t)fwrite(data, 1, n, stderr);
                if ((size_t)wrote != n || fflush(stderr)) { result = -5; goto reply; }
            } else {
#ifdef _WIN32
                wrote = _write(fd, data, (unsigned)n);
#else
                wrote = write(fd, data, n);
#endif
                if (wrote < 0) { result = -linux_errno(errno); goto reply; }
            }
            result = (int32_t)wrote;
        }
    } else if (nr == 172) {
        if (n) goto reply;
#ifdef _WIN32
        result = (int32_t)_getpid();
#else
        result = (int32_t)getpid();
#endif
    } else {
        result = -38; /* ENOSYS */
    }
reply:
    sc_reply(s, result, NULL, 0);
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
