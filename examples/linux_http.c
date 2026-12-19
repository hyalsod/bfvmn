#include "linux_syscall.h"

/* UTF-8: Hello World！ */
#define HTTP_BODY "<h1>Hello World\xef\xbc\x81</h1>\n"
_Static_assert(sizeof(HTTP_BODY) - 1 == 24, "Update Content-Length");

static const char response[] =
    "HTTP/1.1 200 OK\r\n"
    "Content-Type: text/html; charset=utf-8\r\n"
    "Content-Length: 24\r\n"
    "Connection: close\r\n"
    "\r\n"
    HTTP_BODY;
static struct linux_sockaddr_in address;
static char buffer[128];

/* Read through the end of the HTTP headers, even across recv boundaries. */
static int read_headers(int fd)
{
    unsigned long total = 0;
    int state = 0;
    while (total < 8192) {
        unsigned long limit = sizeof(buffer);
        long n;
        if (limit > 8192 - total) limit = 8192 - total;
        n = linux_recv(fd, buffer, limit, 0);
        if (n == -4) continue; /* EINTR */
        if (n <= 0) return 0;
        total += (unsigned long)n;
        for (long i = 0; i < n; ++i) {
            char c = buffer[i];
            if (c == '\r') state = state == 2 ? 3 : 1;
            else if (c == '\n') {
                if (state == 3) return 1;
                state = state == 1 ? 2 : 0;
            } else state = 0;
        }
    }
    return 0;
}

static void send_response(int fd)
{
    unsigned long sent = 0;
    while (sent < sizeof(response) - 1) {
        long n = linux_send(fd, response + sent, sizeof(response) - 1 - sent,
                            LINUX_MSG_NOSIGNAL);
        if (n == -4) continue;
        if (n <= 0) return;
        sent += (unsigned long)n;
    }
}

int main_(void)
{
    int listener = (int)linux_socket(LINUX_AF_INET, LINUX_SOCK_STREAM, 0);
    int reuse = 1;
    if (listener < 0) {
        linux_write(2, "socket failed\n", sizeof("socket failed\n") - 1);
        return 1;
    }
    linux_setsockopt(listener, LINUX_SOL_SOCKET, LINUX_SO_REUSEADDR, &reuse, sizeof(reuse));
    address.sin_family = LINUX_AF_INET;
    address.sin_port = linux_htons(8080);
    address.sin_addr.s_addr = linux_htonl(LINUX_INADDR_LOOPBACK);
    if (linux_bind(listener, &address, sizeof(address)) != 0 ||
        linux_listen(listener, 8) != 0) {
        linux_write(2, "bind/listen failed\n", sizeof("bind/listen failed\n") - 1);
        linux_close(listener);
        return 1;
    }
    linux_write(2, "Listening on http://127.0.0.1:8080/\n",
                sizeof("Listening on http://127.0.0.1:8080/\n") - 1);
    for (;;) {
        int client = (int)linux_accept(listener, (void *)0, (linux_socklen_t *)0);
        if (client == -4) continue;
        if (client < 0) {
            linux_write(2, "accept failed\n", sizeof("accept failed\n") - 1);
            linux_close(listener);
            return 1;
        }
        if (read_headers(client)) send_response(client);
        linux_close(client);
    }
}
