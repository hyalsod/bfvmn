#ifndef BFVMN_HTTPS_TLS_H
#define BFVMN_HTTPS_TLS_H

#include "bearssl.h"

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
