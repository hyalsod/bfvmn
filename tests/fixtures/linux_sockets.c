#include "../../examples/linux_syscall.h"

static struct linux_sockaddr_in addr;
static struct linux_sockaddr_in6 addr6;
static struct linux_iovec tx[2], rx[2];
static struct linux_msghdr send_msg, recv_msg;
static unsigned char small[3] = {0, 0, 0x5a};
static char a[1], b[2];

int main_(void)
{
    int pair[2], copy, receiver, sender, value = 0;
    linux_socklen_t len;
    if (linux_socket(-1, LINUX_SOCK_STREAM, 0) != -97) return 1;
    if (linux_listen(1, 1) != -88) return 2;
    if (linux_socketpair(LINUX_AF_UNIX, LINUX_SOCK_STREAM | LINUX_SOCK_NONBLOCK |
                         LINUX_SOCK_CLOEXEC, 0, pair) != 0) return 3;
    if (linux_fcntl(pair[0], LINUX_F_GETFD, 0) != LINUX_FD_CLOEXEC) return 4;
    copy = (int)linux_dup(pair[0]);
    if (copy < 0 || linux_fcntl(copy, LINUX_F_GETFD, 0) != 0) return 5;
    if (linux_fcntl(copy, LINUX_F_SETFL, 0) != 0 ||
        (linux_fcntl(pair[0], LINUX_F_GETFL, 0) & LINUX_O_NONBLOCK)) return 6;
    if (linux_read(pair[1], a, 0) != 0) return 30;
    if (linux_close(pair[0]) != 0 || linux_write(copy, "x", 1) != 1) return 7;
    if (linux_read(pair[1], a, 1) != 1 || a[0] != 'x') return 8;
    if (linux_read(pair[1], a, 1) != -11) return 9;
    if (linux_shutdown(copy, LINUX_SHUT_WR) || linux_write(copy, "x", 1) != -32) return 29;
    if (linux_close(copy) || linux_close(pair[1])) return 10;

    receiver = (int)linux_socket(LINUX_AF_INET, LINUX_SOCK_DGRAM | LINUX_SOCK_NONBLOCK, 0);
    sender = (int)linux_socket(LINUX_AF_INET, LINUX_SOCK_DGRAM, 0);
    if (receiver < 0 || sender < 0) return 11;
    addr.sin_family = LINUX_AF_INET;
    addr.sin_addr.s_addr = linux_htonl(LINUX_INADDR_LOOPBACK);
    if (linux_bind(receiver, &addr, sizeof(addr)) != 0) return 12;
    len = 2;
    if (linux_getsockname(receiver, small, &len) != 0 || len != sizeof(addr) ||
        small[0] != LINUX_AF_INET || small[2] != 0x5a) return 13;
    len = sizeof(addr);
    if (linux_getsockname(receiver, &addr, &len) != 0) return 14;
    if (linux_getsockname(receiver, &addr, (linux_socklen_t *)0) != -14) return 15;
    len = 1;
    if (linux_getsockopt(receiver, LINUX_SOL_SOCKET, LINUX_SO_TYPE, &value, &len) != 0 ||
        len != 1 || (value & 255) != LINUX_SOCK_DGRAM) return 16;
    if (linux_recv(receiver, a, 1, 0) != -11) return 17;

    tx[0].iov_base = (void *)"ab"; tx[0].iov_len = 2;
    tx[1].iov_base = (void *)"cde"; tx[1].iov_len = 3;
    send_msg.msg_name = &addr; send_msg.msg_namelen = sizeof(addr);
    send_msg.msg_iov = tx; send_msg.msg_iovlen = 2;
    send_msg.msg_controllen = 1;
    if (linux_sendmsg(sender, &send_msg, 0) != -95) return 18;
    send_msg.msg_controllen = 0;
    send_msg.msg_iovlen = 17;
    if (linux_sendmsg(sender, &send_msg, 0) != -22) return 19;
    send_msg.msg_iovlen = 2;
    tx[0].iov_base = (void *)0;
    if (linux_sendmsg(sender, &send_msg, 0) != -14) return 20;
    tx[0].iov_base = (void *)"ab";
    if (linux_sendmsg(sender, &send_msg, 0) != 5) return 21;
    rx[0].iov_base = a; rx[0].iov_len = 1;
    rx[1].iov_base = b; rx[1].iov_len = 2;
    recv_msg.msg_name = small; recv_msg.msg_namelen = 2;
    recv_msg.msg_iov = rx; recv_msg.msg_iovlen = 2;
    if (linux_recvmsg(receiver, &recv_msg, 0) != 3) return 22;
    if (recv_msg.msg_namelen != sizeof(addr) || !(recv_msg.msg_flags & LINUX_MSG_TRUNC) ||
        small[2] != 0x5a || a[0] != 'a' || b[0] != 'b' || b[1] != 'c') return 23;
    linux_close(sender);
    linux_close(receiver);

    /* IPv6 may be disabled on the host. */
    receiver = (int)linux_socket(LINUX_AF_INET6, LINUX_SOCK_DGRAM, 0);
    if (receiver >= 0) {
        int rc;
        addr6.sin6_family = LINUX_AF_INET6;
        addr6.sin6_addr.s6_addr[15] = 1;
        rc = (int)linux_bind(receiver, &addr6, sizeof(addr6));
        if (rc == 0) {
            len = sizeof(addr6);
            if (linux_getsockname(receiver, &addr6, &len) || len != sizeof(addr6)) return 24;
            sender = (int)linux_socket(LINUX_AF_INET6, LINUX_SOCK_DGRAM, 0);
            if (sender < 0 || linux_connect(sender, &addr6, sizeof(addr6))) return 25;
            if (linux_send(sender, "v", 1, 0) != 1 ||
                linux_recv(receiver, a, 1, 0) != 1 || a[0] != 'v') return 26;
            linux_close(sender);
        } else if (rc != -99 && rc != -97) return 27;
        linux_close(receiver);
    } else if (receiver != -97 && receiver != -93) return 28;
    linux_write(1, "socket edges ok\n", 16);
    return 0;
}
