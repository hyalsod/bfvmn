#ifndef BFVMN_HTTPS_TLS_H
#define BFVMN_HTTPS_TLS_H

#include <string.h>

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
    char *buf;
    size_t len;
    size_t cap;
} HttpsText;

static void https_text_put(HttpsText *out, const char *data, size_t len)
{
    if (out->len + 1 >= out->cap) return;
    size_t room = out->cap - out->len - 1;
    if (len > room) len = room;
    memcpy(out->buf + out->len, data, len);
    out->len += len;
    out->buf[out->len] = 0;
}

static void https_text_put_number(HttpsText *out, unsigned value)
{
    char digits[10];
    size_t pos = sizeof(digits);
    do {
        digits[--pos] = (char)('0' + value % 10u);
        value /= 10u;
    } while (value);
    https_text_put(out, digits + pos, sizeof(digits) - pos);
}

static int https_der_read(const unsigned char **cursor, const unsigned char *end,
                          unsigned char *tag, const unsigned char **value,
                          size_t *length)
{
    const unsigned char *p = *cursor;
    size_t len;
    unsigned count;
    if (p >= end) return 0;
    *tag = *p++;
    if (p >= end) return 0;
    len = *p++;
    if (len & 0x80) {
        count = (unsigned)(len & 0x7F);
        if (count == 0 || count > 4 || (size_t)(end - p) < count) return 0;
        len = 0;
        while (count--) len = (len << 8) | *p++;
    }
    if (len > (size_t)(end - p)) return 0;
    *value = p;
    *length = len;
    *cursor = p + len;
    return 1;
}

static void https_text_put_oid(HttpsText *out, const unsigned char *oid, size_t len)
{
    static const struct {
        unsigned char len;
        unsigned char bytes[9];
        const char *name;
    } names[] = {
        { 3, {0x55, 0x04, 0x03}, "CN" },
        { 3, {0x55, 0x04, 0x06}, "C" },
        { 3, {0x55, 0x04, 0x07}, "L" },
        { 3, {0x55, 0x04, 0x08}, "ST" },
        { 3, {0x55, 0x04, 0x0A}, "O" },
        { 3, {0x55, 0x04, 0x0B}, "OU" },
        { 9, {0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x09, 0x01}, "emailAddress" },
    };
    unsigned first, arc, acc = 0;
    size_t i;
    for (i = 0; i < sizeof(names) / sizeof(names[0]); ++i) {
        if (len == names[i].len && memcmp(oid, names[i].bytes, len) == 0) {
            https_text_put(out, names[i].name, strlen(names[i].name));
            return;
        }
    }
    if (len == 0) return;
    first = oid[0];
    arc = first < 40 ? 0 : (first < 80 ? 1 : 2);
    https_text_put_number(out, arc);
    https_text_put(out, ".", 1);
    https_text_put_number(out, first - arc * 40);
    for (i = 1; i < len; ++i) {
        acc = (acc << 7) | (oid[i] & 0x7F);
        if (!(oid[i] & 0x80)) {
            https_text_put(out, ".", 1);
            https_text_put_number(out, acc);
            acc = 0;
        }
    }
}

/* Format a DER-encoded X.500 Name as comma-separated "shortOID=value" pairs. */
static void https_format_dn(HttpsText *out, const unsigned char *der, size_t len)
{
    const unsigned char *p = der, *end = der + len;
    const unsigned char *sequence, *rdn_set, *atv, *oid, *value;
    size_t sequence_len, set_len, atv_len, oid_len, value_len;
    unsigned char tag;
    int first = 1;
    if (!https_der_read(&p, end, &tag, &sequence, &sequence_len) || tag != 0x30) {
        https_text_put(out, "?", 1);
        return;
    }
    const unsigned char *q = sequence, *qend = sequence + sequence_len;
    while (q < qend) {
        if (!https_der_read(&q, qend, &tag, &rdn_set, &set_len) || tag != 0x31) break;
        const unsigned char *r = rdn_set, *rend = rdn_set + set_len;
        while (r < rend) {
            if (!https_der_read(&r, rend, &tag, &atv, &atv_len) || tag != 0x30) break;
            const unsigned char *s = atv, *send = atv + atv_len;
            if (!https_der_read(&s, send, &tag, &oid, &oid_len) || tag != 0x06) break;
            if (!https_der_read(&s, send, &tag, &value, &value_len)) break;
            if (!first) https_text_put(out, ", ", 2);
            first = 0;
            https_text_put_oid(out, oid, oid_len);
            https_text_put(out, "=", 1);
            if (tag == 0x0C || tag == 0x13 || tag == 0x14 || tag == 0x16) {
                https_text_put(out, (const char *)value, value_len);
            } else {
                https_text_put(out, "?", 1);
            }
        }
    }
    if (first) https_text_put(out, "?", 1);
}

static void https_format_pkey(HttpsText *out, const br_x509_pkey *key)
{
    if (key == NULL) {
        https_text_put(out, "none", 4);
        return;
    }
    if (key->key_type == BR_KEYTYPE_RSA) {
        https_text_put(out, "RSA ", 4);
        https_text_put_number(out, (unsigned)key->key.rsa.nlen * 8u);
    } else if (key->key_type == BR_KEYTYPE_EC) {
        https_text_put(out, "EC ", 3);
        if (key->key.ec.curve == BR_EC_secp256r1) {
            https_text_put(out, "P-256", 5);
        } else if (key->key.ec.curve == BR_EC_secp384r1) {
            https_text_put(out, "P-384", 5);
        } else if (key->key.ec.curve == BR_EC_secp521r1) {
            https_text_put(out, "P-521", 5);
        } else {
            https_text_put_number(out, (unsigned)key->key.ec.curve);
        }
    } else {
        https_text_put(out, "type ", 5);
        https_text_put_number(out, (unsigned)key->key_type);
    }
}

#define HTTPS_DEBUG_CHAIN_CERTS 4
#define HTTPS_DEBUG_SUBJECT_CAP 160

typedef struct {
    const br_x509_class *vtable;
    const br_x509_class **inner;
    https_debug_write write;
    const void *write_ctx;
    unsigned cert_number;
    unsigned cert_received;
    br_x509_decoder_context decoder;
    unsigned char cert_dn[512];
    size_t cert_dn_len;
    unsigned cert_dn_overflow;
    char subjects[HTTPS_DEBUG_CHAIN_CERTS][HTTPS_DEBUG_SUBJECT_CAP];
    unsigned subject_count;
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

static void https_debug_store_dn(void *ctx, const void *data, size_t len)
{
    HttpsDebugX509 *self = (HttpsDebugX509 *)ctx;
    if (self->cert_dn_overflow) return;
    if (len > sizeof(self->cert_dn) - self->cert_dn_len) {
        self->cert_dn_overflow = 1;
        return;
    }
    memcpy(self->cert_dn + self->cert_dn_len, data, len);
    self->cert_dn_len += len;
}

static void https_debug_start_chain(const br_x509_class **ctx, const char *server_name)
{
    HttpsDebugX509 *self = (HttpsDebugX509 *)ctx;
    self->cert_number = 0;
    self->subject_count = 0;
    HTTPS_DEBUG_TEXT(self, "https: certificate chain validation started\n");
    (*self->inner)->start_chain(self->inner, server_name);
}

static void https_debug_start_cert(const br_x509_class **ctx, uint32_t length)
{
    HttpsDebugX509 *self = (HttpsDebugX509 *)ctx;
    ++self->cert_number;
    self->cert_received = 0;
    self->cert_dn_len = 0;
    self->cert_dn_overflow = 0;
    br_x509_decoder_init(&self->decoder, https_debug_store_dn, self);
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
    br_x509_decoder_push(&self->decoder, buf, len);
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
    char subject[HTTPS_DEBUG_SUBJECT_CAP];
    char line[HTTPS_DEBUG_SUBJECT_CAP + 64];
    HttpsText subject_text = { subject, 0, sizeof(subject) };
    HttpsText line_text = { line, 0, sizeof(line) };
    const br_x509_pkey *key;
    int is_ca;

    subject[0] = 0;
    line[0] = 0;
    HTTPS_DEBUG_TEXT(self, "https: certificate ");
    https_debug_number(self, self->cert_number);
    HTTPS_DEBUG_TEXT(self, " decoded\n");
    (*self->inner)->end_cert(self->inner);

    if (self->cert_dn_overflow || self->cert_dn_len == 0) {
        https_text_put(&subject_text, "?", 1);
    } else {
        https_format_dn(&subject_text, self->cert_dn, self->cert_dn_len);
    }
    if (self->subject_count < HTTPS_DEBUG_CHAIN_CERTS) {
        memcpy(self->subjects[self->subject_count], subject, subject_text.len + 1);
        ++self->subject_count;
    }
    key = br_x509_decoder_get_pkey(&self->decoder);
    is_ca = br_x509_decoder_isCA(&self->decoder);
    https_text_put(&line_text, "https: certificate ", sizeof("https: certificate ") - 1);
    https_text_put_number(&line_text, self->cert_number);
    https_text_put(&line_text, " subject ", sizeof(" subject ") - 1);
    https_text_put(&line_text, subject, subject_text.len);
    https_text_put(&line_text, ", key ", sizeof(", key ") - 1);
    https_format_pkey(&line_text, key);
    https_text_put(&line_text, is_ca ? ", CA yes\n" : ", CA no\n", is_ca ? 9 : 8);
    https_debug_write_text(self->write, self->write_ctx, line, line_text.len);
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
    debug->cert_dn_len = 0;
    debug->cert_dn_overflow = 0;
    debug->subject_count = 0;
}

static void https_debug_write_anchor(https_debug_write write, const void *write_ctx,
                                     const unsigned char *dn, size_t dn_len,
                                     const br_x509_pkey *key)
{
    char line[HTTPS_DEBUG_SUBJECT_CAP + 64];
    HttpsText out = { line, 0, sizeof(line) };
    line[0] = 0;
    https_text_put(&out, "https: trust anchor subject ",
                   sizeof("https: trust anchor subject ") - 1);
    if (dn != NULL && dn_len != 0) {
        https_format_dn(&out, dn, dn_len);
    } else {
        https_text_put(&out, "?", 1);
    }
    https_text_put(&out, ", key ", sizeof(", key ") - 1);
    https_format_pkey(&out, key);
    https_text_put(&out, "\n", 1);
    https_debug_write_text(write, write_ctx, line, out.len);
}

static void https_debug_write_chain(const HttpsDebugX509 *self,
                                    const unsigned char *anchor_dn, size_t anchor_len)
{
    char anchor[HTTPS_DEBUG_SUBJECT_CAP];
    HttpsText anchor_text = { anchor, 0, sizeof(anchor) };
    unsigned i;
    anchor[0] = 0;
    https_debug_write_text(self->write, self->write_ctx, "https: trust chain: ",
                           sizeof("https: trust chain: ") - 1);
    for (i = 0; i < self->subject_count; ++i) {
        if (i) https_debug_write_text(self->write, self->write_ctx, " -> ", 4);
        https_debug_write_text(self->write, self->write_ctx,
                               self->subjects[i], strlen(self->subjects[i]));
    }
    if (anchor_dn != NULL && anchor_len != 0) {
        if (self->subject_count) {
            https_debug_write_text(self->write, self->write_ctx, " -> ", 4);
        }
        https_format_dn(&anchor_text, anchor_dn, anchor_len);
        https_debug_write_text(self->write, self->write_ctx, anchor, anchor_text.len);
        https_debug_write_text(self->write, self->write_ctx, " (trust anchor)\n",
                               sizeof(" (trust anchor)\n") - 1);
    } else {
        https_debug_write_text(self->write, self->write_ctx, "\n", 1);
    }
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
