#ifndef BFVMN_HTTPS_TLS_H
#define BFVMN_HTTPS_TLS_H

#include "bearssl.h"
#include "https_rsa_debug.h"

#ifndef HTTPS_RSA_PROGRESS_INTERVAL
#define HTTPS_RSA_PROGRESS_INTERVAL 1
#endif

typedef void (*https_debug_write)(const void *ctx, const char *data, size_t len);

static void https_debug_write_text(https_debug_write write, const void *ctx,
                                   const char *text, size_t len)
{
    if (write) write(ctx, text, len);
}

static void https_debug_write_number(https_debug_write write, const void *ctx,
                                     unsigned value)
{
    char digits[10];
    size_t pos = sizeof(digits);
    do {
        digits[--pos] = (char)('0' + value % 10u);
        value /= 10u;
    } while (value);
    https_debug_write_text(write, ctx, digits + pos, sizeof(digits) - pos);
}

typedef struct {
    const br_x509_class *vtable;
    const br_x509_class **inner;
    https_debug_write write;
    const void *write_ctx;
    unsigned cert_number;
    unsigned cert_received;
} HttpsDebugX509;

#define HTTPS_DEBUG_TEXT(self, text) \
    https_debug_text((self), (text), sizeof(text) - 1)

static void https_debug_text(const HttpsDebugX509 *self, const char *text, size_t len)
{
    https_debug_write_text(self->write, self->write_ctx, text, len);
}

static void https_debug_number(const HttpsDebugX509 *self, unsigned value)
{
    char digits[10];
    size_t pos = sizeof(digits);
    do {
        digits[--pos] = (char)('0' + value % 10u);
        value /= 10u;
    } while (value);
    https_debug_text(self, digits + pos, sizeof(digits) - pos);
}

static void https_debug_start_chain(const br_x509_class **ctx, const char *server_name)
{
    HttpsDebugX509 *self = (HttpsDebugX509 *)ctx;
    self->cert_number = 0;
    HTTPS_DEBUG_TEXT(self, "https: certificate chain validation started\n");
    (*self->inner)->start_chain(self->inner, server_name);
}

static void https_debug_start_cert(const br_x509_class **ctx, uint32_t length)
{
    HttpsDebugX509 *self = (HttpsDebugX509 *)ctx;
    ++self->cert_number;
    self->cert_received = 0;
    HTTPS_DEBUG_TEXT(self, "https: certificate ");
    https_debug_number(self, self->cert_number);
    HTTPS_DEBUG_TEXT(self, " started, ");
    https_debug_number(self, length);
    HTTPS_DEBUG_TEXT(self, " bytes\n");
    (*self->inner)->start_cert(self->inner, length);
}

static void https_debug_append(const br_x509_class **ctx, const unsigned char *buf,
                               size_t len)
{
    HttpsDebugX509 *self = (HttpsDebugX509 *)ctx;
    self->cert_received += (unsigned)len;
    HTTPS_DEBUG_TEXT(self, "https: certificate ");
    https_debug_number(self, self->cert_number);
    HTTPS_DEBUG_TEXT(self, " received ");
    https_debug_number(self, (unsigned)len);
    HTTPS_DEBUG_TEXT(self, " bytes (total ");
    https_debug_number(self, self->cert_received);
    HTTPS_DEBUG_TEXT(self, ")\n");
    (*self->inner)->append(self->inner, buf, len);
}

static void https_debug_end_cert(const br_x509_class **ctx)
{
    HttpsDebugX509 *self = (HttpsDebugX509 *)ctx;
    HTTPS_DEBUG_TEXT(self, "https: certificate ");
    https_debug_number(self, self->cert_number);
    HTTPS_DEBUG_TEXT(self, " decoded\n");
    (*self->inner)->end_cert(self->inner);
}

static unsigned https_debug_end_chain(const br_x509_class **ctx)
{
    HttpsDebugX509 *self = (HttpsDebugX509 *)ctx;
    HTTPS_DEBUG_TEXT(self, "https: certificate chain final check start\n");
    unsigned status = (*self->inner)->end_chain(self->inner);
    HTTPS_DEBUG_TEXT(self, "https: certificate chain final check finish, status ");
    https_debug_number(self, status);
    HTTPS_DEBUG_TEXT(self, "\n");
    return status;
}

static const br_x509_pkey *https_debug_get_pkey(const br_x509_class *const *ctx,
                                                unsigned *usages)
{
    HttpsDebugX509 *self = (HttpsDebugX509 *)ctx;
    const br_x509_pkey *key = (*self->inner)->get_pkey(self->inner, usages);
    HTTPS_DEBUG_TEXT(self, "https: certificate public key requested\n");
    return key;
}

static const br_x509_class https_debug_x509_vtable = {
    sizeof(HttpsDebugX509),
    https_debug_start_chain,
    https_debug_start_cert,
    https_debug_append,
    https_debug_end_cert,
    https_debug_end_chain,
    https_debug_get_pkey,
};

static void configure_debug_x509(HttpsDebugX509 *debug,
                                 br_x509_minimal_context *verifier,
                                 https_debug_write write, const void *write_ctx)
{
    debug->vtable = &https_debug_x509_vtable;
    debug->inner = &verifier->vtable;
    debug->write = write;
    debug->write_ctx = write_ctx;
    debug->cert_number = 0;
    debug->cert_received = 0;
}

typedef struct {
    br_rsa_pkcs1_vrfy rsa;
    br_ecdsa_vrfy ecdsa;
    const br_ec_impl *ec;
    br_ec_impl debug_ec;
    https_debug_write write;
    const void *write_ctx;
} HttpsDebugCrypto;

#define HTTPS_CRYPTO_TEXT(self, text) \
    https_debug_write_text((self)->write, (self)->write_ctx, \
                           (text), sizeof(text) - 1)

static HttpsDebugCrypto *https_debug_crypto;

static uint32_t https_debug_rsa_vrfy(const unsigned char *x, size_t xlen,
                                     const unsigned char *hash_oid, size_t hash_len,
                                     const br_rsa_public_key *pk,
                                     unsigned char *hash_out)
{
    HttpsDebugCrypto *self = https_debug_crypto;
    uint32_t ok;
    HTTPS_CRYPTO_TEXT(self, "https: RSA signature verification start\n");
#if HTTPS_RSA_PROGRESS_INTERVAL > 0
    ok = https_rsa_i15_pkcs1_vrfy_progress(
        x, xlen, hash_oid, hash_len, pk, hash_out,
        HTTPS_RSA_PROGRESS_INTERVAL, self->write, self->write_ctx);
#else
    ok = self->rsa(x, xlen, hash_oid, hash_len, pk, hash_out);
#endif
    HTTPS_CRYPTO_TEXT(self, "https: RSA signature verification finish, ok ");
    https_debug_write_number(self->write, self->write_ctx, ok);
    HTTPS_CRYPTO_TEXT(self, "\n");
    return ok;
}

static uint32_t https_debug_ecdsa_vrfy(const br_ec_impl *impl,
                                       const void *hash, size_t hash_len,
                                       const br_ec_public_key *pk,
                                       const void *sig, size_t sig_len)
{
    HttpsDebugCrypto *self = https_debug_crypto;
    uint32_t ok;
    HTTPS_CRYPTO_TEXT(self, "https: ECDSA signature verification start\n");
    ok = self->ecdsa(impl, hash, hash_len, pk, sig, sig_len);
    HTTPS_CRYPTO_TEXT(self, "https: ECDSA signature verification finish, ok ");
    https_debug_write_number(self->write, self->write_ctx, ok);
    HTTPS_CRYPTO_TEXT(self, "\n");
    return ok;
}

static const unsigned char *https_debug_ec_generator(int curve, size_t *len)
{
    return https_debug_crypto->ec->generator(curve, len);
}

static const unsigned char *https_debug_ec_order(int curve, size_t *len)
{
    return https_debug_crypto->ec->order(curve, len);
}

static size_t https_debug_ec_xoff(int curve, size_t *len)
{
    return https_debug_crypto->ec->xoff(curve, len);
}

static uint32_t https_debug_ec_mul(unsigned char *point, size_t point_len,
                                   const unsigned char *scalar, size_t scalar_len,
                                   int curve)
{
    HttpsDebugCrypto *self = https_debug_crypto;
    uint32_t ok;
    HTTPS_CRYPTO_TEXT(self, "https: EC point multiplication start, curve ");
    https_debug_write_number(self->write, self->write_ctx, (unsigned)curve);
    HTTPS_CRYPTO_TEXT(self, ", point bytes ");
    https_debug_write_number(self->write, self->write_ctx, (unsigned)point_len);
    HTTPS_CRYPTO_TEXT(self, "\n");
    ok = self->ec->mul(point, point_len, scalar, scalar_len, curve);
    HTTPS_CRYPTO_TEXT(self, "https: EC point multiplication finish, ok ");
    https_debug_write_number(self->write, self->write_ctx, ok);
    HTTPS_CRYPTO_TEXT(self, "\n");
    return ok;
}

static size_t https_debug_ec_mulgen(unsigned char *point, const unsigned char *scalar,
                                    size_t scalar_len, int curve)
{
    HttpsDebugCrypto *self = https_debug_crypto;
    size_t len;
    HTTPS_CRYPTO_TEXT(self, "https: EC generator multiplication start, curve ");
    https_debug_write_number(self->write, self->write_ctx, (unsigned)curve);
    HTTPS_CRYPTO_TEXT(self, "\n");
    len = self->ec->mulgen(point, scalar, scalar_len, curve);
    HTTPS_CRYPTO_TEXT(self, "https: EC generator multiplication finish, point bytes ");
    https_debug_write_number(self->write, self->write_ctx, (unsigned)len);
    HTTPS_CRYPTO_TEXT(self, "\n");
    return len;
}

static uint32_t https_debug_ec_muladd(unsigned char *a, const unsigned char *b,
                                      size_t len, const unsigned char *x, size_t xlen,
                                      const unsigned char *y, size_t ylen, int curve)
{
    HttpsDebugCrypto *self = https_debug_crypto;
    uint32_t ok;
    HTTPS_CRYPTO_TEXT(self, "https: EC double-scalar multiplication start, curve ");
    https_debug_write_number(self->write, self->write_ctx, (unsigned)curve);
    HTTPS_CRYPTO_TEXT(self, "\n");
    ok = self->ec->muladd(a, b, len, x, xlen, y, ylen, curve);
    HTTPS_CRYPTO_TEXT(self, "https: EC double-scalar multiplication finish, ok ");
    https_debug_write_number(self->write, self->write_ctx, ok);
    HTTPS_CRYPTO_TEXT(self, "\n");
    return ok;
}

static void configure_debug_crypto(HttpsDebugCrypto *debug,
                                   br_ssl_client_context *client,
                                   br_x509_minimal_context *verifier,
                                   https_debug_write write, const void *write_ctx)
{
    debug->rsa = br_ssl_engine_get_rsavrfy(&client->eng);
    debug->ecdsa = br_ssl_engine_get_ecdsa(&client->eng);
    debug->ec = br_ssl_engine_get_ec(&client->eng);
    debug->debug_ec = *debug->ec;
    debug->debug_ec.generator = https_debug_ec_generator;
    debug->debug_ec.order = https_debug_ec_order;
    debug->debug_ec.xoff = https_debug_ec_xoff;
    debug->debug_ec.mul = https_debug_ec_mul;
    debug->debug_ec.mulgen = https_debug_ec_mulgen;
    debug->debug_ec.muladd = https_debug_ec_muladd;
    debug->write = write;
    debug->write_ctx = write_ctx;
    https_debug_crypto = debug;
    br_ssl_engine_set_rsavrfy(&client->eng, https_debug_rsa_vrfy);
    br_ssl_engine_set_ecdsa(&client->eng, https_debug_ecdsa_vrfy);
    br_ssl_engine_set_ec(&client->eng, &debug->debug_ec);
    br_x509_minimal_set_rsa(verifier, https_debug_rsa_vrfy);
    br_x509_minimal_set_ecdsa(verifier, &debug->debug_ec,
                             https_debug_ecdsa_vrfy);
}

static void configure_tls(br_ssl_client_context *client, br_x509_minimal_context *verifier,
                          const br_x509_trust_anchor *ca)
{
    static const uint16_t suites[] = {
        BR_TLS_ECDHE_ECDSA_WITH_CHACHA20_POLY1305_SHA256,
        BR_TLS_ECDHE_RSA_WITH_CHACHA20_POLY1305_SHA256,
        BR_TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256,
        BR_TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256,
    };
    static const br_hash_class *const hashes[] = {
        &br_sha1_vtable, &br_sha224_vtable, &br_sha256_vtable,
        &br_sha384_vtable, &br_sha512_vtable,
    };
    br_ssl_client_zero(client);
    br_ssl_engine_set_versions(&client->eng, BR_TLS12, BR_TLS12);
    br_ssl_engine_set_suites(&client->eng, suites, sizeof(suites) / sizeof(suites[0]));
    br_ssl_engine_set_prf_sha256(&client->eng, br_tls12_sha256_prf);
    br_ssl_engine_set_default_rsavrfy(&client->eng);
    br_ssl_engine_set_default_ecdsa(&client->eng);
    br_ssl_engine_set_default_aes_gcm(&client->eng);
    br_ssl_engine_set_default_chapol(&client->eng);

    br_x509_minimal_init(verifier, &br_sha256_vtable, ca, 1);
    br_x509_minimal_set_rsa(verifier, br_ssl_engine_get_rsavrfy(&client->eng));
    br_x509_minimal_set_ecdsa(verifier, br_ssl_engine_get_ec(&client->eng),
                             br_ssl_engine_get_ecdsa(&client->eng));
    for (int id = br_sha1_ID; id <= br_sha512_ID; ++id) {
        br_ssl_engine_set_hash(&client->eng, id, hashes[id - br_sha1_ID]);
        br_x509_minimal_set_hash(verifier, id, hashes[id - br_sha1_ID]);
    }
    br_ssl_engine_set_x509(&client->eng, &verifier->vtable);
}

#endif
