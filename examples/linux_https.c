#include <string.h>

#include "https_tls.h"
#include "linux_syscall.h"
#include "https_target.h"

static br_ssl_client_context client;
static br_x509_minimal_context verifier;
static br_x509_decoder_context decoder;
static br_x509_trust_anchor trust;
static unsigned char dn[1024];
static unsigned char records[BR_SSL_BUFSIZE_MONO];
static unsigned char io_buf[512];
static size_t dn_size;

static int write_all(int fd, const void *data, size_t len)
{
    const unsigned char *p = data;
    while (len) {
        long n = linux_write(fd, p, len);
        if (n == -4) continue;
        if (n <= 0) return 0;
        p += n;
        len -= (size_t)n;
    }
    return 1;
}

static HttpsDebugX509 debug_x509;
static HttpsDebugCrypto debug_crypto;

static void debug_write(const void *ctx, const char *data, size_t len)
{
    (void)ctx;
#ifdef HTTPS_DEBUG_STDERR
    /* The syscall trace shares stderr. Assemble each diagnostic before the
       write so trace records cannot split its text and numeric fragments.
       The longest line lists all certificate subjects and the trust anchor. */
    static char line[(HTTPS_DEBUG_CHAIN_CERTS + 1) * (HTTPS_DEBUG_SUBJECT_CAP + 4) + 64];
    static size_t used;
    while (len) {
        size_t room = sizeof(line) - used;
        size_t n = len < room ? len : room;
        memcpy(line + used, data, n);
        used += n;
        data += n;
        len -= n;
        if (used == sizeof(line) || line[used - 1] == '\n') {
            write_all(2, line, used);
            used = 0;
        }
    }
#else
    write_all(1, data, len);
#endif
}

#define DEBUG(text) debug_write(NULL, text, sizeof(text) - 1)

static void debug_number(unsigned value)
{
    https_debug_write_number(debug_write, NULL, value);
}

static void store_dn(void *unused, const void *data, size_t len)
{
    (void)unused;
    if (len >= sizeof(dn) - dn_size) {
        dn_size = sizeof(dn);
        return;
    }
    memcpy(dn + dn_size, data, len);
    dn_size += len;
}

static int receive(void *ctx, unsigned char *data, size_t len)
{
    int fd = *(const int *)ctx;
    long n;
    DEBUG("https: TLS read request ");
    debug_number((unsigned)len);
    DEBUG(" bytes\n");
    do { n = linux_read(fd, data, len); } while (n == -4);
    if (n > 0) {
        DEBUG("https: TLS received ");
        debug_number((unsigned)n);
        DEBUG(" bytes, first byte ");
        debug_number((unsigned)data[0]);
        DEBUG("\n");
    } else {
        DEBUG("https: TLS receive failed\n");
    }
    return n > 0 ? (int)n : -1;
}

static int send_record(void *ctx, const unsigned char *data, size_t len)
{
    int fd = *(const int *)ctx;
    long n;
    DEBUG("https: TLS send ");
    debug_number((unsigned)len);
    DEBUG(" bytes\n");
    do { n = linux_send(fd, data, len, LINUX_MSG_NOSIGNAL); } while (n == -4);
    if (n <= 0) DEBUG("https: TLS send failed\n");
    return n > 0 ? (int)n : -1;
}

static int header_is(const char *label, size_t len)
{
    for (size_t i = 0; i < len; ++i) {
        unsigned c = io_buf[i];
        if (c >= 'A' && c <= 'Z') c += 'a' - 'A';
        if (c != (unsigned char)label[i]) return 0;
    }
    return 1;
}

static int copy_response(br_sslio_context *io)
{
    /* Print status and headers verbatim. A length, when present, lets us
       distinguish a complete response from an unexpected socket EOF. */
    unsigned long length = 0;
    int sized = 0, first = 1, status = 0, n;
    do {
        size_t i = 0;
        do {
            if (i == sizeof(io_buf) || br_sslio_read(io, io_buf + i, 1) != 1) return 0;
        } while (io_buf[i++] != '\n');
        if (i < 2 || io_buf[i - 2] != '\r') return 0;
        if (first) {
            if (i < 14 || memcmp(io_buf, "HTTP/1.", 7) != 0 || io_buf[7] > '1' ||
                io_buf[7] < '0' || io_buf[8] != ' ' || io_buf[9] < '1' || io_buf[9] > '5' ||
                io_buf[10] < '0' || io_buf[10] > '9' || io_buf[11] < '0' || io_buf[11] > '9') return 0;
            status = (io_buf[9] - '0') * 100 + (io_buf[10] - '0') * 10 + io_buf[11] - '0';
            if (status == 101) return 0;
            first = 0;
        } else {
            static const char label[] = "content-length:";
            static const char transfer[] = "transfer-encoding:";
            if (i >= sizeof(transfer) && header_is(transfer, sizeof(transfer) - 1)) return 0;
            if (i >= sizeof(label) && header_is(label, sizeof(label) - 1)) {
                size_t j = sizeof(label) - 1;
                unsigned long value = 0;
                while (io_buf[j] == ' ' || io_buf[j] == '\t') ++j;
                if (io_buf[j] < '0' || io_buf[j] > '9') return 0;
                while (io_buf[j] >= '0' && io_buf[j] <= '9') {
                    unsigned digit = io_buf[j++] - '0';
                    if (value > (0xffffffffUL - digit) / 10) return 0;
                    value = value * 10 + digit;
                }
                while (io_buf[j] == ' ' || io_buf[j] == '\t') ++j;
                if (j != i - 2 || (sized && length != value)) return 0;
                length = value;
                sized = 1;
            }
        }
        if (!write_all(1, io_buf, i)) return 0;
        if (i == 2) {
            if (status >= 200) break;
            first = 1;
            sized = 0;
        }
    } while (1);

    if (status == 204 || status == 304) return 1;

    while (!sized || length) {
        size_t want = sized && length < sizeof(io_buf) ? length : sizeof(io_buf);
        n = br_sslio_read(io, io_buf, want);
        if (n <= 0) {
            return !sized && br_ssl_engine_current_state(&client.eng) == BR_SSL_CLOSED &&
                   br_ssl_engine_last_error(&client.eng) == 0;
        }
        if (!write_all(1, io_buf, n)) return 0;
        if (sized) length -= (unsigned)n;
    }
    return 1;
}

int main_(void)
{
    static const struct linux_sockaddr_in endpoint = {
        LINUX_AF_INET, HTTPS_PORT_BE, {HTTPS_IP_BE}, {0}
    };
    static unsigned char seed[32];
    static struct linux_timespec now;
    const br_x509_pkey *key;
    br_sslio_context io;
    int fd, ok;

    DEBUG("https: decoding trust anchor\n");
    br_x509_decoder_init(&decoder, store_dn, NULL);
    br_x509_decoder_push(&decoder, https_ca_der, sizeof(https_ca_der));
    key = br_x509_decoder_get_pkey(&decoder);
    if (!key || !br_x509_decoder_isCA(&decoder) || !dn_size || dn_size == sizeof(dn)) {
        DEBUG("https: invalid CA certificate\n");
        return 2;
    }
    DEBUG("https: trust anchor ready\n");
    trust.dn.data = dn;
    trust.dn.len = dn_size;
    trust.flags = BR_X509_TA_CA;
    trust.pkey = *key;
    https_debug_write_anchor(debug_write, 0, dn, dn_size, &trust.pkey);
    if (linux_clock_gettime(LINUX_CLOCK_REALTIME, &now) != 0 || now.tv_sec < 0 ||
        linux_getrandom(seed, sizeof(seed), 0) != sizeof(seed)) {
        DEBUG("https: clock or random source failed\n");
        return 3;
    }
    DEBUG("https: clock and random ready\n");

    DEBUG("https: creating socket\n");
    fd = (int)linux_socket(LINUX_AF_INET, LINUX_SOCK_STREAM, 0);
    if (fd < 0) {
        DEBUG("https: socket creation failed\n");
        return 4;
    }
    DEBUG("https: connecting\n");
    if (linux_connect(fd, &endpoint, sizeof(endpoint)) != 0) {
        DEBUG("https: connect failed\n");
        linux_close(fd);
        return 4;
    }
    DEBUG("https: connected\n");
    configure_tls(&client, &verifier, &trust);
    configure_debug_x509(&debug_x509, &verifier, debug_write, 0);
    configure_debug_crypto(&debug_crypto, &client, &verifier, debug_write, 0);
    br_ssl_engine_set_x509(&client.eng, &debug_x509.vtable);
    br_x509_minimal_set_time(&verifier, (uint32_t)now.tv_sec / 86400u + 719528u,
                            (uint32_t)now.tv_sec % 86400u);
    br_ssl_engine_set_buffer(&client.eng, records, sizeof(records), 0);
    br_ssl_engine_inject_entropy(&client.eng, seed, sizeof(seed));
    ok = br_ssl_client_reset(&client, HTTPS_HOST, 0);
    if (ok) {
        DEBUG("https: TLS session ready\n");
        br_sslio_init(&io, &client.eng, receive, &fd, send_record, &fd);
        DEBUG("https: writing HTTP request to TLS buffer\n");
        ok = br_sslio_write_all(&io, HTTPS_REQUEST, sizeof(HTTPS_REQUEST) - 1) == 0;
        if (ok) {
            DEBUG("https: flushing TLS handshake and request\n");
            ok = br_sslio_flush(&io) == 0;
        }
        if (ok) {
            DEBUG("https: TLS handshake complete, request sent\n");
            ok = copy_response(&io);
            if (ok) {
#ifndef HTTPS_DEBUG_STDERR
                DEBUG("\n");
#endif
                DEBUG("https: response complete\n");
                https_debug_write_chain(&debug_x509, dn, dn_size);
            } else {
                DEBUG("https: response parsing or transfer failed, BearSSL error ");
            }
        } else {
            DEBUG("https: TLS handshake or request failed, BearSSL error ");
        }
        if (!ok) {
            DEBUG("https: TLS engine state ");
            debug_number(br_ssl_engine_current_state(&client.eng));
            DEBUG(", BearSSL error ");
            debug_number((unsigned)br_ssl_engine_last_error(&client.eng));
            DEBUG("\n");
        }
    } else {
        DEBUG("https: TLS reset failed, BearSSL error ");
        debug_number((unsigned)br_ssl_engine_last_error(&client.eng));
        DEBUG("\n");
    }
    linux_close(fd);
    if (!ok) {
        static const char error[] = "HTTPS handshake or response failed\n";
        write_all(2, error, sizeof(error) - 1);
    }
    return ok ? 0 : 5;
}
