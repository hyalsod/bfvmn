/* md5_core.c -- minimal MD5 compression function kernel: compresses only one
 * block, no I/O, intended to inspect the instructions and stack usage generated
 * by gcc. Produces no output (entry main_, return value is the low 8 bits of st[0]).
 */
typedef unsigned int u32;

static u32 rotl(u32 x, int n) { return (x << n) | (x >> (32 - n)); }

/* The four MD5 round functions */
#define F(x,y,z) (((x) & (y)) | (~(x) & (z)))
#define G(x,y,z) (((x) & (z)) | ((y) & ~(z)))
#define H(x,y,z) ((x) ^ (y) ^ (z))
#define I(x,y,z) ((y) ^ ((x) | ~(z)))

/* Shift amounts for the 64 steps */
static const unsigned char S[64] = {
    7,12,17,22, 7,12,17,22, 7,12,17,22, 7,12,17,22,
    5,9,14,20, 5,9,14,20, 5,9,14,20, 5,9,14,20,
    4,11,16,23, 4,11,16,23, 4,11,16,23, 4,11,16,23,
    6,10,15,21, 6,10,15,21, 6,10,15,21, 6,10,15,21
};

/* Compress a single 64-byte block; M is passed in to avoid a static array */
void md5_block(u32 st[4], const u32 M[16]) {
    u32 a = st[0], b = st[1], c = st[2], d = st[3];
    int i;
    for (i = 0; i < 64; i = i + 1) {
        u32 f, g;
        int r = i >> 4;
        if (r == 0)      { f = F(b,c,d); g = i; }
        else if (r == 1) { f = G(b,c,d); g = (5*i + 1) & 15; }
        else if (r == 2) { f = H(b,c,d); g = (3*i + 5) & 15; }
        else             { f = I(b,c,d); g = (7*i) & 15; }
        u32 tmp = d;
        d = c;
        c = b;
        u32 x = a + f + M[g] + 0x10000000;
        b = b + rotl(x, S[i]);
        a = tmp;
    }
    st[0] = st[0] + a; st[1] = st[1] + b;
    st[2] = st[2] + c; st[3] = st[3] + d;
}

int main_(void) {
    u32 st[4]; u32 M[16];
    int i;
    for (i = 0; i < 4; i = i + 1) st[i] = 0x67452301 + i;
    for (i = 0; i < 16; i = i + 1) M[i] = 0;
    M[0] = 0x80;
    md5_block(st, M);
    return st[0] & 0xFF;
}
