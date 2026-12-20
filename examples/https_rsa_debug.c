#include "https_rsa_debug.h"
#include "inner.h"

#define HTTPS_RSA_TLEN (4 * (2 + ((BR_MAX_RSA_SIZE + 14) / 15)))

static void https_rsa_put_text(char *buf, size_t *len, const char *text, size_t text_len)
{
    memcpy(buf + *len, text, text_len);
    *len += text_len;
}

static void https_rsa_put_number(char *buf, size_t *len, unsigned value)
{
    char digits[10];
    size_t pos = sizeof(digits);
    do {
        digits[--pos] = (char)('0' + value % 10u);
        value /= 10u;
    } while (value);
    https_rsa_put_text(buf, len, digits + pos, sizeof(digits) - pos);
}

static void https_rsa_progress_start(https_rsa_progress_write write, const void *ctx,
                                     unsigned windows, unsigned window_bits)
{
    char line[96];
    size_t len = 0;
    https_rsa_put_text(line, &len, "https: RSA exponentiation start, ",
                       sizeof("https: RSA exponentiation start, ") - 1);
    https_rsa_put_number(line, &len, windows);
    https_rsa_put_text(line, &len, " windows of ",
                       sizeof(" windows of ") - 1);
    https_rsa_put_number(line, &len, window_bits);
    https_rsa_put_text(line, &len, " bits\n", sizeof(" bits\n") - 1);
    write(ctx, line, len);
}

static void https_rsa_progress_window(https_rsa_progress_write write, const void *ctx,
                                      unsigned done, unsigned total)
{
    char line[96];
    size_t len = 0;
    https_rsa_put_text(line, &len, "https: RSA exponentiation window ",
                       sizeof("https: RSA exponentiation window ") - 1);
    https_rsa_put_number(line, &len, done);
    https_rsa_put_text(line, &len, "/", sizeof("/") - 1);
    https_rsa_put_number(line, &len, total);
    https_rsa_put_text(line, &len, "\n", sizeof("\n") - 1);
    write(ctx, line, len);
}

static uint32_t https_i15_modpow_progress(
    uint16_t *x, const unsigned char *e, size_t elen,
    const uint16_t *m, uint16_t m0i, uint16_t *tmp, size_t twlen,
    unsigned interval, https_rsa_progress_write write, const void *ctx)
{
    size_t mlen, mwlen;
    uint16_t *t1, *t2, *base;
    size_t u, v, total_windows, window = 0;
    uint32_t acc;
    int acc_len, win_len;

    mwlen = (m[0] + 31) >> 4;
    mlen = mwlen * sizeof m[0];
    mwlen += (mwlen & 1);
    t1 = tmp;
    t2 = tmp + mwlen;
    if (twlen < (mwlen << 1)) return 0;
    for (win_len = 5; win_len > 1; --win_len) {
        if ((((uint32_t)1 << win_len) + 1) * mwlen <= twlen) break;
    }
    total_windows = (elen * 8 + (size_t)win_len - 1) / (size_t)win_len;
    https_rsa_progress_start(write, ctx, (unsigned)total_windows, (unsigned)win_len);

    br_i15_to_monty(x, m);
    if (win_len == 1) {
        memcpy(t2, x, mlen);
    } else {
        memcpy(t2 + mwlen, x, mlen);
        base = t2 + mwlen;
        for (u = 2; u < ((unsigned)1 << win_len); ++u) {
            br_i15_montymul(base + mwlen, base, x, m, m0i);
            base += mwlen;
        }
    }
    br_i15_zero(x, m[0]);
    x[(m[0] + 15) >> 4] = 1;
    br_i15_muladd_small(x, 0, m);

    acc = 0;
    acc_len = 0;
    while (acc_len > 0 || elen > 0) {
        int i, k;
        uint32_t bits;
        k = win_len;
        if (acc_len < win_len) {
            if (elen > 0) {
                acc = (acc << 8) | *e++;
                --elen;
                acc_len += 8;
            } else {
                k = acc_len;
            }
        }
        bits = (acc >> (acc_len - k)) & (((uint32_t)1 << k) - 1);
        acc_len -= k;
        for (i = 0; i < k; ++i) {
            br_i15_montymul(t1, x, x, m, m0i);
            memcpy(x, t1, mlen);
        }
        if (win_len > 1) {
            br_i15_zero(t2, m[0]);
            base = t2 + mwlen;
            for (u = 1; u < ((uint32_t)1 << k); ++u) {
                uint32_t mask = -EQ(u, bits);
                for (v = 1; v < mwlen; ++v) t2[v] |= mask & base[v];
                base += mwlen;
            }
        }
        br_i15_montymul(t1, x, t2, m, m0i);
        CCOPY(NEQ(bits, 0), x, t1, mlen);
        ++window;
        if (window % interval == 0 || window == total_windows) {
            https_rsa_progress_window(write, ctx, (unsigned)window,
                                      (unsigned)total_windows);
        }
    }
    br_i15_from_monty(x, m, m0i);
    return 1;
}

static uint32_t https_rsa_i15_public_progress(
    unsigned char *x, size_t xlen, const br_rsa_public_key *pk,
    unsigned interval, https_rsa_progress_write write, const void *ctx)
{
    const unsigned char *n;
    size_t nlen;
    uint16_t tmp[1 + HTTPS_RSA_TLEN];
    uint16_t *m, *a, *t;
    size_t fwlen;
    long z;
    uint16_t m0i;
    uint32_t r;

    n = pk->n;
    nlen = pk->nlen;
    while (nlen > 0 && *n == 0) {
        ++n;
        --nlen;
    }
    if (nlen == 0 || nlen > (BR_MAX_RSA_SIZE >> 3) || xlen != nlen) return 0;
    z = (long)nlen << 3;
    fwlen = 1;
    while (z > 0) {
        z -= 15;
        ++fwlen;
    }
    fwlen += (fwlen & 1);
    m = tmp;
    if (((uintptr_t)m & 2) == 0) ++m;
    a = m + fwlen;
    t = m + 2 * fwlen;
    br_i15_decode(m, n, nlen);
    m0i = br_i15_ninv15(m[1]);
    r = m0i & 1;
    r &= br_i15_decode_mod(a, x, xlen, m);
    https_i15_modpow_progress(a, pk->e, pk->elen, m, m0i, t,
                              HTTPS_RSA_TLEN - 2 * fwlen, interval, write, ctx);
    br_i15_encode(x, xlen, a);
    return r;
}

uint32_t https_rsa_i15_pkcs1_vrfy_progress(
    const unsigned char *x, size_t xlen,
    const unsigned char *hash_oid, size_t hash_len,
    const br_rsa_public_key *pk, unsigned char *hash_out,
    unsigned window_interval, https_rsa_progress_write write, const void *write_ctx)
{
    unsigned char sig[BR_MAX_RSA_SIZE >> 3];
    if (window_interval == 0 || write == 0) {
        return br_rsa_i15_pkcs1_vrfy(x, xlen, hash_oid, hash_len, pk, hash_out);
    }
    if (xlen > sizeof(sig)) return 0;
    memcpy(sig, x, xlen);
    if (!https_rsa_i15_public_progress(sig, xlen, pk, window_interval,
                                       write, write_ctx)) return 0;
    return br_rsa_pkcs1_sig_unpad(sig, xlen, hash_oid, hash_len, hash_out);
}
