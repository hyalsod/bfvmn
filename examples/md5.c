/* RFC 1321. RV32I uses little-endian 32-bit words. */
#include "vm_stdio.h"
typedef unsigned int u32;

static const u32 K[64] = {
    0xd76aa478u, 0xe8c7b756u, 0x242070dbu, 0xc1bdceeeu,
    0xf57c0fafu, 0x4787c62au, 0xa8304613u, 0xfd469501u,
    0x698098d8u, 0x8b44f7afu, 0xffff5bb1u, 0x895cd7beu,
    0x6b901122u, 0xfd987193u, 0xa679438eu, 0x49b40821u,
    0xf61e2562u, 0xc040b340u, 0x265e5a51u, 0xe9b6c7aau,
    0xd62f105du, 0x02441453u, 0xd8a1e681u, 0xe7d3fbc8u,
    0x21e1cde6u, 0xc33707d6u, 0xf4d50d87u, 0x455a14edu,
    0xa9e3e905u, 0xfcefa3f8u, 0x676f02d9u, 0x8d2a4c8au,
    0xfffa3942u, 0x8771f681u, 0x6d9d6122u, 0xfde5380cu,
    0xa4beea44u, 0x4bdecfa9u, 0xf6bb4b60u, 0xbebfbc70u,
    0x289b7ec6u, 0xeaa127fau, 0xd4ef3085u, 0x04881d05u,
    0xd9d4d039u, 0xe6db99e5u, 0x1fa27cf8u, 0xc4ac5665u,
    0xf4292244u, 0x432aff97u, 0xab9423a7u, 0xfc93a039u,
    0x655b59c3u, 0x8f0ccc92u, 0xffeff47du, 0x85845dd1u,
    0x6fa87e4fu, 0xfe2ce6e0u, 0xa3014314u, 0x4e0811a1u,
    0xf7537e82u, 0xbd3af235u, 0x2ad7d2bbu, 0xeb86d391u,
};
static const unsigned char rotation[16] = {
    7,12,17,22, 5,9,14,20, 4,11,16,23, 6,10,15,21
};

static void compress(u32 state[4], const u32 block[16]) {
    u32 a = state[0], b = state[1], c = state[2], d = state[3];
    for (u32 i = 0; i < 64; ++i) {
        u32 f, j;
        switch (i >> 4) {
        case 0: f = d ^ (b & (c ^ d)); j = i; break;
        case 1: f = c ^ (d & (b ^ c)); j = (5*i + 1) & 15; break;
        case 2: f = b ^ c ^ d; j = (3*i + 5) & 15; break;
        default: f = c ^ (b | ~d); j = (7*i) & 15; break;
        }
        u32 n = rotation[((i >> 4) << 2) + (i & 3)];
        u32 x = a + f + K[i] + block[j];
        a = d; d = c; c = b;
        b += (x << n) | (x >> (32 - n));
    }
    state[0] += a; state[1] += b; state[2] += c; state[3] += d;
}

int _start(void) {
    u32 state[4], block[16];
    state[0] = 0x67452301; state[1] = 0xefcdab89;
    state[2] = 0x98badcfe; state[3] = 0x10325476;
    unsigned char *bytes = (unsigned char *)block;
    u32 used = 0, lo = 0, hi = 0;
    for (;;) {
#if defined(BFVMN_LINUX_SYSCALLS) && BFVMN_LINUX_SYSCALLS
        /* Read directly into the unused part of the block; a single read()
           can cover a whole line and stops at the line terminator. */
        long got = linux_read(0, bytes + used, 64 - used);
        if (got <= 0) break;
        u32 take = 0;
        while (take < (u32)got) {
            int ch = bytes[used + take];
            if (!ch || ch == '\n' || ch == '\r') break;
            ++take;
        }
        u32 old = lo;
        lo += take * 8;
        if (lo < old) ++hi;
        used += take;
        if (used == 64) {
            compress(state, block);
            used = 0;
        }
        if (take < (u32)got) break;
#else
        int ch = vm_getbyte();
        if (!ch || ch == '\n' || ch == '\r') break;
        bytes[used++] = ch;
        lo += 8;
        if (!lo) ++hi;
        if (used == 64) {
            compress(state, block);
            used = 0;
        }
#endif
    }
    bytes[used++] = 0x80;
    if (used > 56) {
        while (used < 64) bytes[used++] = 0;
        compress(state, block);
        used = 0;
    }
    while (used < 56) bytes[used++] = 0;
    block[14] = lo; block[15] = hi;
    compress(state, block);

    /* Reuse the block after compression to keep stack usage bounded. */
    char *hex = (char *)block;
    const char *digits = "0123456789abcdef";
    for (int i = 0; i < 16; ++i) {
        unsigned v = ((unsigned char *)state)[i];
        hex[2*i] = digits[v >> 4];
        hex[2*i+1] = digits[v & 15];
    }
    hex[32] = '\n';
    hex[33] = 0;
#if defined(BFVMN_LINUX_SYSCALLS) && BFVMN_LINUX_SYSCALLS
    linux_write(1, hex, 33);
#else
    printf("%s", hex);
#endif
    return 0;
}
