#include "linux_demo.h"

/* Send one datagram to a host-assigned loopback port and inspect its source. */
static struct linux_sockaddr_in addr, source;
static char buf[4];

int main_(void)
{
    linux_socklen_t len;
    int receiver, sender, opt = 0;
    receiver = (int)linux_socket(LINUX_AF_INET, LINUX_SOCK_DGRAM, 0);
    sender = (int)linux_socket(LINUX_AF_INET, LINUX_SOCK_DGRAM, 0);
    if (receiver < 0 || sender < 0) return 1;
    addr.sin_family = LINUX_AF_INET;
    addr.sin_addr.s_addr = linux_htonl(LINUX_INADDR_LOOPBACK);
    if (linux_bind(receiver, &addr, sizeof(addr)) != 0) return 2;
    len = sizeof(addr);
    if (linux_getsockname(receiver, &addr, &len) != 0) return 3;
    len = sizeof(opt);
    if (linux_getsockopt(receiver, LINUX_SOL_SOCKET, LINUX_SO_TYPE, &opt, &len) != 0 ||
        opt != LINUX_SOCK_DGRAM || len != sizeof(opt)) return 4;
    if (linux_sendto(sender, "data", 4, 0, &addr, sizeof(addr)) != 4) return 5;
    len = sizeof(source);
    if (linux_recvfrom(receiver, buf, 4, 0, &source, &len) != 4) return 6;
    if (len != sizeof(source) || source.sin_family != LINUX_AF_INET ||
        buf[0] != 'd' || buf[3] != 'a') return 7;
    demo_puts("udp: port=");
    vm_putdec((unsigned long)linux_htons(addr.sin_port));
    demo_puts(" payload=");
    vm_putbyte(buf[0]);
    vm_putbyte(buf[1]);
    vm_putbyte(buf[2]);
    vm_putbyte(buf[3]);
    demo_puts(" source_family=inet\n");
    linux_close(sender);
    linux_close(receiver);
    return 0;
}
