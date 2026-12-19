#include "vm_stdio.h"

/* Gather two pieces into one stream message and scatter them on receipt. */
static struct linux_iovec send_iov[2], recv_iov[2];
static struct linux_msghdr send_msg, recv_msg;
static char first[2], second[4];

int main_(void)
{
    int pair[2];
    if (linux_socketpair(LINUX_AF_UNIX, LINUX_SOCK_STREAM, 0, pair) != 0) return 1;
    send_iov[0].iov_base = (void *)"ab";
    send_iov[0].iov_len = 2;
    send_iov[1].iov_base = (void *)"cdef";
    send_iov[1].iov_len = 4;
    send_msg.msg_iov = send_iov;
    send_msg.msg_iovlen = 2;
    if (linux_sendmsg(pair[0], &send_msg, 0) != 6) return 2;
    recv_iov[0].iov_base = first;
    recv_iov[0].iov_len = 2;
    recv_iov[1].iov_base = second;
    recv_iov[1].iov_len = 4;
    recv_msg.msg_iov = recv_iov;
    recv_msg.msg_iovlen = 2;
    if (linux_recvmsg(pair[1], &recv_msg, LINUX_MSG_WAITALL) != 6) return 3;
    if (first[0] != 'a' || first[1] != 'b' || second[0] != 'c' || second[3] != 'f') return 4;
    linux_close(pair[0]);
    linux_close(pair[1]);
    linux_write(1, "message: first=ab second=cdef total=6\n",
                sizeof("message: first=ab second=cdef total=6\n") - 1);
    return 0;
}
