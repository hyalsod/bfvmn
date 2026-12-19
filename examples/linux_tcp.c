#include "linux_demo.h"

/* Create a loopback listener and client in one process. Port 0 is assigned
 * by the host; getsockname supplies the actual port before connect. */
static struct linux_sockaddr_in addr;
static struct linux_sockaddr_storage peer;
static char buf[4];

int main_(void)
{
    linux_socklen_t len;
    int listener, client, stream, reuse = 1;
    listener = (int)linux_socket(LINUX_AF_INET, LINUX_SOCK_STREAM, 0);
    if (listener < 0) return 1;
    if (linux_setsockopt(listener, LINUX_SOL_SOCKET, LINUX_SO_REUSEADDR,
                         &reuse, sizeof(reuse)) != 0) return 2;
    addr.sin_family = LINUX_AF_INET;
    addr.sin_addr.s_addr = linux_htonl(LINUX_INADDR_LOOPBACK);
    addr.sin_port = 0;
    if (linux_bind(listener, &addr, sizeof(addr)) != 0) return 3;
    len = sizeof(addr);
    if (linux_getsockname(listener, &addr, &len) != 0 || len != sizeof(addr)) return 4;
    if (linux_listen(listener, 1) != 0) return 5;
    client = (int)linux_socket(LINUX_AF_INET, LINUX_SOCK_STREAM, 0);
    if (client < 0 || linux_connect(client, &addr, sizeof(addr)) != 0) return 6;
    len = sizeof(peer);
    stream = (int)linux_accept4(listener, &peer, &len, LINUX_SOCK_CLOEXEC);
    if (stream < 0 || peer.ss_family != LINUX_AF_INET || len != sizeof(addr)) return 7;
    len = sizeof(peer);
    if (linux_getpeername(client, &peer, &len) != 0 || len != sizeof(addr)) return 8;
    if (linux_send(client, "ping", 4, 0) != 4) return 9;
    if (linux_recv(stream, buf, 4, LINUX_MSG_WAITALL) != 4) return 10;
    if (buf[0] != 'p' || buf[3] != 'g') return 11;
    demo_puts("tcp: port=");
    vm_putdec((unsigned long)linux_htons(addr.sin_port));
    demo_puts(" payload=");
    vm_putbyte(buf[0]);
    vm_putbyte(buf[1]);
    vm_putbyte(buf[2]);
    vm_putbyte(buf[3]);
    demo_puts(" family=inet\n");
    linux_close(stream);
    linux_close(client);
    linux_close(listener);
    return 0;
}
