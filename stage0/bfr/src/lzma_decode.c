/* Thin streaming wrapper around the bundled 7-Zip LZMA SDK decoder. */
#include <stdlib.h>
#include "LzmaDec.h"

typedef struct {
    CLzmaDec dec;
} BfrLzma;

static void *bfr_alloc(ISzAllocPtr p, size_t n)
{
    (void)p;
    return malloc(n);
}

static void bfr_free(ISzAllocPtr p, void *addr)
{
    (void)p;
    free(addr);
}

static const ISzAlloc bfr_allocator = { bfr_alloc, bfr_free };

BfrLzma *bfr_lzma_new(const unsigned char *props, unsigned props_len)
{
    BfrLzma *s = (BfrLzma *)malloc(sizeof(BfrLzma));
    if (s == NULL) return NULL;
    LzmaDec_Construct(&s->dec);
    if (LzmaDec_Allocate(&s->dec, props, props_len, &bfr_allocator) != SZ_OK) {
        free(s);
        return NULL;
    }
    LzmaDec_Init(&s->dec);
    return s;
}

void bfr_lzma_free(BfrLzma *s)
{
    if (s == NULL) return;
    LzmaDec_Free(&s->dec, &bfr_allocator);
    free(s);
}

int bfr_lzma_decode(BfrLzma *s, unsigned char *dst, size_t *dst_len,
                    const unsigned char *src, size_t *src_len,
                    int finish_end, int *status)
{
    ELzmaStatus st;
    SRes res = LzmaDec_DecodeToBuf(&s->dec, dst, dst_len, src, src_len,
                                   finish_end ? LZMA_FINISH_END : LZMA_FINISH_ANY,
                                   &st);
    *status = (int)st;
    return (int)res;
}
