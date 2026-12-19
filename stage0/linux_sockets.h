/* Socket support for the Linux RV32 ABI. Included after the fd helpers. */
#ifndef BF_LINUX_SOCKETS_H
#define BF_LINUX_SOCKETS_H

#define LX_ENOTSOCK 88
#define LX_EDESTADDRREQ 89
#define LX_EMSGSIZE 90
#define LX_EPROTOTYPE 91
#define LX_ENOPROTOOPT 92
#define LX_EPROTONOSUPPORT 93
#define LX_ESOCKTNOSUPPORT 94
#define LX_EAFNOSUPPORT 97
#define LX_EADDRINUSE 98
#define LX_EADDRNOTAVAIL 99
#define LX_ENETDOWN 100
#define LX_ENETUNREACH 101
#define LX_ENETRESET 102
#define LX_ECONNABORTED 103
#define LX_ECONNRESET 104
#define LX_EISCONN 106
#define LX_ENOTCONN 107
#define LX_ETIMEDOUT 110
#define LX_ECONNREFUSED 111
#define LX_EHOSTUNREACH 113
#define LX_ENOBUFS 105
#define LX_EALREADY 114
#define LX_EINPROGRESS 115
#define SC_AF_UNIX 1
#define SC_AF_INET 2
#define SC_AF_INET6 10
#define SC_SOCK_NONBLOCK 2048u
#define SC_SOCK_CLOEXEC 524288u

#ifdef _WIN32
typedef int ScSockLen;
static void sc_sock_close(ScNativeSock fd) { closesocket(fd); }
static int sc_sock_error_code(int e)
{
    switch (e) {
    case WSAEINTR: return LX_EINTR;
    case WSAEOPNOTSUPP: return LX_ENOTSUP;
    case WSAESHUTDOWN: return LX_EPIPE;
    case WSAENOBUFS: return LX_ENOBUFS;
    case WSAENETRESET: return LX_ENETRESET;
    case WSAEACCES: return LX_EACCES;
    case WSAEBADF: return LX_EBADF;
    case WSAEFAULT: return LX_EFAULT;
    case WSAEINVAL: return LX_EINVAL;
    case WSAEMFILE: return LX_EMFILE;
    case WSAEWOULDBLOCK: return LX_EAGAIN;
    case WSAENOTSOCK: return LX_ENOTSOCK;
    case WSAEDESTADDRREQ: return LX_EDESTADDRREQ;
    case WSAEMSGSIZE: return LX_EMSGSIZE;
    case WSAEPROTOTYPE: return LX_EPROTOTYPE;
    case WSAENOPROTOOPT: return LX_ENOPROTOOPT;
    case WSAEPROTONOSUPPORT: return LX_EPROTONOSUPPORT;
    case WSAESOCKTNOSUPPORT: return LX_ESOCKTNOSUPPORT;
    case WSAEAFNOSUPPORT: return LX_EAFNOSUPPORT;
    case WSAEADDRINUSE: return LX_EADDRINUSE;
    case WSAEADDRNOTAVAIL: return LX_EADDRNOTAVAIL;
    case WSAENETDOWN: return LX_ENETDOWN;
    case WSAENETUNREACH: return LX_ENETUNREACH;
    case WSAECONNABORTED: return LX_ECONNABORTED;
    case WSAECONNRESET: return LX_ECONNRESET;
    case WSAEISCONN: return LX_EISCONN;
    case WSAENOTCONN: return LX_ENOTCONN;
    case WSAETIMEDOUT: return LX_ETIMEDOUT;
    case WSAECONNREFUSED: return LX_ECONNREFUSED;
    case WSAEHOSTUNREACH: return LX_EHOSTUNREACH;
    case WSAEALREADY: return LX_EALREADY;
    case WSAEINPROGRESS: return LX_EINPROGRESS;
    default: return LX_EIO;
    }
}
static int32_t sc_sock_error(void) { return -sc_sock_error_code(WSAGetLastError()); }
static int32_t sc_sock_init(LinuxIO *s)
{
    WSADATA data;
    int e;
    if (s->sockets_initialized) return 0;
    e = WSAStartup(MAKEWORD(2, 2), &data);
    if (e) return -sc_sock_error_code(e);
    s->sockets_initialized = 1;
    return 0;
}
static int32_t sc_sock_nonblock(ScNativeSock fd, int enabled)
{
    u_long v = enabled ? 1 : 0;
    return ioctlsocket(fd, FIONBIO, &v) == 0 ? 0 : sc_sock_error();
}
#else
typedef socklen_t ScSockLen;
static void sc_sock_close(ScNativeSock fd) { close(fd); }
static int32_t sc_sock_error(void)
{
    switch (errno) {
    case ENOTSOCK: return -LX_ENOTSOCK;
    case EDESTADDRREQ: return -LX_EDESTADDRREQ;
    case EMSGSIZE: return -LX_EMSGSIZE;
    case EPROTOTYPE: return -LX_EPROTOTYPE;
    case ENOPROTOOPT: return -LX_ENOPROTOOPT;
    case EPROTONOSUPPORT: return -LX_EPROTONOSUPPORT;
    case ESOCKTNOSUPPORT: return -LX_ESOCKTNOSUPPORT;
    case EAFNOSUPPORT: return -LX_EAFNOSUPPORT;
    case EADDRINUSE: return -LX_EADDRINUSE;
    case EADDRNOTAVAIL: return -LX_EADDRNOTAVAIL;
    case ENETDOWN: return -LX_ENETDOWN;
    case ENETUNREACH: return -LX_ENETUNREACH;
    case ENETRESET: return -LX_ENETRESET;
    case ENOBUFS: return -LX_ENOBUFS;
    case ECONNABORTED: return -LX_ECONNABORTED;
    case ECONNRESET: return -LX_ECONNRESET;
    case EISCONN: return -LX_EISCONN;
    case ENOTCONN: return -LX_ENOTCONN;
    case ETIMEDOUT: return -LX_ETIMEDOUT;
    case ECONNREFUSED: return -LX_ECONNREFUSED;
    case EHOSTUNREACH: return -LX_EHOSTUNREACH;
    case EALREADY: return -LX_EALREADY;
    case EINPROGRESS: return -LX_EINPROGRESS;
    default: return sc_err();
    }
}
static int32_t sc_sock_init(LinuxIO *s) { (void)s; return 0; }
static int32_t sc_sock_nonblock(ScNativeSock fd, int enabled)
{
    int flags = fcntl(fd, F_GETFL, 0);
    if (flags < 0 || fcntl(fd, F_SETFL, enabled ? flags | O_NONBLOCK : flags & ~O_NONBLOCK) < 0)
        return sc_sock_error();
    return 0;
}
#endif

static uint32_t sc_sock_u32(const unsigned char *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static int sc_sock_family(int family)
{
    if (family == SC_AF_INET) return AF_INET;
    if (family == SC_AF_INET6) return AF_INET6;
#ifndef _WIN32
    if (family == SC_AF_UNIX) return AF_UNIX;
#endif
    return -1;
}

static int32_t sc_sock_type(uint32_t type, int *native)
{
    if (type & ~(255u | SC_SOCK_NONBLOCK | SC_SOCK_CLOEXEC)) return -LX_EINVAL;
    switch (type & 255u) {
    case 1: *native = SOCK_STREAM; break;
    case 2: *native = SOCK_DGRAM; break;
#if defined(SOCK_SEQPACKET) && !defined(_WIN32)
    case 5: *native = SOCK_SEQPACKET; break;
#endif
    default: return -LX_ESOCKTNOSUPPORT;
    }
    return 0;
}

static int32_t sc_sock_install(LinuxIO *s, ScNativeSock native, int family, uint32_t type)
{
    ScSocket *sock;
    int slot;
    int32_t err;
    if (type & SC_SOCK_NONBLOCK) {
        err = sc_sock_nonblock(native, 1);
        if (err < 0) { sc_sock_close(native); return err; }
    }
    sock = (ScSocket *)malloc(sizeof(*sock));
    if (!sock) { sc_sock_close(native); return -LX_ENOMEM; }
    slot = sc_install(s, 0, FD_SOCKET, -1, 2 | (int)(type & SC_SOCK_NONBLOCK), NULL);
    if (slot < 0) { free(sock); sc_sock_close(native); return -LX_EMFILE; }
    sock->native = native;
    sock->refs = 1;
    sock->family = family;
    sock->flags = 2 | (int)(type & SC_SOCK_NONBLOCK);
    s->fd[slot].sock = sock;
    s->fd[slot].fdflags = (type & SC_SOCK_CLOEXEC) ? 1 : 0;
    return slot;
}

static int32_t sc_sock_lookup(LinuxIO *s, uint32_t fd, ScSocket **sock)
{
    ScFd *f = sc_lookup(s, (int32_t)fd);
    if (!f) return -LX_EBADF;
    if (f->kind != FD_SOCKET || !f->sock) return -LX_ENOTSOCK;
    *sock = f->sock;
    return 0;
}

/* Convert the Linux sockaddr representation, including network order fields. */
static int32_t sc_sock_addr_in(const unsigned char *p, size_t n,
                               struct sockaddr_storage *storage, ScSockLen *len)
{
    unsigned family;
    memset(storage, 0, sizeof(*storage));
    if (n < 2 || n > 128) return -LX_EINVAL;
    family = (unsigned)p[0] | ((unsigned)p[1] << 8);
    if (family == SC_AF_INET) {
        struct sockaddr_in *a = (struct sockaddr_in *)storage;
        if (n < 16) return -LX_EINVAL;
        a->sin_family = AF_INET;
        memcpy(&a->sin_port, p + 2, 2);
        memcpy(&a->sin_addr, p + 4, 4);
        *len = sizeof(*a);
    } else if (family == SC_AF_INET6) {
        struct sockaddr_in6 *a = (struct sockaddr_in6 *)storage;
        if (n < 28) return -LX_EINVAL;
        a->sin6_family = AF_INET6;
        memcpy(&a->sin6_port, p + 2, 2);
        memcpy(&a->sin6_flowinfo, p + 4, 4);
        memcpy(&a->sin6_addr, p + 8, 16);
        a->sin6_scope_id = sc_sock_u32(p + 24);
        *len = sizeof(*a);
#ifndef _WIN32
    } else if (family == SC_AF_UNIX) {
        struct sockaddr_un *a = (struct sockaddr_un *)storage;
        if (n > 2 + sizeof(a->sun_path)) return -LX_EINVAL;
        a->sun_family = AF_UNIX;
        memcpy(a->sun_path, p + 2, n - 2);
        *len = (ScSockLen)(offsetof(struct sockaddr_un, sun_path) + n - 2);
#endif
    } else if (family == 0) {
        ((struct sockaddr *)storage)->sa_family = AF_UNSPEC;
        *len = sizeof(struct sockaddr);
    } else return -LX_EAFNOSUPPORT;
    return 0;
}

static size_t sc_sock_addr_out(const ScSocket *sock, const struct sockaddr_storage *storage,
                               ScSockLen len, unsigned char *out)
{
    int family = ((const struct sockaddr *)storage)->sa_family;
    memset(out, 0, 128);
#ifdef _WIN32
    if (sock->family == SC_AF_UNIX) { out[0] = SC_AF_UNIX; return 2; }
#else
    (void)sock;
#endif
    if (family == AF_INET && len >= (ScSockLen)sizeof(struct sockaddr_in)) {
        const struct sockaddr_in *a = (const struct sockaddr_in *)storage;
        out[0] = SC_AF_INET;
        memcpy(out + 2, &a->sin_port, 2);
        memcpy(out + 4, &a->sin_addr, 4);
        return 16;
    }
    if (family == AF_INET6 && len >= (ScSockLen)sizeof(struct sockaddr_in6)) {
        const struct sockaddr_in6 *a = (const struct sockaddr_in6 *)storage;
        out[0] = SC_AF_INET6;
        memcpy(out + 2, &a->sin6_port, 2);
        memcpy(out + 4, &a->sin6_flowinfo, 4);
        memcpy(out + 8, &a->sin6_addr, 16);
        sc_put_u32le(out + 24, a->sin6_scope_id);
        return 28;
    }
#ifndef _WIN32
    if (family == AF_UNIX) {
        const struct sockaddr_un *a = (const struct sockaddr_un *)storage;
        size_t base = offsetof(struct sockaddr_un, sun_path);
        size_t n = (size_t)len > base ? (size_t)len - base : 0;
        if (n > sizeof(a->sun_path)) n = sizeof(a->sun_path);
        out[0] = SC_AF_UNIX;
        memcpy(out + 2, a->sun_path, n);
        return 2 + n;
    }
#endif
    return 0;
}

static int32_t sc_sock_msgflags(uint32_t flags, int *native)
{
    uint32_t used = 0;
    *native = 0;
#define SC_MSG(bit, host) do { if (flags & (bit)) { *native |= (host); used |= (bit); } } while (0)
    SC_MSG(1u, MSG_OOB);
    SC_MSG(2u, MSG_PEEK);
    SC_MSG(4u, MSG_DONTROUTE);
#ifdef MSG_TRUNC
    SC_MSG(32u, MSG_TRUNC);
#endif
#ifdef MSG_DONTWAIT
    SC_MSG(64u, MSG_DONTWAIT);
#endif
#ifdef MSG_EOR
    SC_MSG(128u, MSG_EOR);
#endif
#ifdef MSG_WAITALL
    SC_MSG(256u, MSG_WAITALL);
#endif
#ifdef MSG_NOSIGNAL
    SC_MSG(16384u, MSG_NOSIGNAL);
#else
    used |= flags & 16384u;
#endif
#ifdef MSG_MORE
    SC_MSG(32768u, MSG_MORE);
#endif
#ifndef _WIN32
#ifdef MSG_NOSIGNAL
    *native |= MSG_NOSIGNAL;
#endif
#endif
#undef SC_MSG
    return flags == used ? 0 : -LX_EINVAL;
}

static int32_t sc_sock_rw(ScSocket *sock, unsigned char *buf, size_t n, int writing)
{
    int result;
    int flags;
    if (!writing && n == 0) return 0;
    sc_sock_msgflags(0, &flags);
    result = writing ? (int)send(sock->native, (const char *)buf, (int)n, flags)
                     : (int)recv(sock->native, (char *)buf, (int)n, 0);
    return result < 0 ? sc_sock_error() : result;
}

static int32_t sc_sock_blob(const ScReq *r, int idx, size_t expected,
                            const unsigned char **p)
{
    static const unsigned char empty[1] = {0};
    if (expected == 0 && idx >= r->n_in) { *p = empty; return 0; }
    if (idx >= r->n_in || r->in_len[idx] != expected) return -LX_EINVAL;
    *p = r->in[idx];
    return 0;
}

static int32_t sc_sock_length(const ScReq *r, int has_addr, uint32_t limit, uint32_t *cap)
{
    const unsigned char *p;
    int32_t err;
    *cap = 0;
    if (!has_addr) return 0;
    err = sc_sock_blob(r, 0, 4, &p);
    if (err < 0) return err;
    *cap = sc_sock_u32(p);
    if (*cap > limit) *cap = limit;
    return 0;
}

/* Prefix socket replies with the returned socklen_t, then the copied bytes. */
static size_t sc_sock_pack(unsigned char *out, const unsigned char *data,
                           size_t actual, uint32_t cap)
{
    size_t n = actual < cap ? actual : cap;
    sc_put_u32le(out, (uint32_t)actual);
    if (n) memcpy(out + 4, data, n);
    return 4 + n;
}

/* Linux socket option numbers differ from Winsock and some BSD hosts. */
static int32_t sc_sock_option(int level, int opt, int *hostlevel, int *hostopt, int *kind)
{
    *kind = 0;
    if (level == 1) {
        *hostlevel = SOL_SOCKET;
        switch (opt) {
        case 1: *hostopt = SO_DEBUG; break;
        case 2: *hostopt = SO_REUSEADDR; break;
        case 3: *hostopt = SO_TYPE; break;
        case 4: *hostopt = SO_ERROR; break;
        case 5: *hostopt = SO_DONTROUTE; break;
        case 6: *hostopt = SO_BROADCAST; break;
        case 7: *hostopt = SO_SNDBUF; break;
        case 8: *hostopt = SO_RCVBUF; break;
        case 9: *hostopt = SO_KEEPALIVE; break;
        case 10: *hostopt = SO_OOBINLINE; break;
        case 13: *hostopt = SO_LINGER; *kind = 1; break;
#ifdef SO_REUSEPORT
        case 15: *hostopt = SO_REUSEPORT; break;
#endif
#ifdef SO_RCVLOWAT
        case 18: *hostopt = SO_RCVLOWAT; break;
#endif
#ifdef SO_SNDLOWAT
        case 19: *hostopt = SO_SNDLOWAT; break;
#endif
        case 20: *hostopt = SO_RCVTIMEO; *kind = 2; break;
        case 21: *hostopt = SO_SNDTIMEO; *kind = 2; break;
#ifdef SO_ACCEPTCONN
        case 30: *hostopt = SO_ACCEPTCONN; break;
#endif
        default: return -LX_ENOPROTOOPT;
        }
    } else if (level == 6 && opt == 1) {
        *hostlevel = IPPROTO_TCP; *hostopt = TCP_NODELAY;
    } else if (level == 41 && opt == 26) {
        *hostlevel = IPPROTO_IPV6; *hostopt = IPV6_V6ONLY;
    } else return -LX_ENOPROTOOPT;
    return 0;
}

static int32_t sc_sock_opt(ScSocket *sock, const ScReq *r, unsigned char *out,
                           size_t *outlen, int *has_out)
{
    int level, opt, kind, setting = r->nr == 208;
    int32_t err = sc_sock_option((int)r->a1, (int)r->a2, &level, &opt, &kind);
    unsigned char value[8];
    const unsigned char *p;
    uint32_t cap;
    ScSockLen n;
    if (err < 0) return err;
    if (setting) {
        cap = r->a4;
        if (cap > SC_MAX_DATA) return -LX_EINVAL;
        err = sc_sock_blob(r, 0, cap, &p);
        if (err < 0) return err;
        if (cap < (kind ? 8u : 4u)) return -LX_EINVAL;
        if (kind == 1) {
            struct linger v;
            v.l_onoff = (int)sc_sock_u32(p); v.l_linger = (int)sc_sock_u32(p + 4);
            return setsockopt(sock->native, level, opt, (const char *)&v, sizeof(v)) < 0 ? sc_sock_error() : 0;
        }
        if (kind == 2) {
#ifdef _WIN32
            DWORD v = (DWORD)(sc_sock_u32(p) * 1000u + sc_sock_u32(p + 4) / 1000u);
#else
            struct timeval v;
            v.tv_sec = (int32_t)sc_sock_u32(p); v.tv_usec = (int32_t)sc_sock_u32(p + 4);
#endif
            return setsockopt(sock->native, level, opt, (const char *)&v, sizeof(v)) < 0 ? sc_sock_error() : 0;
        }
        {
            int v = (int32_t)sc_sock_u32(p);
            return setsockopt(sock->native, level, opt, (const char *)&v, sizeof(v)) < 0 ? sc_sock_error() : 0;
        }
    }
    err = sc_sock_length(r, r->a3 != 0, SC_MAX_DATA, &cap);
    if (err < 0) return err;
    if (kind == 1) {
        struct linger v; n = sizeof(v);
        if (getsockopt(sock->native, level, opt, (char *)&v, &n) < 0) return sc_sock_error();
        sc_put_u32le(value, (uint32_t)v.l_onoff); sc_put_u32le(value + 4, (uint32_t)v.l_linger);
    } else if (kind == 2) {
#ifdef _WIN32
        DWORD v; n = sizeof(v);
        if (getsockopt(sock->native, level, opt, (char *)&v, &n) < 0) return sc_sock_error();
        sc_put_u32le(value, v / 1000u); sc_put_u32le(value + 4, (v % 1000u) * 1000u);
#else
        struct timeval v; n = sizeof(v);
        if (getsockopt(sock->native, level, opt, (char *)&v, &n) < 0) return sc_sock_error();
        sc_put_u32le(value, (uint32_t)v.tv_sec); sc_put_u32le(value + 4, (uint32_t)v.tv_usec);
#endif
    } else {
        int v; n = sizeof(v);
        if (getsockopt(sock->native, level, opt, (char *)&v, &n) < 0) return sc_sock_error();
#ifdef _WIN32
        if (r->a1 == 1 && r->a2 == 4 && v) v = sc_sock_error_code(v);
#endif
        sc_put_u32le(value, (uint32_t)v);
    }
    n = kind ? 8 : 4;
    if ((uint32_t)n > cap) n = (ScSockLen)cap;
    *outlen = sc_sock_pack(out, value, (size_t)n, cap);
    *has_out = 1;
    return 0;
}

/* Message calls carry a flattened address and data buffer. Ancillary data is
 * deliberately excluded from BFSC2; receive reports MSG_CTRUNC when present. */
static uint32_t sc_sock_result_flags(int flags)
{
    uint32_t result = 0;
    if (flags & MSG_OOB) result |= 1u;
#ifdef MSG_CTRUNC
    if (flags & MSG_CTRUNC) result |= 8u;
#endif
#ifdef MSG_TRUNC
    if (flags & MSG_TRUNC) result |= 32u;
#endif
#ifdef MSG_EOR
    if (flags & MSG_EOR) result |= 128u;
#endif
    return result;
}

static int32_t sc_sock_msg(ScSocket *sock, const ScReq *r, unsigned char *out,
                           size_t *outlen, int *has_out)
{
    struct sockaddr_storage addr;
    ScSockLen addrlen = sizeof(addr);
    uint32_t count = r->a3, cap = r->a4;
    int flags, got;
    int32_t err;
    if (count > SC_MAX_DATA || cap > 128 || r->a5 > 1) return -LX_EINVAL;
    err = sc_sock_msgflags(r->a2 & ~(r->nr == 212 ? 0x40000000u : 0u), &flags);
    if (err < 0) return err;
    if (r->nr == 211) {
        const unsigned char *name, *data;
        err = sc_sock_blob(r, 0, cap, &name);
        if (err < 0) return err;
        err = sc_sock_blob(r, 1, count, &data);
        if (err < 0) return err;
        if (r->a5) {
            err = sc_sock_addr_in(name, cap, &addr, &addrlen);
            if (err < 0) return err;
            got = sendto(sock->native, (const char *)data, (int)count, flags,
                         (struct sockaddr *)&addr, addrlen);
        } else got = send(sock->native, (const char *)data, (int)count, flags);
        return got < 0 ? sc_sock_error() : got;
    } else {
        unsigned char data[SC_MAX_DATA], raw[128];
        size_t actual = 0, copied, n;
        uint32_t result_flags = 0;
#ifdef _WIN32
        WSABUF buf;
        DWORD received = 0, native_flags = (DWORD)flags;
        buf.buf = (char *)data; buf.len = count;
        got = WSARecvFrom(sock->native, &buf, 1, &received, &native_flags,
                          r->a5 ? (struct sockaddr *)&addr : NULL,
                          r->a5 ? &addrlen : NULL, NULL, NULL);
        if (got == SOCKET_ERROR) {
            if (WSAGetLastError() != WSAEMSGSIZE) return sc_sock_error();
            result_flags |= 32u;
        }
        got = (int)received;
        result_flags |= sc_sock_result_flags((int)native_flags);
#else
        struct iovec iov;
        struct msghdr msg;
        memset(&msg, 0, sizeof(msg));
        iov.iov_base = data; iov.iov_len = count;
        msg.msg_iov = &iov; msg.msg_iovlen = 1;
        msg.msg_name = r->a5 ? &addr : NULL;
        msg.msg_namelen = r->a5 ? addrlen : 0;
        got = (int)recvmsg(sock->native, &msg, flags);
        if (got < 0) return sc_sock_error();
        addrlen = msg.msg_namelen;
        result_flags = sc_sock_result_flags(msg.msg_flags);
#endif
        if (r->a5) actual = sc_sock_addr_out(sock, &addr, addrlen, raw);
        copied = actual < cap ? actual : cap;
        sc_put_u32le(out, (uint32_t)actual);
        sc_put_u32le(out + 4, result_flags);
        if (copied) memcpy(out + 8, raw, copied);
        n = (size_t)got < count ? (size_t)got : count;
        if (n) memcpy(out + 8 + copied, data, n);
        *outlen = 8 + copied + n; *has_out = 1;
        return got;
    }
}

#ifdef _WIN32
/* Winsock has no socketpair. Use two connected loopback sockets for AF_UNIX. */
static int32_t sc_sock_pair_native(int type, ScNativeSock pair[2])
{
    ScNativeSock listener = SC_INVALID_SOCK, a = SC_INVALID_SOCK, b = SC_INVALID_SOCK;
    struct sockaddr_in x, y;
    ScSockLen n = sizeof(x);
    int err;
    memset(&x, 0, sizeof(x));
    memset(&y, 0, sizeof(y));
    x.sin_family = y.sin_family = AF_INET;
    x.sin_addr.s_addr = y.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    listener = socket(AF_INET, type, 0);
    if (listener == SC_INVALID_SOCK || bind(listener, (struct sockaddr *)&x, sizeof(x)) < 0 ||
        getsockname(listener, (struct sockaddr *)&x, &n) < 0) goto fail;
    if (type == SOCK_STREAM && listen(listener, 1) < 0) goto fail;
    a = socket(AF_INET, type, 0);
    if (a == SC_INVALID_SOCK || connect(a, (struct sockaddr *)&x, sizeof(x)) < 0) goto fail;
    if (type == SOCK_STREAM) {
        b = accept(listener, NULL, NULL);
        if (b == SC_INVALID_SOCK) goto fail;
        sc_sock_close(listener);
    } else {
        n = sizeof(y);
        if (getsockname(a, (struct sockaddr *)&y, &n) < 0 ||
            connect(listener, (struct sockaddr *)&y, sizeof(y)) < 0) goto fail;
        b = listener;
    }
    pair[0] = a; pair[1] = b;
    return 0;
fail:
    err = sc_sock_error_code(WSAGetLastError());
    if (listener != SC_INVALID_SOCK) sc_sock_close(listener);
    if (a != SC_INVALID_SOCK) sc_sock_close(a);
    if (b != SC_INVALID_SOCK) sc_sock_close(b);
    return -err;
}
#endif

static int32_t sc_sock_dispatch(LinuxIO *s, const ScReq *r, unsigned char *out,
                                size_t *outlen, int *has_out)
{
    ScSocket *sock;
    ScNativeSock fd;
    struct sockaddr_storage addr;
    ScSockLen addrlen = sizeof(addr);
    uint32_t cap;
    int32_t err;
    int flags, type, family;
    const unsigned char *p;

    if (r->nr == 198 || r->nr == 199) {
        ScNativeSock native, pair[2];
        uint32_t guest_type = r->a1;
        int32_t first, second;
        err = sc_sock_init(s);
        if (err < 0) return err;
        err = sc_sock_type(guest_type, &type);
        if (err < 0) return err;
        family = sc_sock_family((int)r->a0);
        if (r->nr == 198) {
            if (family < 0) return -LX_EAFNOSUPPORT;
            native = socket(family, type, (int)r->a2);
            if (native == SC_INVALID_SOCK) return sc_sock_error();
            return sc_sock_install(s, native, (int)r->a0, guest_type);
        }
        if (r->a0 != SC_AF_UNIX) return -LX_ENOTSUP;
        if (r->a2 != 0) return -LX_EPROTONOSUPPORT;
#ifdef _WIN32
        err = sc_sock_pair_native(type, pair);
        if (err < 0) return err;
#else
        if (socketpair(AF_UNIX, type, 0, pair) < 0) return sc_sock_error();
#endif
        first = sc_sock_install(s, pair[0], SC_AF_UNIX, guest_type);
        if (first < 0) { sc_sock_close(pair[1]); return first; }
        second = sc_sock_install(s, pair[1], SC_AF_UNIX, guest_type);
        if (second < 0) { sc_fd_release(&s->fd[first]); return second; }
        sc_put_u32le(out, (uint32_t)first);
        sc_put_u32le(out + 4, (uint32_t)second);
        *outlen = 8; *has_out = 1;
        return 0;
    }
    err = sc_sock_lookup(s, r->a0, &sock);
    if (err < 0) return err;
    fd = sock->native;
    switch (r->nr) {
    case 200: /* bind */
    case 203: /* connect */
        if (r->a2 > 128) return -LX_EINVAL;
        err = sc_sock_blob(r, 0, r->a2, &p);
        if (err < 0) return err;
        err = sc_sock_addr_in(p, r->a2, &addr, &addrlen);
        if (err < 0) return err;
        if ((r->nr == 200 ? bind(fd, (struct sockaddr *)&addr, addrlen)
                          : connect(fd, (struct sockaddr *)&addr, addrlen)) < 0)
            return sc_sock_error();
        return 0;
    case 201: /* listen */
        return listen(fd, (int32_t)r->a1) < 0 ? sc_sock_error() : 0;
    case 202: /* accept */
    case 242: { /* accept4 */
        ScNativeSock accepted;
        uint32_t aflags = r->nr == 242 ? r->a3 : 0;
        unsigned char raw[128];
        size_t actual = 0;
        int32_t newfd;
        if (aflags & ~(SC_SOCK_NONBLOCK | SC_SOCK_CLOEXEC)) return -LX_EINVAL;
        err = sc_sock_length(r, r->a1 != 0, 128, &cap);
        if (err < 0) return err;
        accepted = accept(fd, r->a1 ? (struct sockaddr *)&addr : NULL,
                          r->a1 ? &addrlen : NULL);
        if (accepted == SC_INVALID_SOCK) return sc_sock_error();
#ifdef _WIN32
        /* Accepted sockets inherit the listener's nonblocking state on Winsock. */
        err = sc_sock_nonblock(accepted, (aflags & SC_SOCK_NONBLOCK) != 0);
        if (err < 0) { sc_sock_close(accepted); return err; }
#endif
        if (r->a1) actual = sc_sock_addr_out(sock, &addr, addrlen, raw);
        newfd = sc_sock_install(s, accepted, sock->family, aflags);
        if (newfd < 0) return newfd;
        *outlen = sc_sock_pack(out, raw, actual, cap); *has_out = 1;
        return newfd;
    }
    case 204: /* getsockname */
    case 205: { /* getpeername */
        unsigned char raw[128];
        size_t actual;
        err = sc_sock_length(r, 1, 128, &cap);
        if (err < 0) return err;
        if ((r->nr == 204 ? getsockname(fd, (struct sockaddr *)&addr, &addrlen)
                          : getpeername(fd, (struct sockaddr *)&addr, &addrlen)) < 0)
            return sc_sock_error();
        actual = sc_sock_addr_out(sock, &addr, addrlen, raw);
        *outlen = sc_sock_pack(out, raw, actual, cap); *has_out = 1;
        return 0;
    }
    case 206: { /* sendto */
        size_t n = r->a2 > SC_MAX_DATA ? SC_MAX_DATA : r->a2;
        int sent;
        err = sc_sock_msgflags(r->a3, &flags);
        if (err < 0) return err;
        err = sc_sock_blob(r, 0, n, &p);
        if (err < 0) return err;
        if (r->a4) {
            const unsigned char *raw;
            if (r->a5 > 128) return -LX_EINVAL;
            err = sc_sock_blob(r, 1, r->a5, &raw);
            if (err < 0) return err;
            err = sc_sock_addr_in(raw, r->a5, &addr, &addrlen);
            if (err < 0) return err;
            sent = sendto(fd, (const char *)p, (int)n, flags, (struct sockaddr *)&addr, addrlen);
        } else sent = send(fd, (const char *)p, (int)n, flags);
        return sent < 0 ? sc_sock_error() : sent;
    }
    case 207: { /* recvfrom */
        unsigned char raw[128], data[SC_MAX_DATA];
        size_t actual = 0, n = r->a2 > SC_MAX_DATA ? SC_MAX_DATA : r->a2;
        int got;
        err = sc_sock_msgflags(r->a3, &flags);
        if (err < 0) return err;
        err = sc_sock_length(r, r->a4 != 0, 128, &cap);
        if (err < 0) return err;
        got = recvfrom(fd, (char *)data, (int)n, flags,
                       r->a4 ? (struct sockaddr *)&addr : NULL,
                       r->a4 ? &addrlen : NULL);
        if (got < 0) return sc_sock_error();
        if (r->a4) actual = sc_sock_addr_out(sock, &addr, addrlen, raw);
        *outlen = sc_sock_pack(out, raw, actual, cap);
        if (n > (size_t)got) n = (size_t)got;
        memcpy(out + *outlen, data, n);
        *outlen += n; *has_out = 1;
        return got;
    }
    case 208: /* setsockopt */
    case 209: /* getsockopt */
        return sc_sock_opt(sock, r, out, outlen, has_out);
    case 210: /* shutdown */
        if (r->a1 > 2) return -LX_EINVAL;
        return shutdown(fd, (int)r->a1) < 0 ? sc_sock_error() : 0;
    case 211: /* sendmsg */
    case 212: /* recvmsg */
        return sc_sock_msg(sock, r, out, outlen, has_out);
    default: return -LX_ENOSYS;
    }
}

#endif
