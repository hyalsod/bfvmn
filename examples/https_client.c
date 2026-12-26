/* Build with build_https.py. The TCP socket and all HTTP I/O are explicit. */
#ifndef _WIN32
#define _POSIX_C_SOURCE 200809L
#include <netdb.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>
typedef int Socket;
#define INVALID_SOCKET (-1)
#define closesocket close
#else
#include <winsock2.h>
#include <ws2tcpip.h>
#include <fcntl.h>
#include <io.h>
typedef SOCKET Socket;
#endif

#include <ctype.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "https_tls.h"

static br_x509_decoder_context ca_decoder;
static unsigned char ca_dn[1024];
static size_t ca_dn_len;

static void debug_write(const void *ctx, const char *data, size_t len)
{
    (void)ctx;
    fwrite(data, 1, len, stderr);
}

static void append_dn(void *unused, const void *data, size_t len)
{
    (void)unused;
    if (len > sizeof(ca_dn) - ca_dn_len) {
        ca_dn_len = sizeof(ca_dn);
        return;
    }
    memcpy(ca_dn + ca_dn_len, data, len);
    ca_dn_len += len;
}

static int load_ca(const char *path, br_x509_trust_anchor *ca)
{
    unsigned char buf[1024];
    FILE *f = fopen(path, "rb");
    const br_x509_pkey *key;
    size_t n;
    int failed;
    if (!f) return 0;

    br_x509_decoder_init(&ca_decoder, append_dn, NULL);
    while ((n = fread(buf, 1, sizeof(buf), f)) != 0) {
        br_x509_decoder_push(&ca_decoder, buf, n);
    }
    failed = ferror(f);
    fclose(f);
    key = br_x509_decoder_get_pkey(&ca_decoder);
    if (failed || !key || !br_x509_decoder_isCA(&ca_decoder) ||
        !ca_dn_len || ca_dn_len == sizeof(ca_dn)) return 0;
    ca->dn.data = ca_dn;
    ca->dn.len = ca_dn_len;
    ca->flags = BR_X509_TA_CA;
    ca->pkey = *key;
    return 1;
}

static Socket tcp_connect(const char *host, const char *port)
{
    struct addrinfo hints = {0}, *list, *p;
    Socket fd = INVALID_SOCKET;
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    hints.ai_flags = AI_NUMERICSERV;
    if (getaddrinfo(host, port, &hints, &list) != 0) return fd;
    for (p = list; p; p = p->ai_next) {
        fd = socket(p->ai_family, p->ai_socktype, p->ai_protocol);
        if (fd == INVALID_SOCKET) continue;
        if (connect(fd, p->ai_addr, (int)p->ai_addrlen) == 0) {
#ifdef _WIN32
            const DWORD timeout = 15000;
#else
            const struct timeval timeout = {15, 0};
#endif
            setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, (const char *)&timeout, sizeof(timeout));
            setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, (const char *)&timeout, sizeof(timeout));
            break;
        }
        closesocket(fd);
        fd = INVALID_SOCKET;
    }
    freeaddrinfo(list);
    return fd;
}

static int tcp_read(void *ctx, unsigned char *buf, size_t len)
{
    int n;
    do {
        n = recv(*(Socket *)ctx, (char *)buf, (int)len, 0);
#ifdef _WIN32
    } while (n < 0 && WSAGetLastError() == WSAEINTR);
#else
    } while (n < 0 && errno == EINTR);
#endif
    return n > 0 ? n : -1;
}

static int tcp_write(void *ctx, const unsigned char *buf, size_t len)
{
    int n;
    int flags = 0;
#ifdef MSG_NOSIGNAL
    flags = MSG_NOSIGNAL;
#endif
    do {
        n = send(*(Socket *)ctx, (const char *)buf, (int)len, flags);
#ifdef _WIN32
    } while (n < 0 && WSAGetLastError() == WSAEINTR);
#else
    } while (n < 0 && errno == EINTR);
#endif
    return n > 0 ? n : -1;
}

static int http_line(br_sslio_context *io, char *buf, size_t capacity)
{
    size_t len = 0;
    do {
        if (len == capacity - 1 || br_sslio_read(io, buf + len, 1) != 1) return -1;
    } while (buf[len++] != '\n');
    if (len < 2 || buf[len - 2] != '\r' || memchr(buf, 0, len)) return -1;
    buf[len] = '\0';
    return (int)len;
}

static int header_is(const char *line, const char *name)
{
    while (*name && tolower((unsigned char)*line) == *name) {
        ++line;
        ++name;
    }
    return *name == '\0';
}

static int copy_response(br_sslio_context *io, br_ssl_engine_context *engine)
{
    char buf[8192];
    uint64_t remaining = 0;
    int len, status, sized;
    do {
        sized = 0;
        len = http_line(io, buf, sizeof(buf));
        if (len < 14 || (memcmp(buf, "HTTP/1.0 ", 9) && memcmp(buf, "HTTP/1.1 ", 9)) ||
            !isdigit((unsigned char)buf[9]) || !isdigit((unsigned char)buf[10]) ||
            !isdigit((unsigned char)buf[11]) || (buf[12] != ' ' && buf[12] != '\r')) return 0;
        status = (buf[9] - '0') * 100 + (buf[10] - '0') * 10 + (buf[11] - '0');
        if (status < 100 || fwrite(buf, 1, (size_t)len, stdout) != (size_t)len) return 0;
        while ((len = http_line(io, buf, sizeof(buf))) > 2) {
            if (header_is(buf, "transfer-encoding:")) return 0;
            if (header_is(buf, "content-length:")) {
                const char *value = buf + 15;
                char *end;
                uint64_t n;
                while (*value == ' ' || *value == '\t') ++value;
                errno = 0;
                n = strtoull(value, &end, 10);
                if (!isdigit((unsigned char)*value) || errno || (sized && remaining != n)) return 0;
                while (*end == ' ' || *end == '\t') ++end;
                if (strcmp(end, "\r\n") != 0) return 0;
                remaining = n;
                sized = 1;
            }
            if (fwrite(buf, 1, (size_t)len, stdout) != (size_t)len) return 0;
        }
        if (len != 2 || fwrite(buf, 1, 2, stdout) != 2) return 0;
    } while (status < 200 && status != 101);

    if (status == 101) return 0;
    if (status == 204 || status == 304) return 1;
    while (!sized || remaining) {
        size_t want = sized && remaining < sizeof(buf) ? (size_t)remaining : sizeof(buf);
        int n = br_sslio_read(io, buf, want);
        if (n <= 0) {
            return !sized && br_ssl_engine_current_state(engine) == BR_SSL_CLOSED &&
                   br_ssl_engine_last_error(engine) == 0;
        }
        if (fwrite(buf, 1, (size_t)n, stdout) != (size_t)n) return 0;
        if (sized) remaining -= (size_t)n;
    }
    return 1;
}

static int https_get(const char *host, const char *port, const char *target,
                     const br_x509_trust_anchor *ca)
{
    unsigned char records[BR_SSL_BUFSIZE_MONO];
    br_ssl_client_context client;
    br_x509_minimal_context verifier;
    HttpsDebugX509 debug_x509;
    HttpsDebugCrypto debug_crypto;
    br_sslio_context io;
    char request[4096];
    Socket fd;
    int ok, n;
    time_t now = time(NULL);
    if (now < 0) return 0;
    n = snprintf(request, sizeof(request), "GET %s HTTP/1.0\r\nHost: %s:%s\r\n"
                 "Connection: close\r\n\r\n", target, host, port);
    if (n < 0 || (size_t)n >= sizeof(request)) return 0;
    fd = tcp_connect(host, port);
    if (fd == INVALID_SOCKET) {
        fprintf(stderr, "TCP connection failed: %s:%s\n", host, port);
        return 0;
    }

    configure_tls(&client, &verifier, ca);
    configure_debug_x509(&debug_x509, &verifier, debug_write, NULL);
    configure_debug_crypto(&debug_crypto, &client, &verifier, debug_write, NULL);
    https_debug_write_anchor(debug_write, NULL, ca->dn.data, ca->dn.len, &ca->pkey);
    br_ssl_engine_set_x509(&client.eng, &debug_x509.vtable);
    br_x509_minimal_set_time(&verifier, (uint32_t)(now / 86400) + 719528u,
                            (uint32_t)(now % 86400));
    br_ssl_engine_set_buffer(&client.eng, records, sizeof(records), 0);
    ok = br_ssl_client_reset(&client, host, 0);
    if (ok) {
        br_sslio_init(&io, &client.eng, tcp_read, &fd, tcp_write, &fd);
        ok = br_sslio_write_all(&io, request, (size_t)n) == 0 &&
             br_sslio_flush(&io) == 0 && copy_response(&io, &client.eng) &&
             fflush(stdout) == 0;
        if (ok) {
            https_debug_write_chain(&debug_x509, ca->dn.data, ca->dn.len);
        }
    }
    closesocket(fd);
    if (!ok) fprintf(stderr, "HTTPS transfer failed (BearSSL error %d)\n",
                     br_ssl_engine_last_error(&client.eng));
    return ok;
}

int main(int argc, char **argv)
{
    br_x509_trust_anchor ca;
    const char *port;
    int ok;
    if ((argc != 4 && argc != 5) || !argv[1][0] ||
        argv[1][strspn(argv[1], "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.-")] ||
        argv[2][0] != '/' || strpbrk(argv[2], " #\t\r\n")) {
        fputs("Usage: https_client HOST /PATH CA.der [PORT]\n", stderr);
        return 2;
    }
    for (const unsigned char *p = (const unsigned char *)argv[2]; *p; ++p) {
        if (*p < 33 || *p > 126) return 2;
    }
    port = argc == 5 ? argv[4] : "443";
    if (!*port || port[strspn(port, "0123456789")] || strlen(port) > 5 ||
        strtoul(port, NULL, 10) == 0 || strtoul(port, NULL, 10) > 65535) {
        fputs("Invalid TCP port\n", stderr);
        return 2;
    }
    if (!load_ca(argv[3], &ca)) {
        fputs("Expected one trusted DER CA certificate\n", stderr);
        return 2;
    }
#ifdef _WIN32
    WSADATA data;
    if (WSAStartup(MAKEWORD(2, 2), &data) != 0) return 1;
    _setmode(_fileno(stdout), _O_BINARY);
#endif
    ok = https_get(argv[1], port, argv[2], &ca);
#ifdef _WIN32
    WSACleanup();
#endif
    return ok ? 0 : 1;
}
