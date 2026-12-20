#ifndef BFVMN_HTTPS_RSA_DEBUG_H
#define BFVMN_HTTPS_RSA_DEBUG_H

#include "bearssl.h"

typedef void (*https_rsa_progress_write)(const void *ctx, const char *data, size_t len);

uint32_t https_rsa_i15_pkcs1_vrfy_progress(
    const unsigned char *x, size_t xlen,
    const unsigned char *hash_oid, size_t hash_len,
    const br_rsa_public_key *pk, unsigned char *hash_out,
    unsigned window_interval, https_rsa_progress_write write, const void *write_ctx);

#endif
