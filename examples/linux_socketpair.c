#include "vm_stdio.h"

/* A local stream pair can be used through read/write as well as send/recv. */
int main_(void)
{
    int pair[2];
    char buf[4];
    static const char msg[] = "ping";
    if (linux_socketpair(LINUX_AF_UNIX, LINUX_SOCK_STREAM, 0, pair) != 0) return 1;
    if (linux_write(pair[0], msg, 4) != 4) return 2;
    if (linux_read(pair[1], buf, 4) != 4) return 3;
    if (buf[0] != 'p' || buf[3] != 'g') return 4;
    if (linux_shutdown(pair[0], LINUX_SHUT_WR) != 0) return 5;
    if (linux_recv(pair[1], buf, 1, 0) != 0) return 6;
    linux_close(pair[0]);
    linux_close(pair[1]);
    linux_write(1, "socketpair: received=ping eof_after_shutdown=1\n",
                sizeof("socketpair: received=ping eof_after_shutdown=1\n") - 1);
    return 0;
}
